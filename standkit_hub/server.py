"""
HTTP-сервер веб-дашборда standkit — STDLIB-ONLY (http.server), никаких
сторонних веб-фреймворков намеренно (тот же принцип, что и у
standkit_agent.server: хаб должен разворачиваться без pip install чего-либо,
кроме самого standkit/standkit_agent).

Отдаёт:
    - статический фронтенд (vanilla JS/CSS, web/index.html + /static/*);
    - JSON API под ``/api/*`` (агрегированный статус стендов, start/stop/
      restart, настройки хаба, секреты, локальный агент, ярлык).

СЕКЬЮРИТИ-МОДЕЛЬ (см. standkit_hub/security.py, docstring там подробнее):
  - Bind ТОЛЬКО на loopback по умолчанию (fail-closed, см.
    standkit_agent.security.validate_bind_security — переиспользуется
    напрямую, не дублируется).
  - Сессионный токен генерируется один раз при старте процесса
    (``secrets.token_urlsafe(32)``). Первый переход по ``/?t=<token>``
    ставит HttpOnly+SameSite=Strict cookie и редиректит на ``/`` без токена
    в URL. Далее ``GET /api/*`` требует совпадения токена (cookie ИЛИ
    заголовок ``X-Standkit-Token``) — иначе 401.
  - Мутации (``POST``/``DELETE`` под ``/api/*``) ДОПОЛНИТЕЛЬНО требуют явный
    заголовок ``X-Standkit-Token`` (double-submit — сторонний сайт не может
    ни прочитать HttpOnly-cookie, ни продублировать его в заголовок) И
    совпадающий по loopback-хосту и порту ``Origin``/``Referer`` — иначе 403.
  - Никакого CORS (same-origin по дизайну).
  - Единственное чтение под ``/api/*`` без сессии — ``GET
    /api/hub/self-update-outcome``: вместо сессии (её обрывает перезапуск) —
    случайный билет с коротким сроком, выданный вкладке при запуске самообновления или
    установщика, в заголовке ``X-Standkit-Update-Ticket``. Ответ —
    ``ok``/``failed``/``pending``/``unknown`` и текст
    причины; чужой или просроченный билет — 404.
  - Статика (``/``, ``/static/*``) отдаётся БЕЗ авторизации — это только
    HTML/JS/CSS-оболочка без данных стенда, авторизация нужна исключительно
    для ``/api/*``.
  - Input-hardening: лимит тела запроса, кап на ``n`` логов, таймаут сокета,
    валидация имени стенда/ссылки на секрет, санитайзинг статических путей
    (защита от traversal), 400/404 без стектрейсов.
  - Секреты (``POST /api/secret/{ref}``) никогда не логируются и не попадают
    в аудит/ответ — только статус ``has_secret``.

ПРОИЗВОДИТЕЛЬНОСТЬ (почему хаб больше не «прокси в сеть на каждый GET»):
  - фоновый поток (``standkit_hub.poller.StatusPoller``) опрашивает стенды с
    периодом ``refresh_interval_sec`` и держит снапшот в памяти; ``GET
    /api/stands`` отдаёт готовый снапшот с отметкой времени, а не лезет в сеть;
  - ``GET /api/stands?probe=0`` отдаёт слепок реестра БЕЗ единой пробы —
    фронт рисует таблицу мгновенно и дорисовывает статусы вторым запросом;
  - ``GET /api/events`` — тот же снапшот push'ем через SSE (text/event-stream),
    чтобы не опрашивать хаб таймером;
  - конфиг и реестр кэшируются в памяти с инвалидацией по mtime файла
    (раньше оба JSON перечитывались с диска на КАЖДЫЙ запрос);
  - статика (``/static/*``) отдаётся с ``Cache-Control``/``ETag``/
    ``Last-Modified`` и умеет отвечать ``304`` — раньше браузер качал
    style.css/app.js/логотипы заново при каждой загрузке страницы.
"""

from __future__ import annotations

import errno
import json
import logging
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import replace
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, unquote, urlparse

from standkit import __version__ as _standkit_version
from standkit import lifecycle as _lifecycle
from standkit import logs as _logs
from standkit import platform as _platform
from standkit.adopt import parse_tasklist_csv as _parse_tasklist_csv
from standkit.hosting import HostingError, IisElevationError
from standkit.lifecycle import AdoptionRequired, AdoptionUnavailable, LifecycleError
from standkit.models import (
    SERVER_FOREIGN_FIELDS,
    HostKind,
    ProbeState,
    Stand,
    Transport,
    normalize_server_url,
)
from standkit.registry import Registry, RegistryError, default_registry_path
from standkit.secrets import SecretError, delete_secret, get_secret, has_secret, set_secret
from standkit.tempfiles import create_exclusive
from standkit_hub import bpmkit_cookbook as _bpmkit_cookbook
from standkit_hub import bpmkit_secrets as _bpmkit_secrets
from standkit_hub import consent_api
from standkit_hub import data_mode_api
from standkit_hub import diag_api
from standkit_hub import installed_exe as _installed_exe
from standkit_hub import license_api
from standkit_hub import logs_browser
from standkit_hub import mcp_overview as _mcp_overview
from standkit_hub import pick_dialog
from standkit_hub import redis_min
from standkit_hub import security as _security
from standkit_hub import server_probe, stand_probe
from standkit_hub import self_version as _self_version
from standkit_hub.agent_control import AgentControlError, AgentController
from standkit_hub.logon_task import LogonTaskController, LogonTaskError
from standkit_hub.remote_mode import TOKEN_ABSENT, TOKEN_PRESENT, RemoteModeController, RemoteModeError
from standkit_hub import elevation as _elevation
from standkit_hub import instance as _instance
from standkit_hub.client import FederatedClient, RemoteCallError
from standkit_hub.config import (DEFAULT_REMOTE_TOKEN_REF, UPDATE_MODES, HubConfig, normalize_idle_shutdown_min,
                                 normalize_update_mode, sync_legacy_releases_toggle)
from standkit_hub.hub_logging import logger as _hub_logger
from standkit_hub.mutex import release_hub_mutex
from standkit_hub.poller import StatusPoller, StatusSnapshot
from standkit_hub.shortcut import install_desktop_shortcut, uninstall_desktop_shortcut

# Единый лог диспетчера: всё, что объясняет завершение процесса
# или необработанный отказ, идёт сюда, а не в мёртвый под pythonw stderr.
_log = _hub_logger()

# --- ТОЧКА РАСШИРЕНИЯ РЕДАКЦИИ: канал доставки обновлений издателя ------------
#
# Редакция определяется НАЛИЧИЕМ пакета ``standkit_companion``, и ничем больше:
# ни флага в конфиге, ни имени файла, ни ключа лицензии в ядре. MIT-ядро обязано
# собираться, запускаться и проходить тесты без этого пакета — поэтому импорт
# мягкий, а весь код канала спрятан за проверкой ``companion_available()``.
#
# Ловится ``Exception``, а НЕ только ``ImportError``: пакет платной редакции
# ставится отдельно и может оказаться битым (несовместимая версия, обрезанный
# файл, падение на импорте из-за окружения). Такая установка не имеет права
# уронить весь хаб — управление стендами обязано продолжать работать, а канал
# честно покажется недоступным (``edition: "free"``). ``ImportError`` этот класс
# отказов не покрывает: сломанный модуль падает чем угодно, вплоть до
# ``SyntaxError``/``AttributeError`` на уровне модуля.
try:
    import standkit_companion as _companion
    from standkit_companion import context as _companion_context
    from standkit_companion import patterns as _companion_patterns
    from standkit_companion import runner as _companion_runner
except Exception:  # noqa: BLE001 - см. комментарий выше: битая платная редакция
    _companion = None
    _companion_context = None
    _companion_patterns = None
    _companion_runner = None

# Порт хаба по умолчанию. ФИКСИРОВАННЫЙ осознанно: раньше хаб стартовал на
# эфемерном порту, а origin (схема+хост+ПОРТ) — ключ браузерных хранилищ и
# HTTP-кэша. Каждый запуск давал новый origin: пустой localStorage («тема не
# запоминается»), холодный кэш статики и протухшая закладка. Если порт занят —
# см. ``bind_hub_server``: откат на эфемерный с явным сообщением, а не падение.
DEFAULT_HUB_PORT = 8770

# Заголовок-опознаватель хаба, который ставится на КАЖДЫЙ ответ (см.
# ``Handler.end_headers``) и читается ``probe_hub_instance``.
HUB_IDENTITY_HEADER = "X-Standkit-Hub"

_STAND_ACTION_RE = re.compile(
    r"^/api/stand/(?P<name>[^/]+)/(?P<action>status|logs|start|stop|restart|adopt|state|redis-clear|probe|migrate-secrets)$"
)
# Единственный оставшийся суб-путь "логов" — открытие папки логов в
# проводнике ОС (POST). Просмотр отдельных файлов лога из UI убран (см.
# CLAUDE.md фидбэк: панель "Текущее состояние" показывает только консоль
# выбранного стенда, без выбора файла) — соответствующие эндпоинты
# /logs/list и /logs/file удалены вместе с фронтом, который их использовал.
_STAND_LOGS_SUB_RE = re.compile(r"^/api/stand/(?P<name>[^/]+)/logs/(?P<sub>open-folder)$")
_SECRET_RE = re.compile(r"^/api/secret/(?P<ref>[^/]+)$")
#: Отказ на DELETE токена удалённого режима: токен хранит BPMkit, диспетчер его не удаляет.
REMOTE_TOKEN_DELETE_REFUSAL = (
    "Токен удалённого режима хранит BPMkit (его читает serve-http), диспетчер удалить его не "
    "может. Замените токен кнопкой «Сгенерировать» или «Задать…», либо удалите его в своём "
    "терминале: BPMkit.exe setup secrets delete <ссылка токена> (если носитель -- файл, "
    "удалите файл, указанный в BPMKIT_REMOTE_TOKEN_FILE).")


def _secret_ref_from_path(match: "re.Match[str]") -> str:
    """
    Ссылка на секрет из пути ``/api/secret/<ref>`` — В РАСКОДИРОВАННОМ виде.

    ЗАЧЕМ. Страница строит путь через ``encodeURIComponent(ref)``, и
    двоеточие — обязательный разделитель ref'ов вида ``bpmsoft-mcp:remote:token``
    — уходит в сеть как ``%3A``. ``urlparse(...).path`` проценты НЕ раскрывает,
    поэтому без ``unquote`` валидатор видел ``%`` и отвечал 400 «invalid secret
    ref» на любой ref с двоеточием: статусы «секрет задан/не задан» показывали
    ошибку, кнопка «Задать…» не сохраняла. Тесты слали голое двоеточие (браузер
    так не делает) — потому дефект и жил.

    Раскрываем ДО валидации: whitelist ``validate_secret_ref`` проверяет уже
    настоящую строку, а ``%2F`` и прочее раскрытое в недопустимые символы
    отсекается им же. Двойное кодирование (``%253A``) раскрывается один раз
    и честно падает на валидации — второй круг ``unquote`` не делаем.
    """
    return unquote(match.group("ref"))

# Регистрация УЖЕ существующего стенда в общем реестре (кнопка "Зарегистрировать
# стенд" на дашборде) — отдельный точный путь, НЕ пересекается с _STAND_ACTION_RE
# (тот требует .../<action> после имени стенда).
_STAND_REGISTER_PATH = "/api/stand/register"

# Форма «Изменить» существующего стенда: те же поля и та же валидация, что у
# регистрации, но запись должна уже быть в реестре (иначе 404), а пустое поле
# формы ОЧИЩАЕТ значение, а не оставляет прежнее. Чтение текущей записи для
# предзаполнения формы — ``GET /api/stand/<name>/config`` (без секретов).
_STAND_UPDATE_PATH = "/api/stand/update"
_STAND_CONFIG_RE = re.compile(r"^/api/stand/(?P<name>[^/]+)/config$")

# Помощники формы регистрации/изменения (все — POST, чтобы пройти тот же контур
# CSRF, что и остальные мутации: они читают диск и ходят в сеть по просьбе страницы):
#   * probe-folder — «Заполнить из конфигов» по папке инстанса (пароли не отдаются);
#   * test-connection — кнопка «Тест»: резолв, порты, вход в БД, PING Redis;
#   * fs/browse — обзор подкаталогов, когда нативный диалог ОС недоступен.
_PROBE_FOLDER_PATH = "/api/stands/probe-folder"
_TEST_CONNECTION_PATH = "/api/stands/test-connection"
_FS_BROWSE_PATH = "/api/fs/browse"

# Автоопределение IIS-сайта по каталогу/порту для кнопки «Определить
# автоматически» в форме регистрации. Работает по ЕЩЁ НЕ зарегистрированному
# стенду (данные приходят телом запроса), поэтому это отдельный путь, а не
# суб-действие /api/stand/<name>/*.
_IIS_DETECT_PATH = "/api/iis/detect"

# Одноразовая операция с правами администратора над ОДНИМ стендом IIS
# — отдельный путь, а не суб-действие /api/stand/<name>/*,
# потому что она не проходит через обычный HTTP-цикл: запускает отдельный
# elevated-процесс (см. standkit_hub.elevated_op) и опрашивается по op_id.
# Заголовок, которым страница сообщает серверу версию СВОЕЙ сборки.
# Нужен, чтобы 404 на неизвестный маршрут отличал «такой функции тут нет вовсе»
# от «сервер старее страницы» — см. Handler._send_unknown_api_route.
_BUILD_VERSION_HEADER = "X-Standkit-Build"


def on_disk_standkit_version(default: str = "") -> str:
    """
    Версия ``standkit`` ПО ФАЙЛУ НА ДИСКЕ, а не из памяти процесса.

    ЗАЧЕМ ОТДЕЛЬНО ОТ ``standkit.__version__``. Ровно в этом расхождении и
    состоит гэп: ``pip install`` заменил файлы пакета, но работающий процесс
    продолжает держать в памяти СТАРЫЙ код и старую константу. Статика
    (``index.html``/``app.js``) при этом читается с диска на каждый запрос —
    то есть страница уже НОВАЯ. Чтобы страница смогла сказать «я новее
    сервера», ей нужна версия, взятая оттуда же, откуда взялась она сама, —
    с диска.

    Читаем ИСХОДНИК, а не импортируем: повторный ``import``/``reload`` в
    работающем процессе притащил бы новый код в старый процесс — именно то,
    чего мы избегаем (наполовину обновлённый хаб хуже честно старого).
    Регулярка вместо ``exec``: файл на диске может быть от версии, которая
    этому процессу вообще не по зубам.

    Любая беда (файла нет, прав нет, формат не узнан) — ``default``: сверка
    версий не та функция, ради которой стоит ронять отдачу страницы.
    """
    try:
        import standkit as _sk

        init_path = Path(_sk.__file__)
        text = init_path.read_text(encoding="utf-8")
    except (OSError, ImportError, TypeError, ValueError):
        return default
    m = re.search(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", text, re.MULTILINE)
    return m.group(1) if m else default

_ELEVATED_OP_PATH = "/api/hub/elevated-op"
# Матчит ЛЮБОЙ хвост после.../elevated-op/ — по контракту
# невалидный op_id должен дать 400 «свой», а не молчаливый общий 404
# несуществующего пути; поэтому регэксп путевого сегмента отделён от
# проверки формата (ровно 32 hex — secrets.token_hex(16)).
_ELEVATED_OP_ANY_RE = re.compile(r"^/api/hub/elevated-op/(?P<op_id>[^/]+)$")
_OP_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# проверка версии ДИСПЕТЧЕРА (не MCP, не канала обновлений издателя)
# без лицензии — работает в свободной редакции, где окно «Обновления» может
# показать только диспетчер. GET — дешёвое чтение (кэш/ленивая проверка),
# POST .../check — принудительная (та же форма ответа, см. _api_self_version).
_SELF_VERSION_PATH = "/api/hub/self-version"
_SELF_UPDATE_OUTCOME_PATH = "/api/hub/self-update-outcome"
_UPDATE_TICKET_HEADER = "X-Standkit-Update-Ticket"
_SELF_VERSION_CHECK_PATH = "/api/hub/self-version/check"

# Поля формы регистрации, которые сервер готов принять и записать в Stand —
# белый список (всё, чего нет в этом множестве, в реестр не попадает, даже
# если клиент его пришлёт). Пароли/секреты сюда осознанно НЕ входят — только
# secret_ref_* (см. _api_stand_register).
_REGISTER_ALLOWED_FIELDS = {
    "transport",
    "host_kind",
    "stand_dir",
    "logs_dir",
    "stand_host",
    "stand_port",
    # Схема пробы/ссылки «Открыть стенд» и проверка сертификата. Появились в
    # модели в 0.7.0, но в белый список тогда сознательно не попали, и стенд за
    # TLS настраивался только правкой projects.json руками.
    "stand_scheme",
    "verify_tls",
    "db_type",
    "db_host",
    "db_port",
    "db_name",
    # Пользователь БД и ссылка на секрет с её паролем: без них запись, заведённая
    # формой, не позволяла инструментам войти в базу и правилась руками.
    "db_user",
    "secret_ref_db",
    # Движок исполнения (объект, а не строка) — формой заполняется по найденному
    # в папке стенда WorkspaceConsole; см. _ENGINE_FIELDS.
    "engine",
    # Адрес Redis: до 0.8.0 жил нетипизированными ключами в extra, в форме его
    # не было вовсе, и «не настроено» было неотличимо от «не поддержано».
    "redis_host",
    "redis_port",
    "agent_url",
    "agent_secret_ref",
    # стенд BPMkit Server: адрес сервера, имя стенда на нём и ССЫЛКА на токен разработчика
    # (само значение -- отдельным POST /api/secret/<ref> в хранилище BPMkit).
    "server_url",
    "server_stand",
    "server_secret_ref",
    # удалённый (http) стенд — адрес одной строкой (``stand_url``, его же
    # первым читает BPMkit) и учётка администратора: логин и ССЫЛКА на пароль в
    # хранилище секретов (сам пароль через форму не проходит).
    "stand_url",
    "admin_user",
    "secret_ref_admin",
    # Публичный адрес маршрута этажа пользователя BPMkit Server (тот, что видят
    # пользователи чата): из него строятся абсолютные ссылки на файлы в ответах
    # ассистента. Живёт в ``extra`` записи (его читает BPMkit, stand_update).
    "public_url",
    # Доверие к сертификату АГЕНТА (канал «хаб → агент»), не путать с
    # stand_scheme/verify_tls выше — те про пробу самого стенда. Без этой пары
    # агент с самоподписанным сертификатом подключался только через
    # SSL_CERT_FILE в окружении процесса хаба.
    "agent_ca",
    "agent_verify_tls",
    "iis_site",
    "iis_app_pool",
    "docker_container",
    "docker_compose_file",
    "docker_compose_service",
    "k8s_namespace",
    "k8s_deployment",
    "description",
    "customer",
}

# Поля объекта ``engine``, которые форма вправе записать (остальное в нём — дело
# инструментов, а не формы). Значения — только строки.
_ENGINE_FIELDS = ("type", "wsc_dll", "workspace_name", "web_app_path")

# Строковые поля с типом Optional[str]: пустое поле формы «Изменить» очищает их до None.
_OPTIONAL_STR_FIELDS = {
    "agent_url", "agent_secret_ref", "agent_ca", "iis_site", "iis_app_pool",
    "docker_container", "docker_compose_file", "docker_compose_service",
    "k8s_deployment", "secret_ref_db", "secret_ref_admin",
}

# поля локального стенда, которых у удалённого (transport=http) нет по
# построению, и их «пустые» значения. Форма их для http скрывает, а сервер при
# сохранении такой записи очищает — дефолты локального стенда (порт 5000, kestrel,
# каталоги, Redis, движок) в запись удалённого стенда не попадают.
_HTTP_CLEARED_FIELDS = {
    "host_kind": "kestrel",
    "stand_dir": "",
    "logs_dir": "",
    "redis_host": "",
    "redis_port": 0,
    "iis_site": None,
    "iis_app_pool": None,
    "docker_container": None,
    "docker_compose_file": None,
    "docker_compose_service": None,
    "k8s_namespace": "",
    "k8s_deployment": None,
}

# поля БД, которые очищаются у удалённого стенда при снятом
# переключателе «Есть доступ к БД» (тело запроса ``db_access: false``).
_DB_CLEARED_FIELDS = {
    "db_host": "",
    "db_port": 0,
    "db_name": "",
    "db_user": "",
    "secret_ref_db": None,
}


def _parse_stand_url(raw: str) -> tuple[Optional[dict], Optional[str]]:
    """``stand_url`` → ``({"url", "scheme", "host", "port"}, None)`` или ``(None, ошибка)``.

    Порт без явного указания — 0 («по схеме»), хвостовой «/» снимается, префикс пути
    остаётся (стенд за прокси на подпути). Только http/https.
    """
    from urllib.parse import urlsplit

    text = str(raw or "").strip()
    try:
        parts = urlsplit(text)
        port = parts.port or 0
    except ValueError as exc:
        return None, f"stand_url: адрес не разобран ({exc})"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, "stand_url: нужна схема http:// или https://"
    if not parts.hostname:
        return None, "stand_url: не указан хост"
    return {
        "url": f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}",
        "scheme": scheme,
        "host": parts.hostname,
        "port": port,
    }, None


def _parse_public_url(raw: str) -> tuple[Optional[str], Optional[str]]:
    """``public_url`` → (нормализованный адрес без хвостового «/», None) или (None, ошибка)."""
    parsed, error = _parse_stand_url(raw)
    if error:
        return None, "public_url" + error[len("stand_url"):]
    return parsed["url"], None


def _probe_public_url(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Проба доступности публичного адреса: ``GET <адрес>/healthz``.

    -> (доступен, пояснение). Любой ответ 2xx — доступен; иной код, сетевой сбой или
    таймаут — недоступен с причиной. Сохранение записи от пробы не зависит: это
    предупреждение, а не отказ (адрес может открываться только снаружи сети хаба).
    """
    import urllib.error
    import urllib.request

    target = str(url or "").rstrip("/") + "/healthz"
    req = urllib.request.Request(target, method="GET", headers={"User-Agent": "standkit-hub"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- адрес из формы
            code = int(getattr(resp, "status", 0) or resp.getcode() or 0)
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        return False, str(reason) or type(exc).__name__
    if 200 <= code < 300:
        return True, f"HTTP {code}"
    return False, f"HTTP {code}"


def _normalize_http_record(record: dict, body: dict, *, creating: bool) -> None:
    """запись удалённого стенда — адрес из ``stand_url``, без локальных полей.

    Схема/хост/порт выводятся из ``stand_url`` (порт 0 — «по схеме»); без адреса при
    регистрации порт тоже 0, а не дефолт модели 5000. Локальные поля и движок
    очищаются всегда, поля БД — только при явном ``db_access: false``.
    """
    url = str(record.get("stand_url") or "").strip()
    if url:
        parsed, _error = _parse_stand_url(url)
        if parsed is not None:
            record["stand_url"] = parsed["url"]
            record["stand_scheme"] = parsed["scheme"]
            record["stand_host"] = parsed["host"]
            record["stand_port"] = parsed["port"]
    elif creating and "stand_port" not in body:
        record["stand_port"] = 0
    record.update(_HTTP_CLEARED_FIELDS)
    record.pop("engine", None)
    if body.get("db_access") is False:
        record.update(_DB_CLEARED_FIELDS)

# Поля, которые сервер ЯВНО отклоняет с понятной ошибкой (а не молча
# игнорирует), если клиент вдруг их пришлёт — защита от того, чтобы кто-то
# принял отсутствие ошибки за "пароль сохранён". Секреты — только через
# отдельный secretstore/secret_ref_*, никогда открытым текстом в реестре.
_REGISTER_FORBIDDEN_FIELDS = {"db_password", "admin_password", "password", "secret", "secret_value",
                              "token", "server_token"}

#: ref токена стенда BPMkit Server по умолчанию -- в том же пространстве имён хранилища, что и
#: токен удалённого режима (то же имя предлагает stand_register BPMkit).
_SERVER_SECRET_REF = DEFAULT_REMOTE_TOKEN_REF.split(":", 1)[0] + ":{name}:server"

#: Поля записи, осмысленные только при transport=server.
_SERVER_FIELDS = ("server_url", "server_stand", "server_secret_ref")


def _normalize_server_record(name: str, record: dict) -> None:
    """Запись стенда BPMkit Server: только её поля, адрес без хвоста /dev/mcp, ref по умолчанию.

    Всё, что относится к локальному или прямому доступу (пути, БД, Redis, агент, движок,
    администратор, публичный адрес маршрута), у такой записи знает сервер -- снимается."""
    local_only = set(SERVER_FOREIGN_FIELDS) | {
        "host_kind", "logs_dir", "stand_host", "stand_port", "stand_scheme", "db_type",
        "db_host", "db_port", "redis_host", "redis_port", "redis_db", "agent_ca",
        "agent_verify_tls", "engine", "public_url", "k8s_namespace", "k8s_deployment",
    }
    for key in local_only:
        record.pop(key, None)
    url, error = normalize_server_url(record.get("server_url"))
    if not error:
        record["server_url"] = url
    if not str(record.get("server_secret_ref") or "").strip():
        record["server_secret_ref"] = _SERVER_SECRET_REF.format(name=name)

# Человекочитаемые подписи источника логов для сообщений "лог недоступен".
_LOG_SOURCE_LABELS = {"stand": "Стенд", "bpmkit": "BPMkit"}

_DEFAULT_WEB_DIR = Path(__file__).parent / "web"

# --- HTTP-кэш статики --------------------------------------------------------
#
# Логика/стили правятся при каждом обновлении пакета, поэтому им — "no-cache":
# браузер ХРАНИТ файл, но всегда переспрашивает и в норме получает 304 без
# тела. Картинки/шрифты меняются редко — им можно короткий max-age.
# index.html не кэшируется вовсе: в нём сессионный токен (см. _serve_index).
_STATIC_LONG_CACHE_SUFFIXES = {".svg", ".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp", ".woff", ".woff2"}
_STATIC_CACHE_CONTROL_ASSET = "public, max-age=3600, must-revalidate"
_STATIC_CACHE_CONTROL_CODE = "no-cache"

# Максимальное ожидание нового снапшота в SSE-цикле. По его истечении
# отправляется heartbeat-комментарий — он же единственный способ заметить,
# что клиент ушёл (write в закрытый сокет упадёт, поток освободится).
_SSE_WAIT_SEC = 15.0


# mimetypes ничего не знает про .webmanifest, а браузер обязан получить именно
# ``application/manifest+json``, иначе кнопка «Установить приложение» не
# появляется. Регистрируем один раз на импорт модуля.
mimetypes.add_type("application/manifest+json", ".webmanifest")

# Значения ``?view=`` для корневой страницы. ``full`` — обычный дашборд,
# ``compact`` — узкое окно-виджет: только имена стендов, точки состояния и
# старт/стоп (см. CSS-правила [data-view="compact"]). Отдельной технологии за
# этим нет — тот же UI, другой набор CSS-правил.
HUB_VIEWS = ("full", "compact")
_DEFAULT_VIEW = "full"


def normalize_view(value: object) -> str:
    """Приводит ``?view=`` к одному из ``HUB_VIEWS``; мусор молча даёт ``full``."""
    if isinstance(value, str) and value.strip().lower() in HUB_VIEWS:
        return value.strip().lower()
    return _DEFAULT_VIEW


#: Маршрут кукбука BPMkit (инструкции пользователя MCP) — пункт меню «Справка»
#: в шапке дашборда. Кукбук самого диспетчера — ``/static/cookbook.html``.
BPMKIT_COOKBOOK_ROUTE = "/bpmkit-cookbook"

#: Страница, когда локальной копии кукбука BPMkit нет (BPMkit не установлен на
#: этой машине, либо установлен без документа). Самодостаточная, без /static/*.
_BPMKIT_COOKBOOK_MISSING_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Кукбук BPMkit не найден</title>
<style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:640px;
margin:48px auto;padding:0 16px;line-height:1.55;color:#1f2933;background:#fff}
@media (prefers-color-scheme:dark){body{color:#e4e7eb;background:#15191e}a{color:#7cb7ff}}
code{background:rgba(127,127,127,.15);padding:1px 5px;border-radius:4px}
</style></head><body>
<h1>Кукбук BPMkit не найден на этой машине</h1>
<p>Инструкция пользователя BPMkit ставится вместе с MCP-сервером BPMkit и
обновляется его каналом обновлений. Диспетчер ищет её в двух местах:</p>
<ul>
<li>в профиле — <code>%APPDATA%\\BPMkit\\docs\\cookbook.html</code>;</li>
<li>в папке установки BPMkit — <code>&lt;папка BPMkit&gt;\\docs\\cookbook.html</code>
(папку диспетчер узнаёт по записи установщика BPMkit, по своему
расположению и от запущенного MCP-сервера).</li>
</ul>
<p>Если BPMkit установлен — запустите Claude Desktop (или другой клиент с MCP BPMkit)
и обновите эту страницу. Если BPMkit не установлен — о продукте и установке:
<a href="https://bpmkit.pro" target="_blank" rel="noopener">bpmkit.pro</a>.</p>
<p>Справка по самому диспетчеру стендов — <a href="/static/cookbook.html">кукбук BPMkitStand</a>.</p>
</body></html>
"""


#: Потолок размера файла в снимке ``web/`` (байт): снимок нужен для интерфейса, а не для
#: произвольных вложений; всё крупнее просто не попадает в запасной ответ.
_WEB_SNAPSHOT_MAX_FILE = 4 * 1024 * 1024


def _snapshot_web_dir(web_dir: Path) -> "dict[str, tuple[bytes, int]]":
    """Снимок статики ``web/`` в памяти: ``{относительный posix-путь: (байты, mtime_ns)}``.

    ЗАЧЕМ (29.10.2026, «index.html не найден в пакете хаба»). В exe-сборке (PyInstaller
    onefile) ``web/`` лежит во временном ``_MEIxxxx``. Если каталог у работающего
    диспетчера вынесла посторонняя уборка (прежняя сборка уборки ``_MEI*`` переименовывала
    каталог с загруженными DLL и удаляла из него всё остальное), процесс остаётся живым,
    порт слушает, а страница отвечает 500 -- и вылечить это снаружи нельзя, пока процесс не
    перезапущен. Снимок берётся ОДИН раз при создании обработчика и используется ТОЛЬКО как
    запасной ответ, когда файл на диске пропал: пока файл есть, читается он, поэтому
    сверка версии статики с диском (``__STANDKIT_BUILD__``) и обновление пакета на ходу
    работают как раньше.

    Никогда не бросает: нечитаемый файл просто не попадает в снимок."""
    snapshot: "dict[str, tuple[bytes, int]]" = {}
    try:
        files = [p for p in web_dir.rglob("*") if p.is_file()]
    except OSError:
        return snapshot
    for path in files:
        try:
            st = path.stat()
            if st.st_size > _WEB_SNAPSHOT_MAX_FILE:
                continue
            snapshot[path.relative_to(web_dir).as_posix()] = (path.read_bytes(), st.st_mtime_ns)
        except (OSError, ValueError):
            continue
    return snapshot


def _static_cache_control(target: Path) -> str:
    if target.suffix.lower() in _STATIC_LONG_CACHE_SUFFIXES:
        return _STATIC_CACHE_CONTROL_ASSET
    return _STATIC_CACHE_CONTROL_CODE


def _static_etag(size: int, mtime_ns: int) -> str:
    """Слабый по смыслу, но синтаксически сильный ETag: размер + mtime файла."""
    return f'"{size:x}-{mtime_ns:x}"'


def _etag_matches(header_value: str, etag: str) -> bool:
    """Разбирает ``If-None-Match`` (список тегов, возможен ``*`` и префикс ``W/``)."""
    for raw in header_value.split(","):
        candidate = raw.strip()
        if not candidate:
            continue
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


def _is_not_modified(headers, *, etag: str, mtime: float) -> bool:
    """
    Нужно ли ответить ``304 Not Modified``.

    Приоритет за ``If-None-Match`` (RFC 9110): если клиент предъявил ETag и он
    не совпал — отдаём тело, ``If-Modified-Since`` в этом случае игнорируется.
    """
    inm = headers.get("If-None-Match")
    if inm:
        return _etag_matches(inm, etag)
    ims = headers.get("If-Modified-Since")
    if not ims:
        return False
    try:
        since = parsedate_to_datetime(ims)
    except (TypeError, ValueError):
        return False
    if since is None:
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    # Last-Modified отдаётся с секундной точностью — сравниваем так же,
    # иначе файл с дробным mtime всегда выглядел бы «изменённым».
    return int(mtime) <= int(since.timestamp())


def _redis_from_registry(stand: Stand) -> Optional[dict]:
    """
    Резолвит ``{"host", "port", "db"}`` ТОЛЬКО из реестра/``extra`` (без
    чтения конфига стенда) — первый шаг резолва, см. ``_redis_connect_params``.

    ``db`` ищется по нескольким правдоподобным ключам (плоские
    ``extra["redis_db"]``/``extra["redis_number"]``, либо вложенный
    ``extra["redis"]["db"/"number"/"redis_db"]``) — реестр BPMkit исторически
    не имеет единой строгой схемы для Redis-параметров. Возвращает ``None``,
    если ``db`` в реестре не найден (это ожидаемо в большинстве случаев —
    реестр обычно вообще не хранит Redis-параметры, они лежат в конфиге
    самого стенда, см. ``standkit_hub.redis_min.resolve_redis_from_stand_config``).
    """
    nested = stand.extra.get("redis")
    nested = nested if isinstance(nested, dict) else {}

    db: Optional[int] = None
    for key in ("redis_db", "redis_number"):
        val = stand.extra.get(key)
        if val is not None:
            try:
                db = int(val)
                break
            except (TypeError, ValueError):
                continue
    if db is None:
        for key in ("db", "number", "redis_db"):
            val = nested.get(key)
            if val is not None:
                try:
                    db = int(val)
                    break
                except (TypeError, ValueError):
                    continue
    if db is None:
        return None

    # Поля модели в приоритете, ``extra`` — фолбэк для реестров, заполненных до
    # 0.8.0 (тогда redis_host/redis_port были нетипизированными ключами extra,
    #). Тот же порядок, что в standkit.health::_probe_redis.
    host = stand.redis_host or stand.extra.get("redis_host") or nested.get("host") or "127.0.0.1"
    port_raw = stand.redis_port or None
    if port_raw is None:
        port_raw = stand.extra.get("redis_port")
    if port_raw is None:
        port_raw = nested.get("port")
    try:
        port = int(port_raw) if port_raw is not None else 6379
    except (TypeError, ValueError):
        port = 6379

    return {"host": host, "port": port, "db": db}


_REDIS_MISSING_DB_MESSAGE = (
    "redis не настроен у стенда — не найден ни redis_db в реестре, ни "
    "redis-подключение в конфиге стенда"
)


def _redis_connect_params(stand: Stand) -> tuple[str, int, Optional[int]]:
    """
    Резолвит параметры подключения к Redis стенда для кнопки "Очистить Redis":
    ``host`` (дефолт ``127.0.0.1``), ``port`` (дефолт ``6379``), ``db``.

    Порядок резолва (``db`` — ОБЯЗАТЕЛЕН для очистки, см.
    ``_api_stand_redis_clear``; номер БД НИКОГДА не угадывается):
      1. реестр/``extra`` (см. ``_redis_from_registry``);
      2. best-effort резолвер по конфигу самого стенда (см.
         ``standkit_hub.redis_min.resolve_redis_from_stand_config`` —
         ``ConnectionStrings.config``/``appsettings.json``/прочие
         ``*.config``/``*.json`` в корне ``stand_dir``);
      3. ``None`` — вызывающая сторона обязана отдать 400 с понятным текстом.
    """
    from_registry = _redis_from_registry(stand)
    if from_registry is not None:
        return from_registry["host"], from_registry["port"], from_registry["db"]

    from_config = redis_min.resolve_redis_from_stand_config(stand.stand_dir)
    if from_config is not None:
        return from_config["host"], from_config["port"], from_config["db"]

    return "127.0.0.1", 6379, None


def _redis_number(stand: Stand) -> Optional[int]:
    """
    Номер БД Redis стенда — реестр в приоритете, иначе best-effort резолв из
    конфига стенда (см. ``_redis_connect_params``). ``None``, если не найден
    нигде — используется UI (``/api/stands``), чтобы дизейблить кнопку
    "Очистить Redis" только когда db реально нигде не найден.
    """
    if stand.transport == Transport.SERVER:
        return None
    _, _, db = _redis_connect_params(stand)
    return db


def _is_external(stand: Stand, process_state: str) -> bool:
    """
    True, если стенд ЖИВ, но поднят вне диспетчера — процесс отвечает (проба
    ``process`` = ok, она смотрит и на TCP-порт), а живого pidfile у диспетчера
    нет (см. ``standkit.lifecycle.is_managed``).

    Только для локальных kestrel-стендов: у iis/docker/k8s объект управления
    глобальный (сайт/контейнер/деплоймент), понятия «поднят не нами» там нет —
    ``docker stop`` работает независимо от того, кто запускал контейнер.
    Ошибки чтения pidfile трактуем как «не внешний»: бейдж — подсказка, он не
    имеет права ронять список стендов.
    """
    if stand.transport != Transport.LOCAL or stand.host_kind != HostKind.KESTREL:
        return False
    if process_state != "ok":
        return False
    try:
        return not _lifecycle.is_managed(stand)
    except OSError:
        return False


# --- кэш конфига и реестра ---------------------------------------------------
#
# Оба JSON'а раньше перечитывались с диска на КАЖДЫЙ запрос (а на дашборде их
# несколько в секунду). Кэшируем в памяти, инвалидируя по «отпечатку» файла
# (mtime в наносекундах + размер): файл правят и снаружи — руками, MCP BPMkit,
# другим экземпляром хаба — поэтому кэш обязан замечать чужие изменения сам, а
# не только собственные записи.

_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict[str, tuple[Optional[tuple[int, int]], HubConfig]] = {}
_REGISTRY_CACHE: dict[str, tuple[Optional[tuple[int, int]], Registry]] = {}


def _file_stamp(path: Path) -> Optional[tuple[int, int]]:
    """Отпечаток файла для инвалидации кэша. ``None`` — файла нет (это норма)."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def invalidate_caches() -> None:
    """
    Сбрасывает кэш конфига и реестра.

    Вызывается ПОСЛЕ собственных записей хаба (сохранение настроек,
    регистрация стенда): на грубом mtime (FAT/сетевые диски) отпечаток файла
    мог не измениться, и следующий GET отдал бы устаревшие данные.
    """
    with _CACHE_LOCK:
        _CONFIG_CACHE.clear()
        _REGISTRY_CACHE.clear()


def _load_config(config_path: Path) -> HubConfig:
    key = str(config_path)
    stamp = _file_stamp(config_path)
    with _CACHE_LOCK:
        cached = _CONFIG_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    config = HubConfig.load(config_path)
    with _CACHE_LOCK:
        _CONFIG_CACHE[key] = (stamp, config)
    return config


def _registry_path_of(config: HubConfig) -> Path:
    return Path(config.registry_path) if config.registry_path else default_registry_path()


def _load_registry(config: HubConfig, *, fresh: bool = False) -> Registry:
    """
    Реестр стендов по пути из конфига — из кэша, если файл не менялся.

    ``fresh=True`` обязателен для путей, которые собираются реестр МЕНЯТЬ
    (``add_existing``/``save``): ``Registry`` — изменяемый объект, и отдавать
    один и тот же экземпляр на мутацию и на параллельные чтения нельзя.
    """
    reg_path = _registry_path_of(config)
    key = str(reg_path)
    stamp = _file_stamp(reg_path)
    if not fresh:
        with _CACHE_LOCK:
            cached = _REGISTRY_CACHE.get(key)
            if cached is not None and cached[0] == stamp:
                return cached[1]
    registry = Registry.load(reg_path)
    if not fresh:
        with _CACHE_LOCK:
            _REGISTRY_CACHE[key] = (stamp, registry)
    return registry


# --- сборка снапшота состояния стендов ---------------------------------------

# Состояние пробы в ответе, когда пробы ЕЩЁ НЕ ВЫПОЛНЯЛИСЬ (ответ на
# ``?probe=0`` либо первый заход, пока фоновый опрос не завершил круг).
# Отдельное значение, а не "unknown": "unknown" — это честный результат
# выполненной проверки («проверить нечем»), а здесь проверки просто не было.
PENDING_PROBE_STATE = "pending"


def _stand_entry(name: str, stand: Stand, status) -> dict:
    """
    Одна строка таблицы стендов для ``GET /api/stands``.

    ``status is None`` означает «пробы не выполнялись» — все состояния
    получают ``PENDING_PROBE_STATE``, а не выдуманный OK/DOWN.
    """
    status_dict = status.to_dict() if status else None
    http_state = status.http.value if status else PENDING_PROBE_STATE
    db_state = status.db.value if status else PENDING_PROBE_STATE
    redis_state = status.redis.value if status else PENDING_PROBE_STATE
    process_state = status.process.value if status else PENDING_PROBE_STATE
    # Таблица стендов показывает каталог логов BPMkit-ПРОЕКТА
    # (<extra["docs_folder"]>/logs, scaffold, НЕ extra["logs_path"] — тот
    # указывает на каталог логов самого стенда) — источник "stand" здесь не
    # запрашивается ни query-параметром, ни выбором пользователя (тот выбор —
    # только у панели "Текущее состояние"/сплит-меню ниже).
    logs_dir = logs_browser.resolve_logs_dir(stand, source="bpmkit")
    logs_path = str(logs_dir) if logs_dir else (logs_browser.raw_logs_path(stand, "bpmkit") or None)
    # Флаг для UI: доступен ли источник логов "Логи BPMkit-проекта" у ЭТОГО
    # стенда — задан extra["docs_folder"] И каталог <docs_folder>/logs реально
    # существует (см. logs_browser.resolve_logs_dir). Используется, чтобы
    # дизейблить соответствующий пункт сплит-меню "Открыть папку логов".
    bpmkit_logs_available = logs_dir is not None
    # Схему берём из записи: стенд за TLS по http:// не откроется, а ссылка
    # «Открыть стенд» в дашборде вела бы в никуда (см. Stand.stand_scheme).
    # у удалённого стенда — stand_url (порт по схеме), см. Stand.web_url.
    http_url = stand.web_url()
    return {
        "name": name,
        "transport": stand.transport.value,
        # Тип хоста (kestrel/iis/docker/k8s) — отдельным полем верхнего уровня:
        # от него зависит и подпись в списке, и то, какие действия вообще имеют
        # смысл (у docker/k8s объект управления глобальный, см. _is_external).
        "host_kind": stand.host_kind.value,
        # Адрес агента для стендов на транспорте `agent`: список обязан показывать,
        # НА КАКУЮ машину уходит управление. У локальных стендов поля нет (``None``),
        # а не пустая строка — «не применимо» и «не заполнено» это разные вещи.
        "agent": (stand.agent_url or None) if stand.transport == Transport.AGENT else None,
        # Хост удалённого стенда без агента — для колонки
        # «удалённый · http · <хост>». У прочих транспортов ключа нет.
        "remote_host": (
            (stand.stand_host or None)
            if stand.effective_transport == Transport.HTTP
            # у записи «agent на сам стенд» хост берётся из адреса (stand_url), не из дефолта
            and not (stand.transport == Transport.AGENT and stand.stand_host in ("127.0.0.1", ""))
            else None
        ),
        # Адрес BPMkit Server у стенда transport=server (колонка «Расположение»).
        "server_url": (stand.server_url() if stand.transport == Transport.SERVER else None),
        # Когда последний раз проверен удалённый стенд без агента (они опрашиваются редко,
        # см. client.REMOTE_PROBE_INTERVAL_SEC); у прочих None.
        "checked_at": ((status.details.get("checked_at") if status else None) or None),
        # Предупреждение по записи, которую диспетчер трактует не буквально
        # (legacy agent без agent_url → http). None — трактовка прямая.
        "transport_warning": stand.transport_warning,
        "status": status_dict,
        # ``reason`` у http/redis — тот же приём, что у process.reason: без него
        # наружу уходил голый "down"/"—", и оператор не мог отличить закрытый
        # порт от TLS-ошибки, а «не настроено» от «настроено, но недоступно»
        #. Источник — StandStatus.details, см. health.check_stand.
        "http": {
            "url": http_url,
            "state": http_state,
            "reason": (status.details.get("http_reason") if status else None),
        },
        # ``type`` — СУБД записи (postgres/mssql/...): состояние базы без её типа
        # оператору ничего не говорит, а тип уже есть в реестре.
        "db": {"name": stand.db_name or None, "type": stand.db_type or None,
               "state": db_state},
        "redis": {
            "number": _redis_number(stand),
            "state": redis_state,
            "reason": (status.details.get("redis_reason") if status else None),
        },
        "process": {
            "state": process_state,
            "transport": stand.transport.value,
            "logs_path": logs_path,
            # Стенд жив, но поднят МИМО диспетчера (нет живого pidfile) —
            # Стоп/Рестарт по нему потребуют усыновления. Показываем это
            # бейджем ДО того, как пользователь нажмёт кнопку и получит отказ.
            "external": _is_external(stand, process_state),
            # Причина состояния от бэкенда хостинга (IIS: «сайт остановлен» /
            # «пул остановлен» / «порт держит http.sys, 503»), см.
            # health.check_stand.
            "reason": (status.details.get("process_reason") if status else None),
            # Остановленные службы IIS (WAS/W3SVC): UI показывает отдельный бейдж
            # «службы IIS остановлены» вместо up/down, см. hosting.IisState.
            "services_down": [
                item.strip()
                for item in str((status.details.get("process_services_down") if status else "") or "").split(",")
                if item.strip()
            ],
        },
        "logs": {"bpmkit_available": bpmkit_logs_available},
    }


def build_snapshot(config_path: Path, *, probe: bool = True) -> StatusSnapshot:
    """
    Собирает снапшот состояния всех стендов.

    ``probe=False`` — БЕЗ единой сетевой пробы: только реестр (мгновенно,
    сколько бы недоступных стендов в нём ни было). ``probe=True`` — полный
    параллельный опрос через ``FederatedClient.status_all`` (может быть
    медленным — вызывается из фонового потока поллера, не из обработчика).

    ``RegistryError`` пробрасывается наружу: вызывающий (обработчик — 500,
    поллер — снапшот с ``error``) решает, как о нём сообщить.
    """
    config = _load_config(config_path)
    registry = _load_registry(config)
    statuses = FederatedClient(registry).status_all() if probe else {}
    stands = [_stand_entry(name, registry.get(name), statuses.get(name)) for name in registry.names()]
    return StatusSnapshot(
        stands=stands,
        default=registry.default,
        probed=probe,
        generated_at=time.time(),
        sources=_snapshot_sources(config_path),
    )


def _snapshot_sources(config_path: Path) -> tuple:
    """
    Отпечаток файлов, из которых собран снапшот: конфиг хаба и реестр стендов.

    Сверяется при отдаче кэшированного снапшота (см. ``_api_stands``): если
    реестр изменился, состав стендов в снапшоте уже неверен, и отдавать его
    нельзя, каким бы свежим он ни был по времени.
    """
    try:
        config = _load_config(config_path)
        return (_file_stamp(config_path), _file_stamp(_registry_path_of(config)))
    except (OSError, RegistryError):
        # Не смогли снять отпечаток — считаем источники «неизвестными».
        # Пустой кортеж не совпадёт ни с чем, и снапшот будет пересобран.
        return ()


# --- канал обновлений издателя (companion) -----------------------------------
#
# Ядро знает о канале ровно три вещи: есть ли пакет, как спросить у него статус
# и как попросить выполнить одно из разрешённых действий (``COMPANION_ACTION_ROUTES``). Никакой логики
# канала (лицензия, подписи, сеть) здесь нет и быть не должно — она целиком
# живёт в ``standkit_companion``.

#: Свободная редакция — пакета канала рядом нет.
EDITION_FREE = "free"
#: Редакция с каналом обновлений издателя.
EDITION_COMPANION = "companion"

#: Маршрут → имя действия раннера (``CompanionRunner.run_action``). Имена
#: действий НЕ повторяют URL дословно: URL — часть публичного контракта фронта,
#: а имена действий принадлежат каналу, и таблица делает эту границу видимой.
COMPANION_ACTION_ROUTES = {
    "/api/companion/sync": "sync_patterns",
    "/api/companion/check-update": "check_update",
    "/api/companion/stage-update": "stage_update",
    "/api/companion/apply-update": "apply_update",
    "/api/companion/rollback": "rollback",
    "/api/companion/revocations": "refresh_revocations",
    # установщик как артефакт обновления. «Скачать установщик» —
    # подготовка с полной проверкой подписи и kind; «Установить обновление» — ЗАПУСК
    # подготовленного установщика (тихо, /VERYSILENT), который сам останавливает и
    # поднимает диспетчер. Только явное действие человека — планировщик сюда не ходит.
    "/api/companion/stage-installer": "stage_installer",
    "/api/companion/apply-installer": "apply_installer",
    # два новых узких потока — диспетчер (kind=hub,
    # самообновление exe) и скиллы/плагин (kind=skills). «Проверить» экономит
    # трафик, «скачать» полностью проверяет подпись/kind, «применить» — только
    # явное действие человека (SECURITY.md §4.1); планировщик сюда не ходит.
    "/api/companion/check-hub": "check_hub",
    "/api/companion/stage-hub": "stage_hub",
    "/api/companion/apply-hub": "apply_hub",
    "/api/companion/check-skills": "check_skills",
    "/api/companion/stage-skills": "stage_skills",
    "/api/companion/apply-skills": "apply_skills",
    # снять запрет автоматической установки с плохих версий (откат, исчерпанные
    # попытки) — локально, без сети; ручная установка этих версий доступна и так.
    "/api/companion/clear-bad-versions": "clear_bad_versions",
}

#: Ручные скачивания, которые канал выполняет в фоновом потоке.
COMPANION_BACKGROUND_ACTIONS = frozenset({"stage_update", "stage_installer"})

#: Действия, которые умеют адресоваться к конкретной версии (тело
#: ``{"version": "0.307.0"}``). Для остальных поле в теле игнорируется — молча,
#: потому что лишний ключ в JSON не повод отказать пользователю в операции.
COMPANION_VERSION_ACTIONS = frozenset({"stage_update", "rollback",
                                       "stage_installer", "apply_installer",
                                       "check_hub", "stage_hub",
                                       "check_skills", "stage_skills",
                                       "clear_bad_versions"})

#: ``CompanionError.kind`` → HTTP-код. Смысл группировки, а не «все ошибки 500»:
#:
#: * **402** — нужна лицензия или действие с ней: ключа нет, он отозван, истёк,
#:   не вступил в силу, конверт не распознан или его подпись не подтверждена.
#:   Единственная группа, которую чинит сам пользователь, обратившись к издателю;
#: * **503** — канал временно не может работать: рядом нет CLI BPMkit, у которого
#:   спрашивается лицензионный контекст. Ровно тот же код, что и у отсутствующего
#:   пакета канала, — обе ситуации означают «возможность сейчас недоступна»;
#: * **409** — конфликт с текущим состоянием: применять нечего, откатываться
#:   некуда. Запрос корректен, но противоречит тому, что есть на диске;
#: * **502** (умолчание) — отказ на стороне канала/бэкенда издателя: сеть,
#:   неразобранный ответ, несошедшаяся контрольная сумма, недействительная
#:   подпись артефакта. Хаб здесь — шлюз к чужой системе, и 502 честнее 500.
COMPANION_ERROR_STATUS = {
    "no_license": 402,
    "revoked": 402,
    "expired": 402,
    "invalid_envelope": 402,
    "signature_invalid": 402,
    "not_yet_valid": 402,
    "context_unavailable": 503,
    # CLI запускается (холодный старт) -- «повторите позже», не «CLI нет».
    "context_starting": 503,
    "nothing_staged": 409,
    "nothing_to_rollback": 409,
    # установщик не опубликован для этой версии / хабу без прав его не
    # запустить — оба противоречат текущему состоянию, а не «отказ бэкенда».
    "installer_not_available": 409,
    "elevation_required": 409,
    # симметрично installer_not_available — версия/файл ещё
    # не опубликованы издателем, противоречит текущему состоянию бэкенда, не
    # отказ канала.
    "hub_not_available": 409,
    "skills_not_available": 409,
    # pip-установка не умеет подменить себя — запрос корректен, но
    # противоречит РЕЖИМУ установки (тоже конфликт состояния, не отказ сети).
    "self_update_unsupported": 409,
}
COMPANION_ERROR_STATUS_DEFAULT = 502

#: Текст для свободной редакции. Отвечаем 503, а НЕ 404: маршрут существует и
#: будет работать после установки платной редакции — недоступна возможность, а
#: не адрес. 404 в этом месте читается как «опечатка в URL» и уводит и
#: пользователя, и поддержку не туда.
COMPANION_UNAVAILABLE_MESSAGE = (
    "Канал обновлений недоступен: установлена свободная редакция BPMkitStand"
)

#: Текст для выключенного главного рубильника (``companion.enabled = false``).
COMPANION_DISABLED_MESSAGE = "Канал обновлений выключен в настройках"


#: Поля секции ``companion``, которых НЕТ в диалоге настроек. Они
#: продолжают жить в файле конфига и читаться каналом — это override издателя
#: (стенд бэкенда, строгий режим подписи паттернов, отдельный интервал отзыва в
#: старых конфигах), а не пользовательская настройка:
#:
#: * ``backend_url`` — адрес издателя; менять его через UI незачем, а ошибка в
#:   нём выключает канал целиком;
#: * ``revocations`` — цикл отзыва больше не настраивается вовсе: он всегда
#:   включён и тикает с частотой паттернов (см. ``CompanionRunner._enabled``);
#: * ``require_pattern_signature`` — строгий режим, который сегодня просто
#:   выключил бы канал (подписи markdown у издателя ещё нет);
#: * ``auto_stage_release`` — прежний флажок «скачивать заранее»: подготовку
#:   теперь решает режим обновлений ``update_mode``, а поле только читается.
#:
#: Скрытие двустороннее: ``GET /api/settings`` их не отдаёт, ``POST`` — не
#: принимает (присланные молча игнорируются, а не затирают файл).
_UI_HIDDEN_COMPANION_FIELDS = ("backend_url", "revocations", "require_pattern_signature",
                               "auto_stage_release")

#: Поля секции ``companion``, которые UI показывает, но НЕ меняет: кольцо раскатки
#: задают установка (параметр мастера) и CLI BPMkit, окно «Обновления» его только
#: показывает. ``POST /api/settings`` их молча игнорирует.
_UI_READONLY_COMPANION_FIELDS = ("update_ring",)


def strip_ui_hidden_companion(section: object) -> dict:
    """Секция ``companion`` без полей, которых нет в UI (см. ``_UI_HIDDEN_COMPANION_FIELDS``)."""
    if not isinstance(section, dict):
        return {}
    return {key: value for key, value in section.items()
            if key not in _UI_HIDDEN_COMPANION_FIELDS}


def strip_ui_readonly_companion(section: object) -> dict:
    """Присланная формой секция без полей «только для чтения» (см.
    ``_UI_READONLY_COMPANION_FIELDS``) — применяется к ``POST``, не к ``GET``."""
    if not isinstance(section, dict):
        return {}
    return {key: value for key, value in section.items()
            if key not in _UI_READONLY_COMPANION_FIELDS}


def companion_update_mode_error(section: object) -> str:
    """Текст ошибки, если присланный ``update_mode`` не из ``UPDATE_MODES``, иначе пусто.

    Режим обновлений — единственное поле секции, которое ОТКАЗЫВАЕТ, а не
    нормализуется молча: опечатка в нём меняет, будет ли машина ставить
    обновления без человека, и «сохранено» с подменённым значением хуже ошибки.
    """
    if not isinstance(section, dict) or "update_mode" not in section:
        return ""
    if normalize_update_mode(section.get("update_mode")):
        return ""
    return ("поле companion.update_mode: ожидается одно из "
            + ", ".join(UPDATE_MODES))


def _install_needs_admin() -> bool:
    """Нужны ли права администратора установке обновления.

    Да -- если BPMkit стоит «для всех пользователей» (запись установщика о режиме: тихая
    установка без прав откажет, даже когда каталог открыт на запись) либо каталог
    установки не пишется процессом диспетчера; при установке «для меня» он в профиле
    пользователя. Запись проверяется созданием файла: ``os.access`` на Windows
    ACL каталога не читает. Каталог -- того exe, из которого запущен диспетчер, иначе
    найденной установки. Установки не нашли или не смогли проверить -- нет.
    """
    try:
        if _installed_exe.is_machine_install_only():
            return True
        if _installed_exe.is_frozen_hub_executable(sys.executable):
            directory = os.path.dirname(sys.executable)
        else:
            dirs = _installed_exe.install_dirs()
            if not dirs:
                return False
            directory = dirs[0]
        if not os.path.isdir(directory):
            return False
        fd, name = create_exclusive(directory, prefix=".bpmkit-hub-write-probe-", attempts=3)
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001 -- best-effort: без признака не тревожим
        return False
    try:
        os.close(fd)
        os.unlink(name)
    except OSError:
        pass
    return False


def companion_patterns_summary(status: object) -> Optional[dict]:
    """``{"version": ..., "count": ...}`` для верхнего уровня статуса канала.

    Данные берутся из СОСТОЯНИЯ канала (``state.patterns``), а не запрашиваются
    заново: статус обязан отвечать мгновенно. Ключ не добавляется вовсе, если
    сказать нечего (канал ещё ни разу не применял паттерны) — пустая карточка
    «версия —, паттернов —» хуже её отсутствия: UI покажет её только когда есть что
    показывать.
    """
    if not isinstance(status, dict):
        return None
    state = status.get("state")
    patterns = state.get("patterns") if isinstance(state, dict) else None
    if not isinstance(patterns, dict):
        return None
    version = patterns.get("latest_version") or None
    try:
        count = int(patterns.get("applied_count") or 0)
    except (TypeError, ValueError):
        count = 0
    if not version and not count:
        return None
    return {"version": version, "count": count}


def companion_available() -> bool:
    """Установлена ли редакция с каналом обновлений.

    Спрашивается именно ``is_available()``, а не «модуль импортировался»: пакет
    оставляет себе право честно ответить «я здесь, но в этом окружении не
    работаю». Любое исключение из чужого кода трактуется как «недоступен» — на
    этот вопрос у хаба обязан быть ответ при любом состоянии платной редакции.
    """
    if _companion is None or _companion_runner is None:
        return False
    try:
        return bool(_companion.is_available())
    except Exception:  # noqa: BLE001 - битая редакция не роняет ядро
        return False


def companion_edition() -> str:
    """``"companion"`` или ``"free"`` — то, что уходит в ``/api/version``."""
    return EDITION_COMPANION if companion_available() else EDITION_FREE


def companion_describe() -> dict:
    """Карточка канала для ``/api/version`` (пустая в свободной редакции)."""
    if not companion_available():
        return {}
    try:
        described = _companion.describe()
    except Exception:  # noqa: BLE001 - см. companion_available
        return {}
    return described if isinstance(described, dict) else {}


def companion_error_status(kind: str) -> int:
    """HTTP-код по ``CompanionError.kind`` (см. ``COMPANION_ERROR_STATUS``)."""
    return COMPANION_ERROR_STATUS.get(kind or "", COMPANION_ERROR_STATUS_DEFAULT)


def _is_companion_error(exc: BaseException) -> bool:
    """Типизированный ли это отказ канала.

    Проверка через ``getattr``-импорт, а не через глобальный ``except
    CompanionError``: класса может не существовать вовсе (свободная редакция), и
    ссылаться на него в теле обработчика — значит уронить ядро ``NameError`` там,
    где оно обязано работать. Импорт локальный и защищённый по той же причине,
    что и импорт самого пакета в шапке модуля.
    """
    if _companion is None:
        return False
    try:
        from standkit_companion.errors import CompanionError
    except Exception:  # noqa: BLE001 - битая редакция не роняет обработку ошибки
        return False
    return isinstance(exc, CompanionError)


def companion_error_payload(exc) -> tuple[int, dict]:
    """``CompanionError`` → (HTTP-код, тело ответа).

    Ключ ``error`` обязателен и обязан быть человеческим текстом: именно его
    читает фронт (``handleResponse`` в app.js) и показывает пользователю. Машинные
    поля (``kind``/``retriable``/``user_visible``) идут рядом — по ним UI решает,
    предлагать ли повтор и поднимать ли отказ как проблему, а не как строку в
    подробностях. Решение принимает канал, а не хаб: подменять его здесь своей
    таблицей значило бы завести вторую, расходящуюся.
    """
    info = exc.to_dict() if hasattr(exc, "to_dict") else {}
    title = str(info.get("title") or "Ошибка канала обновлений")
    message = str(info.get("message") or "")
    text = f"{title}: {message}" if message and message != title else title
    return companion_error_status(str(info.get("kind") or "")), {
        "error": text,
        "kind": info.get("kind") or "unknown",
        "detail": info.get("detail") or "",
        "retriable": bool(info.get("retriable")),
        "user_visible": bool(info.get("user_visible")),
    }


def companion_status(config_path: Path, runner=None) -> dict:
    """Карточка канала: у живого раннера — ``status()``, иначе — снимок с диска.

    Раннера может не быть по двум ПОЛНОСТЬЮ разным причинам: канал выключен
    настройкой либо его поток не поднялся. В обоих случаях UI обязан показать
    состояние, а не пустоту, — за это отвечает ``status_snapshot`` (та же форма
    ответа, ``running: false``, сроки следующего запуска отсутствуют).
    """
    if runner is not None:
        return runner.status()
    return _companion_runner.status_snapshot(config_path)


def merge_companion_section(current: dict, incoming: object) -> dict:
    """Слить присланную секцию ``companion`` поверх текущей, НЕ теряя непереданное.

    Зачем отдельная функция. ``_api_settings_post`` мержит тело в конфиг обычным
    ``dict.update`` — он ПЛОСКИЙ, и вложенная секция заменяется целиком. Для
    ``agents`` это правильно (список — атомарное значение), а для ``companion``
    губительно: форма, приславшая только ``{"companion": {"enabled": true}}``,
    молча обнулила бы адрес бэкенда, путь к CLI и все три интервала, потому что
    ``CompanionSettings.from_dict`` достроит недостающее ДЕФОЛТАМИ. Пользователь
    при этом увидел бы «Настройки сохранены».

    Мержим два уровня: сама секция и вложенные циклы (``patterns``/``releases``/
    ``revocations``) — глубже структуры нет. Валидация и КЛАМП интервала остаются
    за ``CompanionSettings.from_dict``: свою вторую границу здесь не заводим,
    иначе они разойдутся (в конфиге границы уже есть — см. ``CompanionCycle``).
    """
    merged = dict(current or {})
    if not isinstance(incoming, dict):
        return merged
    for key, value in incoming.items():
        if key in _companion_cycle_names() and isinstance(value, dict):
            cycle = dict(merged.get(key) or {})
            cycle.update(value)
            merged[key] = cycle
        else:
            merged[key] = value
    # Режим обновлений главнее прежнего флажка ``releases.enabled`` (он его зеркало):
    # флажок, присланный без режима, переводится в режим, иначе ``from_dict`` молча
    # вернул бы его к значению режима.
    return sync_legacy_releases_toggle(merged, incoming)


def _companion_cycle_names() -> tuple:
    """Имена циклов канала. Берутся у самого канала, если он установлен, — там
    они и объявлены (``runner.CYCLES``). В свободной редакции секция всё равно
    присутствует в конфиге (см. ``HubConfig.companion``), поэтому имена нужны и
    без пакета — держим их дословной копией с явной ссылкой на источник."""
    if _companion_runner is not None:
        try:
            return tuple(_companion_runner.CYCLES)
        except Exception:  # noqa: BLE001 - битая редакция не роняет настройки
            pass
    return ("patterns", "releases", "revocations")


def build_companion_runner(config_path: Path):
    """Собрать и запустить планировщик канала. Возвращает ``(раннер, ошибка)``.

    Отказ старта НЕ поднимается наружу: хаб — про управление стендами, и канал
    обновлений не имеет права помешать ему подняться. Текст отказа возвращается
    вторым элементом и живёт на сервере (``companion_error``), чтобы попасть в
    статус, а не потеряться.
    """
    try:
        runner = _companion_runner.build_runner(config_path)
        runner.start()
        return runner, ""
    except Exception as exc:  # noqa: BLE001 - см. докстринг
        return None, f"канал обновлений не запущен: {type(exc).__name__}: {exc}"


def _cleanup_stale_elevated_ops(server: "HubHTTPServer") -> None:
    """
    Чистит записи об одноразовых операциях с правами, старше
    ``2 × HANDOFF_TTL_SEC`` — вызывается ПОД ``elevated_op_lock`` при каждом
    новом ``POST /api/hub/elevated-op``.

    ЗАЧЕМ. ``GET /api/hub/elevated-op/<op_id>`` сам подчищает свою запись при
    любом исходе (ok/error/expired), но если фронт ПЕРЕСТАЛ опрашивать
    конкретный ``op_id`` (закрыл вкладку, потерял связь) — запись осталась бы
    в ``elevated_ops``/``elevated_op_stands`` НАВСЕГДА, а вместе с ней —
    "занятый" стенд, для которого новая операция вечно получала бы 409.
    Двойной TTL — запас: настоящий опрос обычно укладывается в один TTL.
    """
    stale_ttl = 2 * _elevation.HANDOFF_TTL_SEC
    now = time.monotonic()
    stale_ids = [
        op_id for op_id, entry in server.elevated_ops.items() if now - entry["started_at"] > stale_ttl
    ]
    for op_id in stale_ids:
        entry = server.elevated_ops.pop(op_id, None)
        if entry is None:
            continue
        server.elevated_op_stands.discard(entry.get("stand"))
        result_file = entry.get("result_file")
        if result_file is not None:
            try:
                Path(result_file).unlink()
            except OSError:
                pass


def _resolve_stand_action(
    config_path: Path, name: str, action: str, *, force: bool = False
) -> "tuple[int, dict]":
    """
    Общее ядро выполнения stand-действия (start/stop/restart) над записью
    реестра — код и тело ответа, БЕЗ похода в HTTP.

    ЗАЧЕМ ОБЩАЯ ФУНКЦИЯ. Ровно эту же классификацию ошибок (в т.ч.
    ``elevation_required`` при ``IisElevationError``) должен видеть не только
    ``POST /api/stand/<name>/<action>``, но и одноразовый elevated-процесс
    (``standkit_hub.elevated_op`` п.6) — там нет HTTP-хендлера
    вовсе, но исход операции пишется в тот же формат (``{"ok": true, "pid"?}``
    / ``{"error": ...}``), чтобы не заводить вторую, неизбежно расходящуюся
    копию этой логики.
    """
    config = _load_config(config_path)
    registry = _load_registry(config)
    if name not in registry:
        return 404, {"error": f"стенд '{name}' не найден"}
    client = FederatedClient(registry)
    try:
        if action in ("stop", "restart"):
            result = getattr(client, action)(name, force=force)
        else:
            result = getattr(client, action)(name)
    except (RemoteCallError, SecretError) as exc:
        return 502, {"error": str(exc)}
    except AdoptionRequired as exc:
        # Стенд поднят вне диспетчера, найден валидный кандидат — НЕ
        # убиваем ничего молча: отдаём кандидата фронту (409), тот
        # показывает подтверждение и повторяет запрос с ?force=1.
        return 409, {"error": str(exc), "adopt_required": True, "candidate": exc.candidate.to_dict()}
    except AdoptionUnavailable as exc:
        return 404, {"error": str(exc)}
    except LifecycleError as exc:
        # Понятная причина отказа (dotnet не найден в PATH, процесс умер сразу
        # после старта, стенд запущен не диспетчером и т.п.) — фронт обязан
        # показать текст пользователю, а не просто "ошибка".
        return 400, {"error": str(exc)}
    except IisElevationError as exc:
        # Отдельно ОТ обычного HostingError (перехват — ПЕРЕД ним): appcmd
        # отказал именно из-за нехватки прав администратора, и фронт должен
        # предложить кнопку "Перезапустить с правами администратора" /
        # "Выполнить с правами администратора", а не общий текст ошибки без
        # признака.
        return 400, {"error": str(exc), "elevation_required": True}
    except HostingError as exc:
        # Прочий отказ бэкенда хостинга (appcmd/docker/kubectl не найден,
        # App Pool/контейнер/деплоймент не остановился и т.п.) — честный
        # текст ошибки пользователю (включая stderr команды), а не молчаливый
        # 500.
        return 400, {"error": str(exc)}
    except NotImplementedError as exc:
        return 400, {"error": str(exc)}
    payload: dict = {"ok": True}
    if action in ("start", "restart") and isinstance(result, int):
        payload["pid"] = result
    return 200, payload


def make_handler(
    *,
    config_path: Path,
    session_token: str,
    web_dir: Optional[Path] = None,
    max_body_bytes: int = _security.DEFAULT_MAX_BODY_BYTES,
    max_logs_n: int = _security.DEFAULT_MAX_LOGS_N,
    desktop_mode: bool = False,
    insecure_mode: bool = False,
) -> type:
    """
    Фабрика класса-обработчика запросов хаба с "захваченными" зависимостями
    (путь конфига, сессионный токен, каталог статики) — по тому же принципу,
    что ``standkit_agent.server.make_handler``.
    """
    web_dir = web_dir or _DEFAULT_WEB_DIR
    web_snapshot = _snapshot_web_dir(web_dir)
    web_fallback_logged: "set[str]" = set()

    def _note_web_fallback(rel: str) -> None:
        if rel in web_fallback_logged:
            return
        web_fallback_logged.add(rel)
        _log.warning(
            "статика %s пропала с диска (%s) -- отдаю копию из памяти процесса; "
            "перезапустите диспетчер, чтобы вернуть каталог web/", rel, web_dir)

    class Handler(BaseHTTPRequestHandler):
        server_version = "standkit-hub/0.1"
        timeout = 30.0

        # --- вспомогательные ---

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - сигнатура BaseHTTPRequestHandler
            # У хаба нет отдельного аудит-лога (в отличие от агента) — но
            # стандартный access-лог http.server в stderr всё равно приглушаем,
            # чтобы не шуметь секретными путями (/api/secret/<ref>) в консоли.
            pass

        def end_headers(self) -> None:
            # Метка «здесь живой standkit-hub» на КАЖДОМ ответе, включая 401 и
            # 404. Нужна single-instance проверке (см. probe_hub_instance):
            # второй запуск по ярлыку должен отличить свой уже работающий
            # экземпляр от чужого сервиса, занявшего порт, НЕ предъявляя
            # токена — а значит, судить можно только по неаутентифицированному
            # ответу. Версия в значении — диагностика, не контракт: сравнивать
            # её не нужно, важен сам факт заголовка.
            self.send_header(HUB_IDENTITY_HEADER, _standkit_version)
            super().end_headers()

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _hub_port(self) -> int:
            return int(self.server.server_address[1])

        def _hub_host(self) -> str:
            """Адрес, на котором СЕЙЧАС слушает хаб (M15: пробрасывается в relaunch, если не 127.0.0.1)."""
            return str(self.server.server_address[0])

        def _presented_token(self) -> Optional[str]:
            header = self.headers.get(_security.TOKEN_HEADER_NAME)
            if header:
                return header
            return _security.extract_cookie_token(self.headers.get("Cookie", ""))

        def _authorize_read(self) -> bool:
            """GET /api/* — токен из cookie ИЛИ заголовка. 401 при несовпадении."""
            if not _security.tokens_match(self._presented_token(), session_token):
                self._send_json(401, {"error": "unauthorized"})
                return False
            return True

        def _authorize_mutation(self) -> bool:
            """POST/DELETE /api/* — явный заголовок + локальный Origin/Referer. 403 при несовпадении."""
            header_token = self.headers.get(_security.TOKEN_HEADER_NAME)
            if not _security.tokens_match(header_token, session_token):
                self._send_json(403, {"error": "forbidden: missing or invalid X-Standkit-Token header"})
                return False
            origin = self.headers.get("Origin") or self.headers.get("Referer")
            if not _security.is_local_origin(origin, expected_port=self._hub_port()):
                self._send_json(403, {"error": "forbidden: origin/referer is not the local hub"})
                return False
            return True

        def _log_source_from_qs(self, parsed) -> Optional[str]:
            """
            Разбирает query-параметр ``source`` (какой источник логов стенда
            использовать — "stand" — логи самого стенда, "bpmkit" — логи,
            которые пишет BPMkit MCP). Дефолт — "stand" (см.
            ``logs_browser.DEFAULT_LOG_SOURCE``).

            При некорректном значении сразу отправляет 400 и возвращает
            ``None`` — вызывающая сторона обязана прервать обработку запроса.
            """
            qs = parse_qs(parsed.query)
            raw = (qs.get("source") or [logs_browser.DEFAULT_LOG_SOURCE])[0]
            if raw not in logs_browser.LOG_SOURCES:
                self._send_json(
                    400,
                    {"error": f"invalid source: {raw!r} (ожидается 'stand' или 'bpmkit')"},
                )
                return None
            return raw

        def _read_json_body(self, *, max_bytes: int) -> Optional[dict]:
            try:
                length = _security.validate_content_length(
                    self.headers.get("Content-Length"), max_bytes=max_bytes
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return None
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid JSON body"})
                return None
            if not isinstance(data, dict):
                self._send_json(400, {"error": "JSON body must be an object"})
                return None
            return data

        # --- статика ---

        def _serve_index(
            self,
            inject_token: Optional[str] = None,
            set_cookie: bool = False,
            view: str = _DEFAULT_VIEW,
        ) -> None:
            index_path = web_dir / "index.html"
            text = None
            if index_path.is_file():
                try:
                    text = index_path.read_text(encoding="utf-8")
                except OSError:
                    text = None
            if text is None:
                cached = web_snapshot.get("index.html")
                if cached is None:
                    self._send_json(500, {"error": "index.html не найден в пакете хаба"})
                    return
                _note_web_fallback("index.html")
                text = cached[0].decode("utf-8")
            # Токен инжектим в <meta> ТОЛЬКО аутентифицированному запросу (см.
            # _handle_root). Неаутентифицированному — плейсхолдер очищается в пустоту,
            # токен не утекает.
            text = text.replace("__STANDKIT_TOKEN__", inject_token or "")
            # Тема подставляется прямо в data-theme <html> — она применяется
            # ДО загрузки/выполнения JS, поэтому у пользователя тёмной темы нет
            # «вспышки» светлой. Источник правды — конфиг хаба, а не
            # localStorage браузера (см. HubConfig.theme).
            try:
                theme = _load_config(config_path).theme
            except OSError:
                theme = "auto"
            text = text.replace("__STANDKIT_THEME__", theme)
            # Версия сборки СТАТИКИ — берётся с ДИСКА, оттуда же,
            # откуда только что прочитан сам index.html, и потому может
            # отличаться от версии в памяти этого процесса. Расхождение и есть
            # признак «пакет обновили, а хаб не перезапустили»: страница
            # сверяет это значение с /api/version (app.js::checkVersionSkew).
            text = text.replace("__STANDKIT_BUILD__", on_disk_standkit_version(_standkit_version))
            # Режим отображения — тем же приёмом, что и тема: атрибут на <html>
            # проставлен ДО выполнения JS, поэтому компактное окно не успевает
            # мигнуть полноразмерным дашбордом.
            text = text.replace("__STANDKIT_VIEW__", normalize_view(view))
            body = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # index.html НЕ кэшируем: в нём сессионный токен в <meta> и
            # подставленная тема — обе величины меняются между запусками.
            self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header(
                    "Set-Cookie",
                    f"{_security.SESSION_COOKIE_NAME}={session_token}; HttpOnly; SameSite=Strict; Path=/",
                )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _serve_static(self, rel_path: str) -> None:
            """
            Отдаёт файл из ``web/`` с валидаторами кэша (``ETag`` +
            ``Last-Modified``) и умеет отвечать ``304 Not Modified`` на
            ``If-None-Match``/``If-Modified-Since``.

            Санитайзинг пути (traversal) — прежний, в ``sanitize_static_path``.
            """
            target = _security.sanitize_static_path(web_dir, rel_path)
            cached = None
            st = None
            if target is not None:
                try:
                    st = target.stat()
                except OSError:
                    st = None
            if st is None:
                # Файла на диске нет. Запасной ответ -- только из снимка, ключи которого
                # заведомо лежали внутри web/ (traversal через снимок невозможен).
                cached = web_snapshot.get(Path(rel_path).as_posix()) if rel_path else None
                if cached is None or ".." in Path(rel_path).parts or rel_path.startswith("/"):
                    self._send_json(404, {"error": "not found"})
                    return
                _note_web_fallback(rel_path)
                target = web_dir / rel_path

            if cached is not None:
                size, mtime_ns = len(cached[0]), cached[1]
                mtime = mtime_ns / 1e9
            else:
                size, mtime_ns, mtime = st.st_size, st.st_mtime_ns, st.st_mtime
            etag = _static_etag(size, mtime_ns)
            cache_control = _static_cache_control(target)
            last_modified = formatdate(mtime, usegmt=True)

            if _is_not_modified(self.headers, etag=etag, mtime=mtime):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_modified)
                self.send_header("Cache-Control", cache_control)
                self.end_headers()
                return

            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            body = cached[0] if cached is not None else target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_modified)
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _send_html(self, code: int, body: bytes, *, cache_control: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _serve_bpmkit_cookbook(self) -> None:
            """
            ``GET /bpmkit-cookbook`` — кукбук BPMkit (инструкция пользователя MCP)
            из локальной установки, пункт меню «Справка» в шапке.

            Без авторизации — как и ``/static/*``: это публичный документ
            поставки, путь к файлу фиксирован (профиль или ``{app}\\docs``,
            см. ``standkit_hub.bpmkit_cookbook``) и из запроса не берётся ничего.
            ``no-store``: канал обновлений подменяет файл без перезапуска хаба.
            Файла нет — не JSON-404, а человеческая страница с объяснением.
            """
            found = _bpmkit_cookbook.find_cookbook()
            if found is not None:
                try:
                    body = Path(found["path"]).read_bytes()
                except OSError:
                    body = None
                if body is not None:
                    self._send_html(200, body)
                    return
            self._send_html(404, _BPMKIT_COOKBOOK_MISSING_HTML.encode("utf-8"))

        def _handle_root(self, parsed) -> None:
            qs = parse_qs(parsed.query)
            token = (qs.get(_security.TOKEN_QUERY_PARAM) or [None])[0]
            authed_query = bool(token and _security.tokens_match(token, session_token))
            cookie_tok = _security.extract_cookie_token(self.headers.get("Cookie", ""))
            authed_cookie = _security.tokens_match(cookie_tok, session_token)
            view = normalize_view((qs.get("view") or [_DEFAULT_VIEW])[0])
            if authed_query or authed_cookie:
                # Аутентифицированный запрос: отдаём index с токеном в <meta>, чтобы
                # JS мог класть X-Standkit-Token в мутации (cookie HttpOnly, JS её не
                # читает). Cookie ставим, если пришли по ссылке ?t=. Без редиректа —
                # иначе токен теряется до загрузки JS (был баг 403 на мутациях).
                # Отметка ДО ответа: клиент, получивший страницу, уже видит актуальное состояние.
                self._note_session(authed=True)
                self._serve_index(
                    inject_token=session_token, set_cookie=authed_query, view=view
                )
            else:
                self._note_session(authed=False)
                self._serve_index(view=view)

        def _note_session(self, *, authed: bool) -> None:
            """отметить (или снять отметку) захода без подтверждённой сессии.

            Следующий запуск ярлыком по свежей отметке перезапустит хаб со свежим токеном
            (см. ``instance.should_takeover``). Токен в отметку не попадает."""
            state_file = getattr(self.server, "instance_state_file", None)
            if state_file is None:
                return
            if authed:
                _instance.clear_unauthorized(state_file)
                # первый заход со своим токеном -- сессия подтверждена; повторно файл
                # не пишем (на каждую загрузку страницы лишний ввод-вывод не нужен).
                if not getattr(self.server, "_session_ok_marked", False):
                    self.server._session_ok_marked = True
                    _instance.mark_session_confirmed(state_file)
            else:
                _instance.mark_unauthorized(state_file)

        # --- API: стенды ---

        def _poller(self) -> Optional[StatusPoller]:
            """
            Фоновый поллер сервера, если он есть.

            ``make_handler`` умышленно не требует поллера: класс-обработчик
            можно поднять и без него (тесты, встраивание) — тогда ``GET
            /api/stands`` честно опрашивает стенды синхронно, как раньше.
            """
            return getattr(self.server, "status_poller", None)

        # Тело ответа /api/stands: снапшот + интервал автообновления, который
        # фронт обязан применять (настройка refresh_interval_sec долго висела
        # в форме, ни на что не влияя, — см. app.js).
        def _stands_payload(self, snapshot: StatusSnapshot) -> dict:
            payload = snapshot.to_payload()
            try:
                payload["refresh_interval_sec"] = _load_config(config_path).refresh_interval_sec
            except OSError:
                pass
            return payload

        def _api_stands(self, parsed) -> None:
            qs = parse_qs(parsed.query)
            raw_probe = (qs.get("probe") or ["1"])[0]
            if raw_probe not in ("0", "1"):
                self._send_json(400, {"error": "invalid probe (ожидается 0 или 1)"})
                return
            want_probe = raw_probe == "1"

            poller = self._poller()
            if want_probe:
                if poller is not None:
                    snapshot = poller.snapshot()
                    # Снапшот годится, только если реестр и конфиг с момента
                    # его сборки не менялись. Иначе состав стендов в нём уже
                    # неверен (стенд зарегистрировали или удалили — в том
                    # числе мимо хаба), и отдавать его нельзя: пользователь
                    # увидел бы старый список до следующего тика поллера.
                    if snapshot is not None and snapshot.sources == _snapshot_sources(config_path):
                        self._send_json(200, self._stands_payload(snapshot))
                        return
                    if snapshot is not None:
                        # Источники разошлись — просим поллер пересобраться
                        # вне очереди, а сейчас отдаём мгновенный слепок с
                        # актуальным составом и probed=false.
                        poller.poke()
                    # Первый круг фонового опроса ещё не завершён — не держим
                    # браузер, отдаём мгновенный слепок реестра с probed=false.
                    # Фронт увидит флаг и переспросит.
                else:
                    # Поллера нет вовсе — синхронный опрос (прежнее поведение).
                    try:
                        self._send_json(200, self._stands_payload(build_snapshot(config_path, probe=True)))
                    except RegistryError as exc:
                        self._send_json(500, {"error": str(exc)})
                    return

            try:
                self._send_json(200, self._stands_payload(build_snapshot(config_path, probe=False)))
            except RegistryError as exc:
                self._send_json(500, {"error": str(exc)})

        def _api_events(self) -> None:
            """
            SSE-поток обновлений снапшота (``text/event-stream``).

            Заменяет опрос ``GET /api/stands`` таймером: сервер сам присылает
            новое состояние, как только фоновый поллер его собрал. Соединение
            держит один поток ``ThreadingHTTPServer`` — при остановке хаба
            поллер выставляет флаг остановки, и цикл ниже выходит.

            Авторизация — та же, что у прочих ``GET /api/*`` (``EventSource``
            не умеет слать кастомные заголовки, поэтому проверка проходит по
            session-cookie; она HttpOnly+SameSite=Strict, cross-origin поток
            открыть нельзя).
            """
            poller = self._poller()
            if poller is None:
                self._send_json(
                    503,
                    {"error": "фоновый опрос не запущен — используйте периодический GET /api/stands"},
                )
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

            # Д-3/живые SSE-потоки — единственный честный признак
            # «дашборд кто-то смотрит». Регистрируемся ПОСЛЕ отправки
            # заголовков (соединение состоялось) и снимаемся в finally, что бы
            # ни оборвало цикл, — иначе счётчик уехал бы вверх навсегда и
            # автовыход по простою не сработал бы уже никогда.
            self.server.sse_client_opened()

            version = 0
            try:
                # Рекомендация клиенту переподключаться не чаще, чем раз в
                # 5 секунд (браузер применяет её сам при обрыве).
                self.wfile.write(b"retry: 5000\n\n")
                self.wfile.flush()
                while not poller.is_stopping():
                    new_version, snapshot = poller.wait_for_change(version, _SSE_WAIT_SEC)
                    if poller.is_stopping():
                        break
                    if new_version == version or snapshot is None:
                        # Таймаут ожидания — heartbeat-комментарий: он же
                        # способ УЗНАТЬ об уходе клиента (write упадёт).
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    version = new_version
                    data = json.dumps(self._stands_payload(snapshot), ensure_ascii=False)
                    self.wfile.write(f"event: stands\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                # Клиент закрыл вкладку/оборвал соединение — штатный выход.
                return
            finally:
                self.server.sse_client_closed()

        def _api_stand_status(self, name: str) -> None:
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            client = FederatedClient(registry)
            try:
                status = client.status(name)
            except (RemoteCallError, SecretError) as exc:
                self._send_json(502, {"error": str(exc)})
                return
            except NotImplementedError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, status.to_dict())

        def _api_stand_logs(self, name: str, parsed) -> None:
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            qs = parse_qs(parsed.query)
            raw_n = (qs.get("n") or ["100"])[0]
            try:
                n = _security.clamp_logs_n(raw_n, max_n=max_logs_n)
            except (ValueError, TypeError):
                self._send_json(400, {"error": "invalid n"})
                return
            client = FederatedClient(registry)
            try:
                lines = client.logs(name, n)
            except (RemoteCallError, SecretError) as exc:
                self._send_json(502, {"error": str(exc)})
                return
            except NotImplementedError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"lines": lines})

        def _api_stand_state(self, name: str, parsed) -> None:
            """
            Текущее состояние стенда (то, что видно в консоли/PS-окне стенда) —
            tail основного лог-файла из выбранного источника (``source``,
            дефолт "stand" — см. ``logs_browser``). Не путать с /logs
            (standkit-managed лог для transport=local через lifecycle) — это
            отдельный источник, специфичный для того, как реально запущен
            стенд (зачастую — вне standkit).
            """
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            source = self._log_source_from_qs(parsed)
            if source is None:
                return
            stand = registry.get(name)
            label = _LOG_SOURCE_LABELS[source]
            logs_dir = logs_browser.resolve_logs_dir(stand, source=source)
            if logs_dir is None:
                # Для transport=agent каталог живёт на ЧУЖОЙ файловой системе,
                # и локальная проверка «не найден» технически верна, но
                # бесполезна — logs_unavailable_reason говорит это прямо
                #.
                detail = logs_browser.logs_unavailable_reason(stand, source)
                self._send_json(
                    200,
                    {
                        "available": False,
                        "text": f"лог недоступен (источник «{label}»: {detail})",
                        "file": None,
                        "source": source,
                    },
                )
                return
            # «Отрезаем всё старше сегодня»: логи IIS/.NET по дням бывают очень
            # тяжёлыми — сначала берём самый свежий файл ЗА СЕГОДНЯ. Если сегодня
            # логов нет (стенд не писал сегодня) — фолбэк на самый свежий вообще,
            # чтобы всегда показать последнюю сессию.
            primary = logs_browser.pick_primary_log(
                logs_dir, since_mtime=logs_browser.start_of_today_ts()
            )
            if primary is None:
                primary = logs_browser.pick_primary_log(logs_dir)
            if primary is None:
                self._send_json(
                    200,
                    {
                        "available": False,
                        "text": f"лог недоступен (источник «{label}»: в каталоге {logs_dir} нет файлов)",
                        "file": None,
                        "source": source,
                    },
                )
                return
            # Хвост берём щедрым (4000 строк), чтобы гарантированно захватить
            # ВСЮ последнюю сессию (от "=== START pid="/"Application starting"
            # до конца файла), даже если она сама по себе длинная — затем
            # extract_current_session() отрезает всё, что относится к прошлым
            # запускам, и уже результат капается до разумного размера для UI.
            # Читаем только хвост файла (до 4 МБ) — даже дневной IIS-лог в сотни
            # МБ не грузим целиком в память ради последних строк.
            raw_lines = _logs.tail(primary, 4000, max_bytes=4_000_000)
            raw_text = "\n".join(raw_lines)
            session_text = _logs.extract_current_session(raw_text) if raw_text else ""
            if session_text:
                session_lines = session_text.split("\n")
                if len(session_lines) > 1000:
                    session_lines = session_lines[-1000:]
                session_text = "\n".join(session_lines)
            self._send_json(
                200,
                {
                    "available": True,
                    "text": session_text if session_text else "(лог пуст)",
                    "file": primary.name,
                    "source": source,
                },
            )

        def _api_stand_logs_open_folder(self, name: str, parsed) -> None:
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            source = self._log_source_from_qs(parsed)
            if source is None:
                return
            stand = registry.get(name)
            logs_dir = logs_browser.resolve_logs_dir(stand, source=source)
            if logs_dir is None:
                self._send_json(400, {"error": "источник логов не задан или недоступен"})
                return
            result = logs_browser.open_folder(logs_dir)
            self._send_json(
                200 if result.ok else 400,
                {"ok": result.ok, "message": result.message, "source": source},
            )

        def _force_from_qs(self, parsed) -> bool:
            """
            ``?force=1`` на stop/restart — ЯВНОЕ согласие пользователя взять под
            управление стенд, поднятый вне диспетчера, и остановить его (см.
            ``standkit.lifecycle._kestrel_stop``). Любое другое значение — нет.
            """
            raw = (parse_qs(parsed.query).get("force") or ["0"])[0]
            return raw in ("1", "true", "yes")

        def _api_stand_action(self, name: str, action: str, *, force: bool = False) -> None:
            code, payload = _resolve_stand_action(config_path, name, action, force=force)
            if code == 200:
                # Состояние стенда только что изменилось — просим фоновый
                # поллер не досыпать интервал. Сам опрос идёт в его потоке,
                # ответ на мутацию им НЕ задерживается.
                poller = self._poller()
                if poller is not None:
                    poller.poke()
            self._send_json(code, payload)

        def _api_stand_adopt(self, name: str) -> None:
            """
            ``POST /api/stand/<name>/adopt`` — взять под управление стенд,
            поднятый вне диспетчера: найти владельца порта, проверить, что это
            действительно процесс ЭТОГО стенда, и записать pidfile.

            Процесс НЕ останавливается — это отдельный шаг (кнопки Стоп/Рестарт
            после усыновления работают обычным путём). Ответы:
              - 200 ``{"ok": true, "candidate": {...}}`` — усыновлён;
              - 404 ``{"error"}`` — владельца порта определить не удалось;
              - 400 ``{"error"}`` — владелец найден, но это не процесс стенда
                (порт занят чужим процессом) либо host_kind не kestrel.
            """
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            client = FederatedClient(registry)
            try:
                candidate = client.adopt(name)
            except (RemoteCallError, SecretError) as exc:
                self._send_json(502, {"error": str(exc)})
                return
            except AdoptionUnavailable as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except LifecycleError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except NotImplementedError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "candidate": candidate})

        def _api_iis_detect(self) -> None:
            """
            ``POST /api/iis/detect`` — автоопределение IIS-сайта/пула стенда по
            каталогу (physical path) и порту (биндинг) для кнопки «Определить
            автоматически» формы регистрации.

            Тело: ``{"stand_dir": "...", "stand_port": 5000}``. Ответы:
              - 200 ``{"ok": true, "match": {...}}`` — сайт найден;
              - 404 ``{"error"}`` — сопоставить не удалось;
              - 400 ``{"error", "elevation_required"?}`` — appcmd недоступен /
                нет прав администратора (диагноз, а не общий текст ошибки).
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            stand_dir = body.get("stand_dir")
            if not isinstance(stand_dir, str) or not stand_dir.strip():
                self._send_json(
                    400, {"error": "поле 'stand_dir' обязательно", "fields": ["stand_dir"]}
                )
                return
            try:
                port = int(body.get("stand_port") or 0)
            except (TypeError, ValueError):
                self._send_json(
                    400, {"error": "stand_port должен быть числом", "fields": ["stand_port"]}
                )
                return

            from standkit import hosting as _hosting

            probe = Stand(
                name="__detect__",
                host_kind=HostKind.IIS,
                stand_dir=stand_dir.strip(),
                stand_port=port,
            )
            try:
                match = _hosting.detect_iis_site(probe)
            except _hosting.IisElevationError as exc:
                self._send_json(400, {"error": str(exc), "elevation_required": True})
                return
            except HostingError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if match is None:
                self._send_json(
                    404,
                    {
                        "error": (
                            "не нашли IIS-сайт с таким каталогом или портом — проверьте "
                            "stand_dir/stand_port либо укажите iis_site/iis_app_pool вручную"
                        )
                    },
                )
                return
            self._send_json(200, {"ok": True, "match": match.to_dict()})

        def _api_stand_redis_clear(self, name: str) -> None:
            """
            Очищает БД Redis стенда (``SELECT <db>`` + ``FLUSHDB``, см.
            ``standkit_hub.redis_min``) — кнопка "Очистить Redis" в таблице
            стендов. Требует явно заданный ``redis_db`` в реестре/``extra``
            (см. ``_redis_connect_params``) — номер БД НИКОГДА не угадывается.
            """
            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            stand = registry.get(name)
            if stand.transport == Transport.SERVER:
                # Иначе очистка ушла бы в Redis ЭТОЙ машины (127.0.0.1 по умолчанию).
                self._send_json(400, {"error": f"стенд '{name}': с ним работает BPMkit Server, "
                                               "очистка Redis с этой машины недоступна"})
                return
            host, port, db = _redis_connect_params(stand)
            if db is None:
                self._send_json(400, {"error": _REDIS_MISSING_DB_MESSAGE})
                return
            result = redis_min.flush_db(host, port, db)
            if result.ok:
                self._send_json(200, {"ok": True, "message": result.message})
            else:
                # "error" (не только "message") — чтобы фронт (handleResponse
                # в app.js, которая читает data.error на не-2xx-ответах) показал
                # содержательный текст, а не голое "HTTP 502".
                self._send_json(502, {"ok": False, "error": result.message})

        def _api_stand_register(self, *, update: bool = False) -> None:
            """
            ``POST /api/stand/register`` — кнопка "Зарегистрировать стенд" на
            дашборде. Регистрирует УЖЕ существующий стенд (каталог/БД/дистрибутив
            предполагаются готовыми — это НЕ провижининг, см. docstring
            ``Registry.add_existing``) в том же реестре, который резолвит
            ``_load_registry`` (тот же ``registry_path`` конфига хаба /
            ``default_registry_path()``).

            ``update=True`` — ``POST /api/stand/update`` (форма «Изменить»): то же тело и
            та же валидация, но запись обязана быть в реестре (404 иначе), поля, которых
            форма не знает (администратор, дистрибутив, ``extra``), сохраняются как были, а
            пустое поле формы очищает значение.

            Пароли/секреты в теле запроса не принимаются — только ``secret_ref_*``
            (см. ``_REGISTER_FORBIDDEN_FIELDS``). Единственное исключение по смыслу, но не
            по форме — флаг ``db_password_from_config``: сервер сам читает пароль БД из
            конфигов стенда и кладёт его в хранилище секретов под ``secret_ref_db``;
            значение через страницу не проходит. Ответы:
              - 400 ``{"error", "fields"}`` — невалидное тело/запись;
              - 404 ``{"error"}`` — (только update) стенда нет в реестре;
              - 409 ``{"error"}`` — имя уже занято (не перезаписываем молча);
              - 200 ``{"ok": true, "name"}`` — успех.
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return

            forbidden = sorted(k for k in body if k in _REGISTER_FORBIDDEN_FIELDS)
            if forbidden:
                self._send_json(
                    400,
                    {
                        "error": (
                            f"поля {', '.join(forbidden)} не принимаются — пароли/секреты "
                            "задаются только через secret_ref_* (secretstore), не в теле запроса"
                        ),
                        "fields": forbidden,
                    },
                )
                return

            raw_name = body.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                self._send_json(400, {"error": "поле 'name' обязательно", "fields": ["name"]})
                return
            name = raw_name.strip()
            if not _security.validate_stand_name(name):
                self._send_json(
                    400,
                    {"error": "недопустимое имя стенда (допустимы буквы/цифры/._-)", "fields": ["name"]},
                )
                return

            existing: Optional[Stand] = None
            config = _load_config(config_path)
            if update:
                try:
                    registry = _load_registry(config, fresh=True)
                except RegistryError as exc:
                    self._send_json(500, {"error": str(exc)})
                    return
                if name not in registry:
                    self._send_json(404, {"error": f"стенд '{name}' не найден в реестре"})
                    return
                existing = registry.get(name)

            errors: list[str] = []
            bad_fields: list[str] = []

            data: dict = {}
            for key in _REGISTER_ALLOWED_FIELDS:
                if key not in body:
                    continue
                value = body[key]
                if isinstance(value, str) and not value.strip():
                    if update:
                        # «Изменить»: пустое поле — осознанная очистка, а не «не трогать».
                        if key in ("db_port", "redis_port"):
                            data[key] = 0
                        elif key in _OPTIONAL_STR_FIELDS:
                            data[key] = None
                        elif key != "stand_port":
                            data[key] = ""
                    continue  # пустые строки не пишем поверх дефолтов Stand
                data[key] = value

            if "engine" in data:
                engine = data["engine"]
                if engine is None:
                    pass  # снять движок (только «Изменить»)
                elif not isinstance(engine, dict):
                    errors.append("engine должен быть объектом")
                    bad_fields.append("engine")
                    data.pop("engine", None)
                else:
                    clean = {k: engine[k] for k in _ENGINE_FIELDS if k in engine}
                    if not all(isinstance(v, str) for v in clean.values()) or not str(clean.get("type") or "").strip():
                        errors.append("engine: type обязателен, все значения — строки")
                        bad_fields.append("engine")
                        data.pop("engine", None)
                    else:
                        data["engine"] = clean

            for int_field in ("stand_port", "db_port", "redis_port"):
                if int_field in data:
                    try:
                        data[int_field] = int(data[int_field])
                    except (TypeError, ValueError):
                        errors.append(f"{int_field} должен быть числом")
                        bad_fields.append(int_field)
                        data.pop(int_field, None)

            # Булевы поля формы (обе «галочки проверки сертификата»: verify_tls
            # — проба СТЕНДА, agent_verify_tls — канал до АГЕНТА). Чекбокс
            # присылает настоящий JSON-bool (см. app.js::collectRegisterPayload),
            # но реестр правят и внешние инструменты: принимаем "true"/"false"
            # строкой, а всё остальное — явная ошибка, а не молчаливый дефолт
            # true (иначе оператор решит, что проверку он выключил, а он нет).
            for bool_field in ("verify_tls", "agent_verify_tls"):
                if bool_field not in data:
                    continue
                raw_verify = data[bool_field]
                if isinstance(raw_verify, bool):
                    continue
                if isinstance(raw_verify, str) and raw_verify.strip().lower() in (
                    "true", "false", "1", "0", "yes", "no", "y", "n",
                ):
                    data[bool_field] = raw_verify.strip().lower() in ("true", "1", "yes", "y")
                else:
                    errors.append(f"{bool_field} должен быть true или false")
                    bad_fields.append(bool_field)
                    data.pop(bool_field, None)

            if "stand_scheme" in data and str(data["stand_scheme"]).lower() not in ("http", "https"):
                errors.append(f"недопустимое значение stand_scheme: {data['stand_scheme']!r}")
                bad_fields.append("stand_scheme")
                data.pop("stand_scheme", None)

            valid_transports = {t.value for t in Transport}
            if "transport" in data and data["transport"] not in valid_transports:
                errors.append(f"недопустимое значение transport: {data['transport']!r}")
                bad_fields.append("transport")

            valid_host_kinds = {h.value for h in HostKind}
            if "host_kind" in data and data["host_kind"] not in valid_host_kinds:
                errors.append(f"недопустимое значение host_kind: {data['host_kind']!r}")
                bad_fields.append("host_kind")

            secret_ref = data.get("secret_ref_db")
            if secret_ref and not _security.validate_secret_ref(str(secret_ref)):
                errors.append("secret_ref_db: недопустимая ссылка на секрет (буквы/цифры/._:-)")
                bad_fields.append("secret_ref_db")

            # ссылка на пароль администратора и адрес удалённого стенда.
            admin_ref = data.get("secret_ref_admin")
            if admin_ref and not _security.validate_secret_ref(str(admin_ref)):
                errors.append("secret_ref_admin: недопустимая ссылка на секрет (буквы/цифры/._:-)")
                bad_fields.append("secret_ref_admin")
            if "admin_user" in data and not isinstance(data["admin_user"], str):
                errors.append("admin_user должен быть строкой")
                bad_fields.append("admin_user")
            if data.get("stand_url"):
                _parsed_url, url_error = _parse_stand_url(str(data["stand_url"]))
                if url_error:
                    errors.append(url_error)
                    bad_fields.append("stand_url")
            if data.get("public_url"):
                public_url, public_error = _parse_public_url(str(data["public_url"]))
                if public_error:
                    errors.append(public_error)
                    bad_fields.append("public_url")
                else:
                    data["public_url"] = public_url

            if errors:
                self._send_json(400, {"error": "; ".join(errors), "fields": bad_fields})
                return

            if existing is not None:
                merged = existing.to_dict()
                merged.update(data)
                if merged.get("engine") is None:
                    merged.pop("engine", None)
            else:
                merged = dict(data)
            if not merged.get("public_url"):
                merged.pop("public_url", None)   # пустое поле «Изменить» снимает адрес
            if str(merged.get("transport") or Transport.LOCAL.value) == Transport.HTTP.value:
                _normalize_http_record(merged, body, creating=existing is None)
            if str(merged.get("transport") or "") == Transport.SERVER.value:
                _normalize_server_record(name, merged)
            else:
                for key in _SERVER_FIELDS:
                    merged.pop(key, None)
            stand = Stand.from_dict(name, merged)
            validation_errors = stand.validate()
            if validation_errors:
                self._send_json(400, {"error": "; ".join(validation_errors), "fields": []})
                return

            from_config = body.get("db_password_from_config") is True

            if not update:
                try:
                    # fresh=True — реестр сейчас будут МЕНЯТЬ, кэшированный
                    # экземпляр отдавать на мутацию нельзя (см. _load_registry).
                    registry = _load_registry(config, fresh=True)
                except RegistryError as exc:
                    self._send_json(500, {"error": str(exc)})
                    return

                if name in registry:
                    self._send_json(409, {"error": f"стенд '{name}' уже есть в реестре"})
                    return

            bridge = self._secret_bridge(config)
            if bridge is not None and not update and stand.transport != Transport.SERVER:
                # Ссылку, под которой пароль будет искать агент, форма знать не обязана.
                if stand.db_user and not stand.secret_ref_db:
                    stand.secret_ref_db = _bpmkit_secrets.stand_ref("", name, "db")
                if (stand.transport == Transport.HTTP and stand.admin_user
                        and not stand.secret_ref_admin):
                    stand.secret_ref_admin = _bpmkit_secrets.stand_ref("", name, "admin")

            secret_saved = False
            if from_config:
                # Пароль БД идёт из конфига стенда прямо в хранилище секретов: через страницу и
                # через ответ он не проходит. Ссылка по умолчанию — как в примерах реестра.
                if bridge is not None:
                    ref = _bpmkit_secrets.stand_ref(stand.secret_ref_db, name, "db")
                else:
                    ref = stand.secret_ref_db or f"standkit:{name}:db"
                if not _security.validate_secret_ref(ref):
                    self._send_json(400, {"error": "secret_ref_db: недопустимая ссылка на секрет",
                                          "fields": ["secret_ref_db"]})
                    return
                password = stand_probe.read_config_passwords(stand.stand_dir)["db"]
                if not password:
                    self._send_json(400, {"error": "в конфигах стенда пароль БД не найден — "
                                                   "задайте секрет вручную", "fields": []})
                    return
                try:
                    (bridge.set if bridge is not None else set_secret)(ref, password)
                except SecretError as exc:
                    self._send_json(400, {"error": f"пароль не сохранён в хранилище секретов: {exc}",
                                          "fields": []})
                    return
                stand.secret_ref_db = ref
                secret_saved = True

            try:
                if update:
                    registry.update(stand)
                else:
                    registry.add_existing(stand)
                registry.save()
            except RegistryError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            invalidate_caches()
            poller = self._poller()
            if poller is not None:
                poller.poke()
            result: dict = {"ok": True, "name": name}
            if stand.transport == Transport.SERVER:
                result["server_secret_ref"] = stand.extra.get("server_secret_ref")
            if update:
                result["updated"] = True
            if secret_saved:
                result["secret_saved"] = True
            public_url = str(stand.extra.get("public_url") or "")
            if public_url:
                # проба после записи: недоступный адрес -- предупреждение, не отказ
                reachable, detail = _probe_public_url(public_url)
                result["public_url_check"] = {
                    "ok": reachable, "url": public_url + "/healthz", "detail": detail,
                }
                if not reachable:
                    result["warnings"] = [
                        f"Публичный адрес {public_url} сейчас недоступен ({detail}): запись "
                        "сохранена; проверьте адрес и публикацию маршрута этажа пользователя."
                    ]
            self._send_json(200, result)

        def _api_stand_update(self) -> None:
            """``POST /api/stand/update`` — форма «Изменить» (см. ``_api_stand_register``)."""
            self._api_stand_register(update=True)

        def _api_stand_config(self, name: str) -> None:
            """
            ``GET /api/stand/<name>/config`` — текущая запись стенда для предзаполнения формы
            «Изменить»: поля формы + ``engine`` + отметка ``has_db_secret`` (задан ли секрет
            пароля БД). Сами секреты не отдаются.
            """
            config = _load_config(config_path)
            try:
                registry = _load_registry(config)
            except RegistryError as exc:
                self._send_json(500, {"error": str(exc)})
                return
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден в реестре"})
                return
            stand = registry.get(name)
            record = stand.to_dict()
            payload = {k: record[k] for k in _REGISTER_ALLOWED_FIELDS if k in record}
            engine = stand.extra.get("engine")
            if isinstance(engine, dict):
                payload["engine"] = {k: engine[k] for k in _ENGINE_FIELDS if k in engine}
            ref = stand.secret_ref_db or ""
            bridge = self._secret_bridge(config)
            result = {"name": name, "config": payload}
            if bridge is None:
                result["has_db_secret"] = bool(ref) and has_secret(ref)
            else:
                state = bridge.state(ref) if ref else TOKEN_ABSENT
                result["has_db_secret"] = state == TOKEN_PRESENT
                result["db_secret_state"] = state
                result["legacy_secrets"] = any(
                    _bpmkit_secrets.is_legacy(r) for r in (ref, stand.secret_ref_admin))
            self._send_json(200, result)

        def _api_stand_migrate_secrets(self, name: str) -> None:
            """``POST /api/stand/<name>/migrate-secrets`` — «Перенести в BPMkit»: секреты прежних
            ссылок ``standkit:*`` копирует CLI BPMkit, в реестре меняются ссылки. Старая копия
            остаётся. Ответ — новые ссылки, значений нет."""
            config = _load_config(config_path)
            bridge = self._secret_bridge(config)
            if bridge is None:
                self._send_json(400, {"error": "BPMkit.exe на этой машине не найден — переносить некуда"})
                return
            try:
                registry = _load_registry(config, fresh=True)
                if name not in registry:
                    self._send_json(404, {"error": f"стенд '{name}' не найден в реестре"})
                    return
                stand = registry.get(name)
                refs, kept = {}, []
                for field in ("secret_ref_db", "secret_ref_admin"):
                    old = getattr(stand, field) or ""
                    if _bpmkit_secrets.is_legacy(old):
                        refs[field], moved = bridge.migrate(old)
                        if not moved:
                            kept.append(refs[field])
                # CLI мог идти минуту: реестр перечитываем перед записью
                registry = _load_registry(config, fresh=True)
                stand = registry.get(name)
                for field, ref in refs.items():
                    setattr(stand, field, ref)
                registry.update(stand)
                registry.save()
            except (SecretError, RegistryError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            invalidate_caches()
            self._send_json(200, {"ok": True, "name": name, "refs": refs, "already_set": kept})

        def _api_probe_folder(self) -> None:
            """``POST /api/stands/probe-folder {path}`` — «Заполнить из конфигов» (без паролей)."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            result = stand_probe.probe_folder(body.get("path"))
            self._send_json(200 if result.get("ok") else 400, result)

        def _api_test_connection(self) -> None:
            """``POST /api/stands/test-connection`` — кнопка «Тест» (резолв, порты, вход в БД, PING Redis)."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            # Токен из защищённого поля нужен только проверке BPMkit Server: из тела он вынут
            # сразу, дальше идёт стандартным вводом CLI, в ответ и журнал не попадает.
            to_server = str(body.get("transport") or "").strip().lower() == "server"
            server_token = str(body.pop("server_token", None) or "") if to_server else ""
            forbidden = sorted(k for k in body if k in _REGISTER_FORBIDDEN_FIELDS)
            if forbidden:
                self._send_json(400, {"error": f"поля {', '.join(forbidden)} не принимаются", "fields": forbidden})
                return
            config = _load_config(config_path)
            bridge = self._secret_bridge(config)
            stored = None if bridge is None else (lambda ref: bridge.state(ref) == TOKEN_PRESENT)
            probe = None
            if to_server:
                name = str(body.get("name") or "").strip()
                ref = str(body.get("server_secret_ref") or "").strip() or (
                    _SERVER_SECRET_REF.format(name=name) if name else "")
                cli = (bridge.cli if bridge else None) or license_api.find_cli(config.companion)
                if bridge is None and not server_token and ref and has_secret(ref):
                    # pip-версия без BPMkit.exe хранит токен у себя: CLI его там не найдёт
                    server_token = get_secret(ref)

                def probe(url, stand):
                    return server_probe.checks(cli, url, stand, token=server_token, ref=ref)
            self._send_json(200, stand_probe.test_connection(
                body, secret_stored=stored, server_probe=probe))

        def _api_fs_browse(self) -> None:
            """``POST /api/fs/browse {path}`` — подкаталоги для встроенного выбора папки (только с локальной машины)."""
            peer = str(self.client_address[0]) if getattr(self, "client_address", None) else ""
            if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                self._send_json(403, {"error": "обзор каталогов доступен только с локальной машины"})
                return
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            try:
                self._send_json(200, stand_probe.browse_dir(body.get("path")))
            except stand_probe.BrowseError as exc:
                self._send_json(400, {"error": str(exc)})

        # --- API: версия ---

        def _api_version(self) -> None:
            """
            Версия ядра ``standkit`` (для модалки «О программе» на фронте) —
            read-only, тот же ``_authorize_read``, что у прочих ``GET /api/*``.

            Плюс ``edition`` — единственное место, где фронт узнаёт редакцию.
            Ключи ``version``/``name`` не трогаем: их уже читает модалка «О
            программе», и переименование сломало бы её молча.
            """
            payload = {"version": _standkit_version, "name": "BPMkitStand",
                       "edition": companion_edition()}
            described = companion_describe()
            if described.get("companion_version"):
                payload["companion_version"] = described["companion_version"]
            # пространство имён ссылок на секреты стендов: форма подставляет их сама
            payload["secret_ref_prefix"] = (
                _bpmkit_secrets.LEGACY_PREFIX if self._secret_bridge(_load_config(config_path)) is None
                else _bpmkit_secrets.REF_PREFIX)
            self._send_json(200, payload)

        def _api_self_version(self, *, force: bool) -> None:
            """``GET /api/hub/self-version`` / ``POST.../self-version/check``.

            Версия ДИСПЕТЧЕРА (не MCP, не канала обновлений издателя) — единственная
            карточка обновлений, которую свободная редакция способна показать: без
            лицензии окно «Обновления» умеет предложить только сам диспетчер.
            Read-only по духу (ничего не меняет на диске и в реестре), но POST для
            принудительной проверки всё равно идёт через ``_authorize_mutation`` —
            он ходит в сеть, а не просто читает, тот же принцип, что у
            ``/api/companion/check-*``.

            ``force=False`` (GET) — кэш процесса (TTL 6 часов, см.
            ``standkit_hub.self_version``) и ленивая проверка при его отсутствии;
            ``force=True`` (POST) — обходит кэш. В FROZEN-сборке (PyInstaller) PyPI
            не спрашивается вовсе: у самообновляемого exe своя пара
            ``check-hub``/``stage-hub``/``apply-hub`` в канале издателя (см.
            ``standkit_companion.hub_channel``), а pip там неприменим по определению.
            Любая сетевая беда — не исключение, а поле ``error`` в ответе: карточка
            «О диспетчере» обязана отрисоваться и без сети.
            """
            on_disk = on_disk_standkit_version(_standkit_version)
            if _self_version.is_frozen():
                payload = {
                    "current": _standkit_version,
                    "on_disk": on_disk,
                    "latest": None,
                    "update_available": False,
                    "mode": "frozen",
                    "source": None,
                    "checked_at": None,
                    "error": None,
                    # exe из установщика pip-командой НЕ обновляется —
                    # не отдаём её вовсе, чтобы ни одна версия страницы не могла
                    # её показать или скопировать.
                    "pip_command": None,
                    "companion": companion_available(),
                }
                self._send_json(200, payload)
                return
            entry = _self_version.cached_pypi_latest(force=force)
            latest = entry.get("latest")
            update_available = bool(latest) and _self_version.compare_versions(
                latest, _standkit_version) > 0
            payload = {
                "current": _standkit_version,
                "on_disk": on_disk,
                "latest": latest,
                "update_available": update_available,
                "mode": "pip",
                "source": "pypi",
                "checked_at": entry.get("checked_at"),
                "error": entry.get("error"),
                "pip_command": _self_version.PIP_INSTALL_COMMAND,
                "companion": companion_available(),
            }
            self._send_json(200, payload)

        # --- API: настройки ---

        def _api_settings_get(self) -> None:
            config = _load_config(config_path)
            payload = config.to_dict()
            # Скрытые от UI поля канала не уезжают на фронт вовсе — ни в текущих
            # значениях, ни в дефолтах (см. _UI_HIDDEN_COMPANION_FIELDS): форма не
            # показывает того, чем не управляет, а «поле есть, а элемента нет»
            # читается как потерянная настройка.
            payload["companion"] = strip_ui_hidden_companion(payload.get("companion"))
            # Отдельным ключом — фактические значения по умолчанию (HubConfig без
            # аргументов). Форма показывает их в placeholder'ах: пустое поле
            # само по себе не говорит пользователю, что подставится, если он
            # так его и оставит.
            payload["defaults"] = HubConfig().to_dict()
            payload["defaults"]["companion"] = strip_ui_hidden_companion(
                payload["defaults"].get("companion"))
            self._send_json(200, payload)

        def _api_settings_post(self) -> None:
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            current = _load_config(config_path)
            data = current.to_dict()
            data.update(body)
            # ``defaults`` — справочное поле ответа GET (см. _api_settings_get),
            # не часть конфига. Если форма вернула его назад — молча выбрасываем.
            data.pop("defaults", None)
            mode_error = companion_update_mode_error(body.get("companion"))
            if mode_error:
                self._send_json(400, {"error": mode_error})
                return
            if "companion" in body:
                # Вложенная секция канала: плоский update выше заменил бы её
                # целиком, потеряв всё, чего форма не прислала (см.
                # merge_companion_section). Валидация и кламп интервалов — на
                # CompanionSettings.from_dict внутри HubConfig.from_dict.
                # Скрытые поля из тела ВЫБРАСЫВАЮТСЯ до мержа: их значение в файле —
                # решение издателя/администратора, и форма (или чужой запрос) не имеет
                # права его переписать, даже прислав ключ случайно.
                data["companion"] = merge_companion_section(
                    current.companion.to_dict(),
                    strip_ui_readonly_companion(
                        strip_ui_hidden_companion(body.get("companion"))))
            new_config = HubConfig.from_dict(data)
            new_config.save(config_path)
            # Сброс кэша сразу после собственной записи — не полагаемся на
            # разрешение mtime файловой системы (см. invalidate_caches).
            invalidate_caches()
            # Мог измениться refresh_interval_sec — пусть поллер перечитает
            # его немедленно, а не после текущего (возможно, длинного) сна.
            poller = self._poller()
            if poller is not None:
                poller.poke()
            # Путь к CLI BPMkit мог измениться — сводка лицензии, снятая по старому
            # пути, стала неверной ровно в этот момент.
            license_api.invalidate_cache()
            # Тот же смысл для лицензионного контекста канала обновлений
            # (standkit_companion.context) — второй кэш поверх ТОГО ЖЕ CLI, отдельный
            # от license_api по историческим причинам (разные потребители, разные TTL).
            # Без сброса версия MCP/лицензия в UI обновились бы только когда протухнет
            # его собственный TTL (до 5 минут) — «путь поправил, а не помогло».
            if _companion_context is not None:
                try:
                    _companion_context.invalidate_cache()
                except Exception:  # noqa: BLE001 - канал не роняет сохранение настроек
                    pass
            # Тот же смысл для канала: человек только что включил цикл и ждёт
            # первого прогона сейчас, а не через сутки (интервал релизов).
            # poke() заодно снимает блокировку не-retriable отказа — правка
            # настроек и есть сообщение «я починил то, на что вы жаловались».
            companion = self._companion_scheduler()
            if companion is not None:
                try:
                    companion.poke()
                except Exception:  # noqa: BLE001 - канал не роняет сохранение настроек
                    pass
            payload = new_config.to_dict()
            payload["companion"] = strip_ui_hidden_companion(payload.get("companion"))
            self._send_json(200, payload)

        # --- API: секреты ---

        def _api_secret_get(self, ref: str) -> None:
            if not _security.validate_secret_ref(ref):
                self._send_json(400, {"error": "invalid secret ref"})
                return
            remote = self._remote_token_controller(ref)
            if remote is not None:
                # токен удалённого режима читает serve-http из хранилища BPMkit --
                # статус спрашиваем у него (через CLI), а не у хранилища standkit.
                state = remote.token_state()
                self._send_json(200, {"ref": ref, "has_secret": state == TOKEN_PRESENT, "state": state})
                return
            bridge = self._secret_bridge(_load_config(config_path), ref)
            if bridge is not None:
                state = bridge.state(ref)
                self._send_json(200, {"ref": ref, "has_secret": state == TOKEN_PRESENT, "state": state})
                return
            self._send_json(200, {"ref": ref, "has_secret": has_secret(ref)})

        def _secret_bridge(self, config: HubConfig, ref: str = "") -> "Optional[_bpmkit_secrets.SecretBridge]":
            """Хранилище BPMkit, если секреты стендов держит оно, иначе ``None`` (свой keyring).
            Токены агента standkit читает не BPMkit -- для их ссылок всегда ``None``."""
            bridge = _bpmkit_secrets.SecretBridge(config)
            if not bridge.active:
                return None
            if ref:
                agent_refs = {config.token_ref, config.readonly_token_ref}
                agent_refs.update(a.token_ref for a in config.agents)
                try:
                    agent_refs.update(s.agent_secret_ref for s in _load_registry(config).list())
                except RegistryError:
                    pass
                if ref in agent_refs:
                    return None
            return bridge

        def _remote_token_controller(self, ref: str) -> "Optional[RemoteModeController]":
            """Контроллер удалённого режима, если ``ref`` -- ссылка на его токен (иначе ``None``)."""
            try:
                config = _load_config(config_path)
            except Exception:  # noqa: BLE001 - секреты не зависят от читаемости конфига
                return None
            configured = str(getattr(config, "remote_token_ref", "") or "").strip()
            if configured and configured == ref:
                return RemoteModeController(config)
            # Токен стенда BPMkit Server читает тоже BPMkit -- в то же хранилище, тем же путём.
            try:
                stands = _load_registry(config).list()
            except RegistryError:
                return None
            for stand in stands:
                if stand.transport == Transport.SERVER and stand.extra.get("server_secret_ref") == ref:
                    return RemoteModeController(replace(config, remote_token_ref=ref))
            return None

        def _api_secret_post(self, ref: str) -> None:
            if not _security.validate_secret_ref(ref):
                self._send_json(400, {"error": "invalid secret ref"})
                return
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            value = body.get("value")
            if not isinstance(value, str) or not value:
                self._send_json(400, {"error": "поле 'value' обязательно и должно быть непустой строкой"})
                return
            remote = self._remote_token_controller(ref)
            if remote is not None:
                # «Задать…» у токена удалённого режима пишет в хранилище BPMkit
                # (его читает serve-http) через CLI; значение уходит переменной окружения.
                ok, message = remote.set_token(value)
                if not ok:
                    self._send_json(400, {"error": message})
                    return
                self._send_json(200, {"ok": True, "ref": ref})
                return
            bridge = self._secret_bridge(_load_config(config_path), ref)
            try:
                (bridge.set if bridge is not None else set_secret)(ref, value)
            except SecretError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "ref": ref})

        def _api_secret_delete(self, ref: str) -> None:
            if not _security.validate_secret_ref(ref):
                self._send_json(400, {"error": "invalid secret ref"})
                return
            if self._remote_token_controller(ref) is not None:
                # токен удалённого режима хранит BPMkit (его читает serve-http), а не standkit:
                # delete_secret(ref) убрал бы не тот токен и вернул бы ложное ok:true.
                self._send_json(400, {"error": REMOTE_TOKEN_DELETE_REFUSAL})
                return
            bridge = self._secret_bridge(_load_config(config_path), ref)
            try:
                (bridge.delete if bridge is not None else delete_secret)(ref)
            except SecretError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "ref": ref})

        # --- API: локальный агент ---

        def _api_agent_status(self) -> None:
            config = _load_config(config_path)
            controller = AgentController(config)
            self._send_json(200, {"running": controller.is_running()})

        def _api_agent_start(self) -> None:
            config = _load_config(config_path)
            controller = AgentController(config)
            try:
                result = controller.start()
            except AgentControlError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "pid": result.pid, "log_path": result.log_path})

        def _api_agent_stop(self) -> None:
            config = _load_config(config_path)
            controller = AgentController(config)
            try:
                stopped = controller.stop()
            except AgentControlError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": stopped})

        # --- API: раздел настроек «MCP-сервер» ---

        def _api_mcp_overview(self, parsed) -> None:
            """``GET /api/mcp/overview`` -- живые процессы MCP, хосты и их конфиги (CLI
            BPMkit ``setup detect-clients``), подключение по сети. ``?force=1`` -- мимо кэша."""
            qs = parse_qs(parsed.query)
            force = (qs.get("force") or ["0"])[0] == "1"
            config = _load_config(config_path)
            try:
                remote = RemoteModeController(config).status()
            except Exception:  # noqa: BLE001 - раздел не падает из-за удалённого режима
                remote = {}
            self._send_json(200, _mcp_overview.overview(config, force=force,
                                                        remote_status=remote))

        def _api_mcp_restart(self) -> None:
            """``POST /api/mcp/restart`` -- завершить процессы MCP по живым маркерам."""
            result = _mcp_overview.restart()
            self._send_json(200 if result.get("ok") else 409, result)

        def _api_remote_token_reveal(self) -> None:
            """``POST /api/remote/token/reveal`` -- значение токена подключения по сети для
            кнопки «Скопировать токен». Только мутационная авторизация (CSRF + локальный
            Origin); значение не логируется."""
            ok, value = _mcp_overview.reveal_token(_load_config(config_path))
            if not ok:
                self._send_json(400, {"error": value})
                return
            self._send_json(200, {"ok": True, "token": value})

        def _api_stand_probe(self, name: str) -> None:
            """``POST /api/stand/<имя>/probe`` -- свежая проба одного стенда мимо редкого
            опроса удалённых (кнопка «Обновить» в строке)."""
            config = _load_config(config_path)
            try:
                registry = _load_registry(config)
                stand = registry.get(name)
            except (RegistryError, KeyError) as exc:
                self._send_json(404, {"error": str(exc)})
                return
            status = FederatedClient(registry).probe_now(name)
            poller = self._poller()
            if poller is not None:
                poller.poke()
            self._send_json(200, _stand_entry(name, stand, status))

        # --- API: удалённый режим BPMkit (serve-http) ---

        def _remote_controller(self) -> RemoteModeController:
            return RemoteModeController(_load_config(config_path))

        def _api_remote_status(self) -> None:
            self._send_json(200, self._remote_controller().status())

        def _api_remote_start(self) -> None:
            controller = self._remote_controller()
            try:
                result = controller.start()
            except RemoteModeError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            payload = controller.status()
            payload.update({"ok": True, "log_path": result.log_path})
            self._send_json(200, payload)

        def _api_remote_token_generate(self) -> None:
            """``POST /api/remote/token/generate`` -- создать токен (``setup remote-token --generate``).

            Значение не возвращается: ни в ответе, ни в журнале. ``force`` в теле -- осознанная
            ротация существующего токена."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            controller = self._remote_controller()
            ok, message = controller.generate_token(force=bool(body.get("force")))
            if not ok:
                self._send_json(400, {"error": message})
                return
            payload = controller.status()
            payload.update({"ok": True, "message": message})
            self._send_json(200, payload)

        def _api_remote_logon_task_status(self) -> None:
            """``GET /api/remote/logon-task`` -- есть ли задача планировщика «при входе»."""
            self._send_json(200, LogonTaskController(_load_config(config_path)).status())

        def _api_remote_logon_task_set(self) -> None:
            """``POST /api/remote/logon-task`` ``{"enabled": bool}`` -- создать или удалить задачу
            планировщика «при входе пользователя» (без прав администратора)."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            controller = LogonTaskController(_load_config(config_path))
            try:
                if body.get("enabled"):
                    payload = controller.enable()
                else:
                    payload = controller.disable()
            except LogonTaskError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            payload["ok"] = True
            self._send_json(200, payload)

        def _api_remote_stop(self) -> None:
            controller = self._remote_controller()
            try:
                stopped = controller.stop()
            except RemoteModeError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            payload = controller.status()
            payload["ok"] = stopped
            self._send_json(200, payload)

        # --- API: права администратора ---

        def _api_hub_elevation(self) -> None:
            """
            Работает ли диспетчер с правами администратора и можно ли
            предложить перезапуск. Read-only, тот же ``_authorize_read``.

            Дашборд рисует по этому ответу индикатор в шапке: без elevation
            любая IIS-операция обречена (``appcmd.exe`` не читает даже свою
            конфигурацию), и узнавать об этом из ошибки после клика «Старт» —
            плохой сценарий.

            ``user`` — имя текущей учётной записи (для текста «работает под
            ...» в шапке); ``restart`` — состояние ПОСЛЕДНЕГО запрошенного
            перезапуска (``{"status": "pending"|"refused"|"failed", ...}``)
            либо ``null``, если перезапуск не запрашивался или уже завершился
            успехом (в этом случае хаб и так скоро остановится, спрашивать не
            у кого — см. ``_watch_restart_result``).
            """
            can_restart, reason = _elevation.can_restart_elevated()
            elevated = _platform.is_elevated()
            with self.server.restart_lock:
                restart_state = dict(self.server.restart_state) if self.server.restart_state else None
            self._send_json(
                200,
                {
                    "supported": _elevation.elevation_supported(),
                    "elevated": elevated,
                    "can_restart": can_restart,
                    "reason": reason,
                    # Пробу записи делаем только без прав: с ними вопроса нет.
                    "install_needs_admin": elevated is False and _install_needs_admin(),
                    "user": _platform.current_user_name(),
                    "restart": restart_state,
                },
            )

        def _api_hub_restart_elevated(self) -> None:
            """
            Перезапускает диспетчер «от имени администратора» (запрос UAC).

            Порядок В4/В5: подтверждённый UAC ещё не значит «новый
            процесс подхватит работу» — он может отказаться сам (другая
            учётная запись п.4) либо не смочь выполнить перехват/bind.
            Поэтому здесь только ЗАПРОС и фоновый наблюдатель
            (``_watch_restart_result``), который лишь ОТРАЖАЕТ статус для UI;
            собственное завершение старый процесс планирует НЕ отсюда, а по
            файлу-запросу остановки (``standkit_hub.instance`` Б1),
            присылаемому НОВЫМ процессом на шаге перехвата порта.

            Ответ 202, а не 200: работа не завершена, а начата. 409 — либо
            пользователь уже отклонил запрос UAC (``cancelled``), либо
            предыдущий запрос ещё выполняется (``requesting``/``pending``).

            ``requesting`` выставляется АТОМАРНО, под ОДНИМ удержанием
            ``restart_lock`` вместе с проверкой «не идёт ли уже запрос»
 — иначе два параллельных ``POST`` оба проходят
            проверку до того, как первый успеет её поменять, и оба показывают
            пользователю по окну UAC. Откатывается в ``None`` при отмене/сбое
            запроса — тогда повторный ``POST`` снова возможен немедленно.
            """
            server = self.server
            with server.restart_lock:
                current = server.restart_state
                if current is not None and current.get("status") in ("requesting", "pending"):
                    self._send_json(
                        409, {"error": "Перезапуск уже запрошен — дождитесь окна Windows."}
                    )
                    return
                server.restart_state = {"status": "requesting", "at": time.time()}

            # M3: ``committed`` — единственный флаг, решающий, нужно ли
            # откатывать ``requesting`` обратно в ``None`` в ``finally``. Без
            # него ЛЮБОЕ непредвиденное исключение между установкой
            # ``requesting`` и явным успехом/явной обработанной ошибкой (напр.
            # ``_load_config`` бросает что-то, кроме уже учтённых веток, —
            # битый JSON конфига, ``OSError`` при чтении) навсегда застревало
            # бы в ``requesting`` — ВСЕ дальнейшие ``POST`` получали бы 409
            # «дождитесь окна Windows», которого уже никогда не будет.
            committed = False
            handoff: Optional[Path] = None
            try:
                can_restart, reason = _elevation.can_restart_elevated()
                if not can_restart:
                    self._send_json(400, {"error": reason})
                    return

                config = _load_config(config_path)
                run_dir = config.resolve_run_dir()
                handoff = _elevation.handoff_path(run_dir)
                try:
                    _elevation.write_handoff(handoff, session_token)
                except OSError as exc:
                    self._send_json(500, {"error": f"Не удалось подготовить передачу сессии: {exc}"})
                    return

                result_file = run_dir / _RESTART_RESULT_FILE_NAME
                # Остаток от прошлой (отменённой/протухшей) попытки не должен
                # быть прочитан наблюдателем как исход ЭТОЙ попытки.
                try:
                    result_file.unlink()
                except OSError:
                    pass

                params = _elevation.build_relaunch_params(
                    port=self._hub_port(),
                    host=self._hub_host(),
                    handoff=handoff,
                    config_path=config_path,
                    desktop=desktop_mode,
                    initiator_sid=_platform.current_user_sid(),
                    result_file=result_file,
                    insecure=insecure_mode,
                )
                try:
                    _elevation.relaunch_elevated(params)
                except _elevation.ElevationCancelled as exc:
                    # Отдельно от прочих ElevationError: пользователь осознанно
                    # нажал «Нет» в окне UAC — фронт должен показать это иначе,
                    # чем сбой запроса (``cancelled``, не просто текст ошибки).
                    _elevation.discard_handoff(handoff)
                    self._send_json(409, {"error": str(exc), "cancelled": True})
                    return
                except _elevation.ElevationError as exc:
                    _elevation.discard_handoff(handoff)
                    self._send_json(400, {"error": str(exc)})
                    return

                with server.restart_lock:
                    server.restart_state = {"status": "pending", "at": time.time()}
                committed = True
                self._send_json(202, {"ok": True, "restarting": True})
                threading.Thread(
                    target=_watch_restart_result,
                    args=(server, result_file, handoff),
                    name="standkit-hub-restart-watch",
                    daemon=True,
                ).start()
            finally:
                if not committed:
                    with server.restart_lock:
                        server.restart_state = None

        def _send_unknown_api_route(self) -> None:
            """
            404 на неизвестный ``/api/*`` маршрут — человеческим текстом, а не сырым ``{"error": "not found"}``.

            ЗАЧЕМ. Самый частый источник такого 404 — не опечатка в URL, а
            рассинхрон версий: ``pip install`` положил новую статику поверх
            РАБОТАЮЩЕГО процесса со старым кодом, новая страница зовёт маршрут,
            которого у старого сервера ещё нет. Живой случай владельца
            11.09.2026: раздел «Лицензия» показал пользователю ровно строку
            ``not found`` как «лицензия не найдена» — сообщение, уводящее в
            прямо противоположную сторону от причины.

            ``hub_version``/``stale`` в теле — чтобы фронт мог не гадать: при
            ``stale: true`` он показывает ту же плашку «перезапустить», что и
            при явном расхождении версии сборки (см. ``checkVersionSkew``).
            Признак «устарел» вычисляется не гаданием, а фактом: страница сама
            прислала версию своей сборки заголовком ``X-Standkit-Build``, и она
            не совпала с версией этого процесса.
            """
            build = (self.headers.get(_BUILD_VERSION_HEADER) or "").strip()
            stale = bool(build) and build != _standkit_version
            if stale:
                message = (
                    f"Диспетчер обновлён до {build}, а работающий сервер — {_standkit_version}. "
                    "Перезапустите диспетчер, чтобы страница и сервер снова совпали."
                )
            else:
                message = (
                    "Сервер диспетчера не поддерживает эту функцию — возможно, он устарел. "
                    "Перезапустите диспетчер и повторите."
                )
            self._send_json(404, {"error": message, "hub_version": _standkit_version,
                                  "stale": stale, "unknown_route": True})

        # --- API: штатный выход и перезапуск диспетчера ---

        def _api_hub_open_folder(self) -> None:
            """``POST /api/hub/open-folder`` — открыть каталог поставки на
            хосте в файловом менеджере (кнопка «Открыть папку» у
            карточки «Скиллы и плагин»).

            Единственная сегодня допустимая цель — ``{"target": "plugin"}``
            (папка `.plugin`-файлов для ручной загрузки в Claude Desktop/
            Cowork, `skills_channel.PLUGIN_DIRNAME`). Список целей ФИКСИРОВАН
            намеренно — открытие произвольного пути, присланного клиентом,
            было бы способом заставить диспетчер открыть Проводником что
            угодно на диске пользователя. Расширять список — только новой
            строкой соответствия, никогда не принимать путь из тела запроса.
            """
            if not companion_available():
                self._send_json(503, {"error": COMPANION_UNAVAILABLE_MESSAGE})
                return
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            target = str(body.get("target") or "").strip()
            if target != "plugin":
                self._send_json(400, {"error": "неизвестная цель open-folder: "
                                                f"{target!r} (допустимо: 'plugin')"})
                return
            try:
                from standkit_companion import skills_channel as _skills_channel
                plugin_dir = _skills_channel.bpmkit_config_dir() / _skills_channel.PLUGIN_DIRNAME
            except Exception as exc:  # noqa: BLE001 - канал не имеет права уронить хаб
                self._send_json(500, {"error": f"Не удалось определить папку плагина: "
                                                f"{type(exc).__name__}: {exc}"})
                return
            # Кандидаты на открытие: папка канала (создаётся при первом скачивании
            # плагина), затем папка plugin в каталогах установки (её кладёт
            # установщик). Открываем первый СУЩЕСТВУЮЩИЙ -- иначе кнопка «папка»
            # у карточки даёт HTTP 400 до первого скачивания плагина.
            candidates = [plugin_dir]
            try:
                for base in _installed_exe.install_dirs():
                    cand = Path(base) / _skills_channel.PLUGIN_DIRNAME
                    if cand not in candidates:
                        candidates.append(cand)
            except Exception:  # noqa: BLE001 - список установки best-effort
                pass
            for cand in candidates:
                if cand.exists():
                    result = logs_browser.open_folder(cand)
                    self._send_json(200 if result.ok else 400,
                                    {"ok": result.ok, "message": result.message,
                                     "target": target})
                    return
            # Ни одной папки нет -- понятный текст вместо HTTP 400.
            shown = "\n".join(f"- {c}" for c in candidates)
            self._send_json(200, {"ok": False, "target": target,
                                  "message": ("Папка плагина ещё не создана. Скачайте "
                                              "плагин через «Проверить скиллы» или "
                                              "положите .plugin-файл в одну из папок:\n"
                                              + shown)})

        def _api_hub_shutdown(self) -> None:
            """
            ``POST /api/hub/shutdown`` — кнопка «Выход» в шапке и в
            «Настройки → О программе» (Д-3).

            Отвечаем 202 и ТОЛЬКО ПОТОМ гасим сервер: ответ обязан успеть
            уйти по сокету до того, как ``shutdown()`` закроет слушатель —
            иначе вкладка увидит обрыв связи вместо подтверждения и не сможет
            отличить «вышли, как просили» от «диспетчер упал».

            Всю работу (мьютекс, файл состояния, сам ``shutdown``) делает
            ``HubHTTPServer.request_self_shutdown`` — общая с автовыходом по
            простою точка, см. её docstring. Дети (запущенные стенды, локальный
            агент) НЕ трогаются.

            409 на повторный запрос: выход уже идёт, второй ``shutdown()`` по
            закрывающемуся серверу ничего не улучшит, а пользователю честнее
            увидеть «уже завершается», чем второе «готово».
            """
            server = self.server
            if getattr(server, "self_shutdown_requested", False):
                self._send_json(409, {"error": "Диспетчер уже завершается."})
                return
            self._send_json(202, {"ok": True, "stopping": True})
            try:
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                # Клиент уже отвалился — выходим всё равно, его об этом просили.
                pass
            server.request_self_shutdown()

        def _api_hub_restart(self) -> None:
            """
            ``POST /api/hub/restart`` — перезапуск диспетчера БЕЗ повышения
            прав: та же машинерия, что у
            ``/api/hub/restart-elevated``, но новый процесс запускается
            обычным ``spawn``, а не ``ShellExecuteW(runas)`` — окна UAC нет.

            ЗАЧЕМ ОТДЕЛЬНЫЙ ЭНДПОИНТ, а не «restart-elevated без runas». Их
            смысл разный: elevated-перезапуск МЕНЯЕТ права процесса и потому
            обязан спросить Windows и сверить учётную запись; этот — чинит
            рассинхрон «код старый, статика новая» после ``pip install``
            поверх работающего хаба, и права оставляет ровно те, что были.
            Спрашивать за это UAC было бы вымогательством прав на пустом месте.

            Переиспользуется ВСЁ, что уже построено для elevated-пути:
            ``build_relaunch_params`` (те же ``--takeover``/``--no-browser``/
            ``--desktop``/``--config``/``--session-token-file``), файл передачи
            сессии (вкладка переживает перезапуск без повторного входа),
            ``result_file`` и ``restart_state`` для отражения исхода в UI,
            ``_watch_restart_result``. Отличается ровно одна строка — чем
            именно порождается процесс.

            ``--initiator-sid`` НЕ передаём: сверка учётной записи (
            п.4) существует ради over-the-shoulder UAC, а здесь процесс
            заведомо порождается тем же пользователем.
            """
            server = self.server
            with server.restart_lock:
                current = server.restart_state
                if current is not None and current.get("status") in ("requesting", "pending"):
                    self._send_json(409, {"error": "Перезапуск уже запрошен — дождитесь его завершения."})
                    return
                server.restart_state = {"status": "requesting", "at": time.time()}

            # committed — тот же приём, что в _api_hub_restart_elevated (
            # M3): любое непредвиденное исключение между «requesting» и явным
            # исходом обязано откатить состояние, иначе все дальнейшие POST
            # получают 409 про перезапуск, которого уже не будет.
            committed = False
            handoff: Optional[Path] = None
            try:
                config = _load_config(config_path)
                run_dir = config.resolve_run_dir()
                handoff = _elevation.handoff_path(run_dir)
                try:
                    _elevation.write_handoff(handoff, session_token)
                except OSError as exc:
                    self._send_json(500, {"error": f"Не удалось подготовить передачу сессии: {exc}"})
                    return

                result_file = run_dir / _RESTART_RESULT_FILE_NAME
                try:
                    result_file.unlink()
                except OSError:
                    pass

                params = _elevation.build_relaunch_params(
                    port=self._hub_port(),
                    host=self._hub_host(),
                    handoff=handoff,
                    config_path=config_path,
                    desktop=desktop_mode,
                    result_file=result_file,
                    insecure=insecure_mode,
                )
                executable, full_params = _elevation.relaunch_command(params)
                # Тот же способ порождения, что у стендов и локального агента:
                # без консольного окна и в СВОЕЙ группе процессов — новый
                # диспетчер обязан пережить завершение этого, которое наступит
                # через секунды (он сам пришлёт нам стоп-запрос на перехвате).
                log_dir = Path(config.log_dir) if config.log_dir else Path.home() / ".standkit" / "logs"
                try:
                    _platform.spawn_hidden(
                        [executable, *full_params],
                        cwd=Path.home(),
                        log_path=log_dir / "standkit-hub-restart.log",
                    )
                except Exception as exc:  # noqa: BLE001 - наружу только понятный текст
                    _elevation.discard_handoff(handoff)
                    self._send_json(
                        500, {"error": f"Не удалось запустить новый процесс диспетчера: {exc}"})
                    return

                with server.restart_lock:
                    server.restart_state = {"status": "pending", "at": time.time()}
                committed = True
                self._send_json(202, {"ok": True, "restarting": True})
                threading.Thread(
                    target=_watch_restart_result,
                    args=(server, result_file, handoff),
                    name="standkit-hub-restart-watch",
                    daemon=True,
                ).start()
            finally:
                if not committed:
                    with server.restart_lock:
                        server.restart_state = None

        # --- API: одноразовая операция с правами над стендом IIS ---

        def _api_hub_elevated_op_start(self) -> None:
            """
            ``POST /api/hub/elevated-op`` — {"stand": str, "action": "start"|
            "stop"|"restart"} — одноразовая операция с правами администратора
            над ОДНИМ стендом IIS, без перезапуска всего диспетчера.

            Ответы: 202 ``{"ok": true, "op_id"}`` — запущено, опрашивать
            ``GET /api/hub/elevated-op/<op_id>``; 409 ``{"cancelled": true}``
            — отказ в UAC, либо ``{"error": "..."}`` без ``cancelled`` — для
            ЭТОГО стенда уже есть активная операция (В3: одна
            активная операция на стенд, повторный запрос — не второй UAC, а
            понятный отказ); 400/404 — валидация (не IIS, стенд не найден,
            elevation не поддерживается на этой ОС).
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            name = body.get("stand")
            action = body.get("action")
            if not isinstance(name, str) or not _security.validate_stand_name(name):
                self._send_json(400, {"error": "invalid stand name"})
                return
            if action not in ("start", "stop", "restart"):
                self._send_json(400, {"error": f"недопустимое действие: {action!r}"})
                return

            config = _load_config(config_path)
            registry = _load_registry(config)
            if name not in registry:
                self._send_json(404, {"error": f"стенд '{name}' не найден"})
                return
            record = registry.get(name)
            if record.host_kind != HostKind.IIS:
                self._send_json(
                    400,
                    {"error": "однократная операция с правами доступна только для стендов IIS"},
                )
                return
            if not _elevation.elevation_supported():
                self._send_json(
                    400, {"error": "Операция с правами администратора доступна только на Windows."}
                )
                return

            server = self.server
            with server.elevated_op_lock:
                _cleanup_stale_elevated_ops(server)
                # Тест-и-сет атомарно под ОДНИМ удержанием лока (В3) — иначе
                # два параллельных POST на один стенд оба проходят проверку
                # до того, как первый успеет её поменять, и Windows показывает
                # пользователю два окна UAC подряд для одного и того же стенда.
                if name in server.elevated_op_stands:
                    self._send_json(
                        409, {"error": f"операция с правами для стенда '{name}' уже запрошена"}
                    )
                    return
                server.elevated_op_stands.add(name)

            # M3: тот же приём, что у ``_api_hub_restart_elevated`` —
            # ``committed`` решает, откатывать ли занятость стенда обратно в
            # ``finally``. Без него ЛЮБОЕ непредвиденное исключение между
            # ``add(name)`` и явным успехом/явной обработанной ошибкой
            # (напр. ``build_elevated_op_params``/``resolve_run_dir`` бросят
            # что-то неожиданное) навсегда заблокировало бы этот стенд —
            # ``elevated_op_stands`` никто больше не очистит.
            committed = False
            try:
                op_id = secrets.token_hex(16)
                result_file = config.resolve_run_dir() / f"standkit-hub-elevated-op-{op_id}.json"
                params = _elevation.build_elevated_op_params(
                    stand=name,
                    action=action,
                    result_file=result_file,
                    config_path=config_path,
                    initiator_sid=_platform.current_user_sid(),
                )
                try:
                    _elevation.relaunch_elevated(params)
                except _elevation.ElevationCancelled as exc:
                    self._send_json(409, {"error": str(exc), "cancelled": True})
                    return
                except _elevation.ElevationError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                with server.elevated_op_lock:
                    # M16: храним путь к result-файлу вместе с меткой времени —
                    # хендлер статуса не должен ПЕРЕСОБИРАТЬ путь из op_id заново
                    # (единственный источник правды — здесь).
                    server.elevated_ops[op_id] = {
                        "started_at": time.monotonic(),
                        "result_file": result_file,
                        "stand": name,
                    }
                committed = True
                self._send_json(202, {"ok": True, "op_id": op_id})
            finally:
                if not committed:
                    with server.elevated_op_lock:
                        server.elevated_op_stands.discard(name)

        def _api_hub_elevated_op_status(self, op_id: str) -> None:
            """
            ``GET /api/hub/elevated-op/<op_id>`` — опрос исхода одноразовой
            операции. Результат читается ИЗ ФАЙЛА (пишет отдельный elevated-
            процесс, см. ``standkit_hub.elevated_op``) и удаляется отсюда же —
            повторный опрос уже отданного результата вернёт 404 (op_id забыт).
            """
            server = self.server
            with server.elevated_op_lock:
                entry = server.elevated_ops.get(op_id)
            if entry is None:
                self._send_json(404, {"error": "операция не найдена"})
                return

            result_file = entry["result_file"]
            result = _elevation.read_result(result_file)
            if result is not None:
                try:
                    result_file.unlink()
                except OSError:
                    pass
                with server.elevated_op_lock:
                    server.elevated_ops.pop(op_id, None)
                    server.elevated_op_stands.discard(entry.get("stand"))
                self._send_json(200, result)
                return

            if time.monotonic() - entry["started_at"] < _elevation.HANDOFF_TTL_SEC:
                self._send_json(200, {"status": "pending"})
                return

            with server.elevated_op_lock:
                server.elevated_ops.pop(op_id, None)
                server.elevated_op_stands.discard(entry.get("stand"))
            # Файл result-файла мог появиться уже ПОСЛЕ истечения TTL (гонка
            # с elevated-процессом, который завис на самой записи) — раз мы
            # уже решили считать операцию истёкшей, подчищаем и его (M16),
            # иначе он остаётся мусором в run_dir навсегда.
            try:
                result_file.unlink()
            except OSError:
                pass
            self._send_json(
                200,
                {
                    "status": "expired",
                    "message": "Операция не завершилась за отведённое время — возможно, окно Windows осталось без ответа.",
                },
            )

        # --- API: ярлык ---

        def _api_shortcut_install(self) -> None:
            result = install_desktop_shortcut()
            self._send_json(200 if result.ok else 400, {"ok": result.ok, "path": result.path, "message": result.message})

        def _api_shortcut_uninstall(self) -> None:
            result = uninstall_desktop_shortcut()
            self._send_json(200 if result.ok else 400, {"ok": result.ok, "path": result.path, "message": result.message})

        # --- API: лицензия BPMkit ---
        #
        # Хаб здесь — тонкий прокси к CLI самого MCP (см. standkit_hub/license_api.py):
        # своей лицензионной логики у него нет и быть не может. Все три мутации
        # (запись ключа текстом, запись из файла, снятие активации) проходят обычный
        # _authorize_mutation — послаблений «это же локально» тут нет.

        def _license_settings(self):
            """Секция ``companion`` свежего конфига — источник пути к CLI BPMkit."""
            return _load_config(config_path).companion

        def _license_snapshot(self, *, wait_cli: bool = True) -> dict:
            """``wait_cli=False`` -- экран: холодный CLI проверяет в фоне (поле ``checking``);
            ответ на смену ключа ждёт точную сводку."""
            read = license_api.license_info if wait_cli else license_api.license_snapshot
            snapshot = read(self._license_settings())
            # последний результат пробы связи этого процесса хаба —
            # баннер «не может подтвердить лицензию» показывает его и после
            # перезагрузки вкладки. В кэш сводки не попадает (живёт своим сроком).
            probe = license_api.last_net_probe()
            if probe is not None and snapshot.get("edition") == license_api.EDITION_COMPANION:
                snapshot = dict(snapshot)
                snapshot["net_probe_last"] = probe
            # фоновая активация после записи ключа: UI показывает «проверяется
            # сервером…» и опрашивает сводку, пока она идёт.
            job = license_api.activation_job()
            if job is not None and snapshot.get("edition") == license_api.EDITION_COMPANION:
                snapshot = dict(snapshot)
                snapshot["activation_job"] = job
            return snapshot

        @staticmethod
        def _license_store_extra(payload) -> dict:
            """Поля исхода записи ключа для UI (ключа в них нет): замена/продление,
            судьба активации, убранные копии прежнего ключа."""
            payload = payload if isinstance(payload, dict) else {}
            return {k: payload[k] for k in ("replaced", "online_activation", "shadow")
                    if k in payload}

        def _send_license_error(self, exc: "license_api.LicenseCliError") -> None:
            self._send_json(exc.status, exc.to_dict())

        def _api_license_get(self) -> None:
            """Сводка лицензии. Конверт не запрашивается и наружу не уходит."""
            self._send_json(200, self._license_snapshot(wait_cli=False))

        def _api_license_put(self) -> None:
            """Новый ключ текстом. В ответе — СВЕЖИЙ снимок, а не эхо запроса.

            Тело запроса наружу не возвращается ни при каком исходе: в нём ключ.
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            token = body.get("token")
            if not isinstance(token, str) or not token.strip():
                self._send_json(400, {"ok": False,
                                      "error": "поле 'token' обязательно и должно быть непустой строкой",
                                      "detail": ""})
                return
            try:
                stored = license_api.license_store_token(self._license_settings(), token)
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_license_ok(extra=self._license_store_extra(stored))

        def _api_license_file(self) -> None:
            """Ключ из файла, выбранного нативным диалогом: через браузер он не едет."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            path_value = body.get("path")
            if not isinstance(path_value, str) or not path_value.strip():
                self._send_json(400, {"ok": False,
                                      "error": "поле 'path' обязательно и должно быть непустой строкой",
                                      "detail": ""})
                return
            try:
                stored = license_api.license_store_file(self._license_settings(), path_value)
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_license_ok(extra=self._license_store_extra(stored))

        def _api_license_delete(self) -> None:
            """Снятие активации у издателя + локальное удаление ключа.

            Поля исхода (``remote``/``removed``/``left``) отдаются как есть: их
            трактует UI, хаб в них не заглядывает.
            """
            try:
                result = license_api.license_deactivate(self._license_settings())
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_license_ok(extra=result)

        def _api_license_net_probe(self) -> None:
            """``POST /api/license/net-probe`` — проба связи с сервером активации:
            ``setup net-probe --json``. Ответ ``{"ok": true, "probe": {...}}``:
            ``ok`` — что CLI отработал, итог пробы — в ``probe.ok``. Тело запроса не
            читается (адрес сервера берёт сам MCP из своей конфигурации)."""
            try:
                probe = license_api.net_probe(self._license_settings())
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_json(200, {"ok": True, "probe": probe})

        def _api_license_refresh(self) -> None:
            """``POST /api/license/refresh`` — «Повторить активацию»:
            немедленная онлайн-сверка мимо часового интервала MCP. Ответ — свежий
            снимок той же формы, что ``GET /api/license``.

            Тело ``{"background": true}`` (экран лицензии) — попытка идёт ФОНОМ
            (``license_api.start_background_activation``, как после записи ключа):
            ответ сразу, со снимком и ``activation_job``; если попытка уже идёт —
            новая не запускается (``started: false``). MCP повторяет validate на
            сетевом отказе, и синхронный ответ занимал бы до ~1,5 мин."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            if body.get("background") is True:
                try:
                    license_api._cli_or_raise(self._license_settings())
                except license_api.LicenseCliError as exc:
                    self._send_license_error(exc)
                    return
                started = license_api.start_background_activation(self._license_settings())
                self._send_license_ok(extra={"started": bool(started)})
                return
            try:
                license_api.license_refresh(self._license_settings())
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_license_ok()

        def _api_diag_bundle(self) -> None:
            """``POST /api/diag/bundle`` — собрать архив диагностики:
            ``setup diag-bundle --json``. По сети ничего не отправляется."""
            try:
                result = diag_api.diag_bundle(self._license_settings())
            except license_api.LicenseCliError as exc:
                self._send_license_error(exc)
                return
            self._send_json(200, result)

        def _api_diag_open_folder(self) -> None:
            """``POST /api/diag/open-folder`` — открыть папку ПОСЛЕДНЕГО архива,
            собранного этим процессом. Путь из тела запроса не принимается."""
            ok, message = diag_api.open_last_bundle_folder()
            self._send_json(200 if ok else 400, {"ok": ok, "message": message})

        def _send_license_ok(self, *, extra: Optional[dict] = None) -> None:
            """Успех мутации = свежий снимок лицензии плюс поля исхода операции.

            Форма ответа НАМЕРЕННО совпадает с ``GET /api/license``: фронту не нужен
            второй запрос и второй разбор, а состояние экрана после действия не может
            разъехаться с тем, что покажет следующее чтение.
            """
            payload = dict(self._license_snapshot())
            for key, value in (extra or {}).items():
                if key != "edition":
                    payload[key] = value
            payload["ok"] = True
            self._send_json(200, payload)

        # --- API: согласия MCP ---
        #
        # Хаб — тот же тонкий прокси к CLI, что у лицензии выше (см.
        # standkit_hub/consent_api.py): своей логики согласий у диспетчера нет.
        # Отличие от лицензии — раздел виден ВСЕГДА, в т.ч. без CLI: там где
        # лицензия отвечала 503 на отсутствие CLI, согласия отвечают 200 со
        # сводкой `available: false` — раздел обязан показать причину текстом
        # (см. docstring consent_api._unavailable_snapshot).

        def _consent_settings(self):
            """Секция ``companion`` свежего конфига — тот же путь к CLI, что и
            у лицензии (poле ``mcp_cli``), второго не заводим."""
            return _load_config(config_path).companion

        def _api_consent_get(self) -> None:
            self._send_json(200, consent_api.consent_info(self._consent_settings()))

        def _api_consent_post(self) -> None:
            """Изменить одно или несколько согласий одним вызовом CLI.

            Принимаются ТОЛЬКО четыре известных флага (см.
            ``consent_api.CONSENT_FLAGS``) — любое другое поле в теле — 400, а
            не тихий игнор: раздел про приватность обязан явно отказать на
            непонятный ввод, а не угадывать намерение. Значение каждого флага
            обязано быть булевым — строка `"true"` тут не булево значение,
            даже если выглядит похоже.
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            unknown = sorted(set(body.keys()) - set(consent_api.CONSENT_FLAGS.keys()))
            if unknown:
                self._send_json(400, {
                    "ok": False,
                    "error": f"неизвестное поле в теле запроса: {unknown[0]}",
                    "detail": f"допустимые поля: {', '.join(sorted(consent_api.CONSENT_FLAGS.keys()))}",
                })
                return
            flags: dict = {}
            for name in consent_api.CONSENT_FLAGS:
                if name not in body:
                    continue
                value = body[name]
                if not isinstance(value, bool):
                    self._send_json(400, {
                        "ok": False,
                        "error": f"поле '{name}' обязано быть булевым значением (true/false)",
                        "detail": "",
                    })
                    return
                flags[name] = value
            try:
                # `consent_set` само уже не бросает `ConsentCliError` (см. его
                # docstring, ревью Opus Б3) — try/except здесь defense-in-depth,
                # тот же контур, что у мутаций лицензии: неожиданное исключение
                # из consent_api не имеет права оборвать соединение молча.
                snapshot = consent_api.consent_set(self._consent_settings(), flags)
            except consent_api.ConsentCliError as exc:
                self._send_json(200, {
                    "ok": True,
                    "available": False,
                    "reason": exc.detail or exc.error,
                    "cli": None,
                    "cli_source": None,
                })
                return
            self._send_json(200, snapshot)

        # --- API: режим данных стенда ---
        #
        # Отдельный маршрут, а не часть согласий: согласия живут в CLI BPMkit, режим — в
        # записи стенда реестра (standkit_hub/data_mode_api.py). Доступен и без CLI.

        def _api_data_mode_get(self) -> None:
            try:
                info = data_mode_api.data_mode_info(_registry_path_of(_load_config(config_path)))
            except data_mode_api.DataModeError as exc:
                self._send_json(exc.status, {"ok": False, "error": exc.error})
                return
            self._send_json(200, info)

        def _api_data_mode_post(self) -> None:
            """Тело: ``stand``, ``mode`` и, по желанию, ``mask_columns`` (список имён колонок)."""
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            unknown = sorted(set(body.keys()) - {"stand", "mode", "mask_columns"})
            if unknown:
                self._send_json(400, {"ok": False,
                                      "error": f"неизвестное поле в теле запроса: {unknown[0]}"})
                return
            try:
                info = data_mode_api.data_mode_set(
                    _registry_path_of(_load_config(config_path)), body.get("stand"),
                    body.get("mode"), body.get("mask_columns"))
            except data_mode_api.DataModeError as exc:
                self._send_json(exc.status, {"ok": False, "error": exc.error})
                return
            invalidate_caches()
            self._send_json(200, info)

        # --- API: нативный выбор файла/каталога ---

        def _api_pick(self) -> None:
            """Диалог ОС «выберите файл/каталог» → путь (или ``null`` при отмене).

            Мутацией это не является, но метод — POST (у запроса есть тело), а
            значит и контур CSRF тот же: диалог поднимает окно на машине оператора,
            и дёргать его со стороннего сайта нельзя.
            """
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            kind = body.get("kind") or "file"
            if kind not in pick_dialog.PICK_KINDS:
                self._send_json(400, {"error": "поле 'kind' должно быть 'file' или 'dir'"})
                return
            for field in ("title", "initial", "filter"):
                if field in body and body[field] is not None and not isinstance(body[field], str):
                    self._send_json(400, {"error": f"поле {field!r} должно быть строкой"})
                    return
            try:
                result = pick_dialog.pick(
                    kind,
                    title=str(body.get("title") or ""),
                    initial=str(body.get("initial") or ""),
                    file_filter=str(body.get("filter") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - диалог ОС не роняет хаб
                self._send_json(500, {"path": None,
                                      "error": f"диалог выбора не открыт: {type(exc).__name__}: {exc}"})
                return
            self._send_json(200, result)

        # --- API: канал обновлений издателя ---
        #
        # Шесть действий и один статус. Все действия — мутации (ходят в сеть,
        # пишут файлы, подменяют исполняемый файл MCP), поэтому проходят
        # ``_authorize_mutation`` наравне со start/stop стенда: double-submit
        # заголовок плюс локальный Origin/Referer. Послаблений «это же
        # служебный вызов» здесь нет и быть не может (SECURITY.md §4.1).

        def _companion_scheduler(self):
            """Планировщик канала этого сервера (``server.companion_runner``), если он поднят.

            Тем же способом, что и ``_poller``: атрибут сервера, а не глобаль.
            ``None`` означает три разные вещи — свободная редакция, выключенный
            настройкой канал, не поднявшийся поток; их разводит ``_api_companion_*``.

            Назван ``_scheduler``, а не ``_runner``, чтобы не затенять модульное
            имя ``_companion_runner`` — это МОДУЛЬ канала, и путать объект
            планировщика с модулем в одном методе слишком легко.
            """
            return getattr(self.server, "companion_runner", None)

        def _companion_guard(self) -> bool:
            """Свободная редакция → 503 и явный ``edition``. False = ответ отправлен."""
            if companion_available():
                return True
            self._send_json(503, {"error": COMPANION_UNAVAILABLE_MESSAGE,
                                  "edition": EDITION_FREE})
            return False

        def _companion_enabled(self) -> bool:
            """Главный рубильник ``companion.enabled`` из свежего конфига.

            Битый/недоступный конфиг трактуется как «выключен»: предлагать
            действия канала, не сумев прочитать его настройки, — способ сходить
            в сеть с чужим ключом, а не удобство.
            """
            try:
                return bool(_load_config(config_path).companion.enabled)
            except (OSError, ValueError, AttributeError):
                return False

        def _companion_status_dict(self) -> dict:
            """Статус канала для ответа. Отказ канала не имеет права уронить ответ
            хаба, поэтому ошибка превращается в поле ``last_error`` той же формы."""
            try:
                return companion_status(config_path, self._companion_scheduler())
            except Exception as exc:  # noqa: BLE001 - см. докстринг
                return {"running": False, "edition": EDITION_COMPANION,
                        "last_error": f"статус канала не получен: {type(exc).__name__}: {exc}"}

        def _api_companion_status(self) -> None:
            """Карточка канала. Выключенный канал — тоже 200.

            Отвечать ошибкой на статус выключенного канала нельзя: UI обязан
            показать, ПОЧЕМУ ничего не происходит, и дать включить обратно. Отказ
            в этом месте оставил бы пользователя с пустой вкладкой и без объяснения.
            """
            if not self._companion_guard():
                return
            status = self._companion_status_dict()
            status["edition"] = EDITION_COMPANION
            status["enabled"] = self._companion_enabled()
            # Верхнеуровневая сводка паттернов: версия и число применённых.
            # Вкладке «Обновления» она нужна одной строкой, а не раскопками по
            # состоянию; ключа нет, когда данных нет (см. companion_patterns_summary).
            patterns = companion_patterns_summary(status)
            if patterns is not None:
                status["patterns"] = patterns
            self._send_json(200, status)

        def _api_self_update_outcome(self) -> None:
            """Исход самообновления для вкладки, чья сессия оборвана перезапуском.

            Авторизация — билет, а не сессия (см. шапку модуля). Любой отказ — один
            и тот же 404: ни редакция, ни факт обновления без билета не видны."""
            ticket = self.headers.get(_UPDATE_TICKET_HEADER)
            outcome = None
            if ticket and companion_available():
                try:
                    runner = self._companion_scheduler()
                    if runner is None:
                        runner = _companion_runner.build_runner(config_path)
                    outcome = runner.self_update_outcome_by_ticket(ticket)
                except Exception:  # noqa: BLE001 - без исхода вкладка скажет «неизвестно»
                    outcome = None
            if not outcome:
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(200, {"state": outcome["state"], "reason": outcome["reason"]})

        def _api_companion_patterns_stats(self) -> None:
            """Счётчик библиотеки паттернов и статус сверки индекса для окна «Обновления».

            Тела паттернов выдаются онлайн по лицензии; на диск клиента компаньон кладёт
            только индекс — и сам докачивает его, когда на сервере опубликован другой
            (``index``: ``status`` = ``ok``/``stale``/``offline``/``no_license``/
            ``not_published``/``disabled``/``never``, «актуален» — только ``ok``). Ответ
            НЕ ждёт сеть: отдаётся последнее известное значение, а устаревшее обновляется
            (вместе со сверкой) в фоновом потоке канала (``refreshing: true`` — UI
            перечитает чуть позже). Отказ превращается в строку «нет связи с
            сервером»/«лицензия не активна», а не в ошибку ответа.
            """
            if not self._companion_guard():
                return
            if not self._companion_enabled():
                stats = {"status": "disabled", "refreshing": False,
                         "index": {"status": "disabled",
                                   "title": "канал обновлений выключен"}}
                if _companion_patterns is not None:
                    stats["line"] = _companion_patterns.stats_line(stats)
                self._send_json(200, stats)
                return
            try:
                runner = self._companion_scheduler()
                if runner is None:
                    # Канал включён, но планировщика нет — одноразовый раннер: фоновый
                    # поток запишет результат в состояние, следующий опрос его увидит.
                    runner = _companion_runner.build_runner(config_path)
                stats = runner.patterns_stats()
            except Exception as exc:  # noqa: BLE001 - справочная строка не роняет окно
                stats = _companion_patterns.stats_from_error(exc)
                stats["line"] = _companion_patterns.stats_line(stats)
                index = _companion_patterns.index_status_from_error(exc)
                index["title"] = _companion_patterns.INDEX_STATUS_TITLES.get(
                    index["status"], index["status"])
                stats["index"] = index
                stats["refreshing"] = False
            self._send_json(200, stats)

        def _api_companion_action(self, action: str) -> None:
            """Одно явное действие человека (кнопка UI) → ``runner.run_action``.

            Возвращаем и результат, и СВЕЖИЙ статус: после ``apply_update``
            меняется всё разом — доступные действия, флаг перезапуска, текущая
            версия, — и второй запрос за статусом успел бы разъехаться с первым.

            Конверт лицензии в ответ не попадает ни при каком исходе: тело
            собирается только из результата канала и его же типизированной
            ошибки; присланное клиентом тело наружу не возвращается вовсе.
            """
            if not self._companion_guard():
                return
            body = self._read_json_body(max_bytes=max_body_bytes)
            if body is None:
                return
            if not self._companion_enabled():
                # 409, а не 403: запрос корректен и разрешён, он противоречит
                # текущему состоянию — рубильнику, который выключил сам человек.
                self._send_json(409, {"error": COMPANION_DISABLED_MESSAGE,
                                      "edition": EDITION_COMPANION, "enabled": False})
                return

            version = None
            if action in COMPANION_VERSION_ACTIONS:
                raw = body.get("version")
                if raw is not None and not isinstance(raw, str):
                    self._send_json(400, {"error": "поле 'version' должно быть строкой"})
                    return
                version = (raw or "").strip() or None

            try:
                runner = self._companion_scheduler()
                if runner is None:
                    # Канал включён, но планировщика нет (поток не поднялся). Работаем
                    # одноразовым раннером: ручное действие человека не должно зависеть
                    # от фонового потока — иначе диагностика «почему не работает»
                    # требовала бы перезапуска хаба. Сборка внутри try намеренно:
                    # исключение отсюда обязано стать ответом, а не оборванным
                    # соединением с трейсбеком в консоли (http.server на не пойманном
                    # исключении не отвечает вовсе).
                    runner = _companion_runner.build_runner(config_path)
                # Файл релиза и установщика -- сотни МБ: качает фоновый поток, запрос отвечает
                # сразу, ход и отказ окно видит в `status.staging`.
                extra = {"background": True} if action in COMPANION_BACKGROUND_ACTIONS else {}
                result = runner.run_action(action, version=version, **extra)
            except Exception as exc:  # noqa: BLE001 - разбор ниже
                # Ловится всё, а разбирается по типу. Отдельной ветки под
                # ValueError здесь НЕТ намеренно: единственный ValueError,
                # который умеет бросить канал, — «неизвестное действие», а это
                # ошибка маршрутизации ХАБА (таблица маршрутов разошлась с
                # ACTIONS), то есть честные 500, а не 400 «клиент неправ».
                # Отвечать 400 на ValueError вообще опасно: любой ValueError из
                # глубины канала (разбор чужого JSON) стал бы «неверным запросом».
                if _is_companion_error(exc):
                    code, payload = companion_error_payload(exc)
                    self._send_json(code, payload)
                    return
                # Незнакомое исключение: наружу — только класс и текст, без
                # трейсбека. Трейсбек в браузере — это пути установки и куски
                # чужого кода в ответе, который пользователь пришлёт в поддержку.
                self._send_json(500, {
                    "error": f"Внутренняя ошибка канала обновлений: {type(exc).__name__}: {exc}",
                    "kind": "unknown"})
                return

            if action == "apply_hub" and isinstance(result, dict) and result.get("launched"):
                # помощник самообновления диспетчера уже запущен
                # (`hub_channel.apply_self_update`) и ждёт выхода ЭТОГО pid —
                # хаб обязан завершиться сам, тем же штатным путём, что
                # `POST /api/hub/shutdown` (мьютекс первым, дети-стенды живут,
                # см. докстринг `_api_hub_shutdown`). Ответ уходит клиенту
                # ДО shutdown — иначе вкладка увидит обрыв соединения вместо
                # подтверждения запуска обновления.
                self._send_json(200, {"ok": True, "result": result,
                                      "status": self._companion_status_dict()})
                try:
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                        OSError, ValueError):
                    pass
                server = self.server
                if not getattr(server, "self_shutdown_requested", False):
                    server.request_self_shutdown()
                return

            self._send_json(200, {"ok": True, "result": result,
                                  "status": self._companion_status_dict()})

        # --- маршрутизация ---

        def do_GET(self) -> None:  # noqa: N802 - сигнатура BaseHTTPRequestHandler
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self._handle_root(parsed)
                return

            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return

            if path == BPMKIT_COOKBOOK_ROUTE:
                self._serve_bpmkit_cookbook()
                return

            if not path.startswith("/api/"):
                self._send_json(404, {"error": "not found"})
                return

            if path == "/api/stands":
                if not self._authorize_read():
                    return
                self._api_stands(parsed)
                return

            if path == "/api/events":
                # SSE-поток. EventSource не умеет слать кастомные заголовки —
                # авторизация проходит по session-cookie (HttpOnly+SameSite=
                # Strict), т.е. ровно тот же _authorize_read, что и у прочих
                # GET /api/*, без послаблений.
                if not self._authorize_read():
                    return
                self._api_events()
                return

            if path == "/api/settings":
                if not self._authorize_read():
                    return
                self._api_settings_get()
                return

            if path == "/api/version":
                if not self._authorize_read():
                    return
                self._api_version()
                return

            if path == _SELF_UPDATE_OUTCOME_PATH:
                # без _authorize_read намеренно: см. _api_self_update_outcome.
                self._api_self_update_outcome()
                return

            if path == _SELF_VERSION_PATH:
                # работает БЕЗ лицензии (обычный _authorize_read, как у
                # прочих GET /api/*) — свободная редакция обязана уметь показать
                # хотя бы версию диспетчера.
                if not self._authorize_read():
                    return
                self._api_self_version(force=False)
                return

            if path == "/api/agent/status":
                if not self._authorize_read():
                    return
                self._api_agent_status()
                return

            if path == "/api/remote/status":
                if not self._authorize_read():
                    return
                self._api_remote_status()
                return
            if path == "/api/mcp/overview":
                if not self._authorize_read():
                    return
                self._api_mcp_overview(parsed)
                return
            if path == "/api/remote/logon-task":
                if not self._authorize_read():
                    return
                self._api_remote_logon_task_status()
                return

            if path == "/api/license":
                # Сводка лицензии — обычное чтение (в ней нет ни ключа, ни конверта).
                if not self._authorize_read():
                    return
                self._api_license_get()
                return

            if path == "/api/consent":
                # Сводка согласий — обычное чтение, доступна и без
                # лицензии, и без CLI (см. _api_consent_get / consent_api).
                if not self._authorize_read():
                    return
                self._api_consent_get()
                return

            if path == "/api/data-mode":
                if not self._authorize_read():
                    return
                self._api_data_mode_get()
                return

            if path == "/api/companion/status":
                # Чтение статуса канала — обычный GET /api/*: токен из cookie
                # ИЛИ заголовка. Отвечает и при выключенном канале (см.
                # _api_companion_status), и в свободной редакции (503).
                if not self._authorize_read():
                    return
                self._api_companion_status()
                return

            if path == "/api/companion/patterns-stats":
                # Справочный счётчик библиотеки паттернов на сервере — обычное чтение;
                # сетевой запрос (если значение устарело) идёт в фоне, ответ мгновенный.
                if not self._authorize_read():
                    return
                self._api_companion_patterns_stats()
                return

            if path == "/api/hub/elevation":
                if not self._authorize_read():
                    return
                self._api_hub_elevation()
                return

            m = _ELEVATED_OP_ANY_RE.match(path)
            if m:
                if not self._authorize_read():
                    return
                op_id = m.group("op_id")
                if not _OP_ID_RE.match(op_id):
                    self._send_json(400, {"error": "invalid op_id"})
                    return
                self._api_hub_elevated_op_status(op_id)
                return

            m = _SECRET_RE.match(path)
            if m:
                if not self._authorize_read():
                    return
                self._api_secret_get(_secret_ref_from_path(m))
                return

            m = _STAND_LOGS_SUB_RE.match(path)
            if m:
                # Единственный суб-путь — "open-folder", он только POST
                # (мутация: запускает процесс на хосте). GET сюда — 404.
                self._send_json(404, {"error": "not found"})
                return

            m = _STAND_CONFIG_RE.match(path)
            if m:
                if not self._authorize_read():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_config(m.group("name"))
                return

            m = _STAND_ACTION_RE.match(path)
            if m and m.group("action") == "status":
                if not self._authorize_read():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_status(m.group("name"))
                return
            if m and m.group("action") == "logs":
                if not self._authorize_read():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_logs(m.group("name"), parsed)
                return
            if m and m.group("action") == "state":
                if not self._authorize_read():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_state(m.group("name"), parsed)
                return

            self._send_unknown_api_route()

        def do_POST(self) -> None:  # noqa: N802 - сигнатура BaseHTTPRequestHandler
            parsed = urlparse(self.path)
            path = parsed.path

            if not path.startswith("/api/"):
                self._send_json(404, {"error": "not found"})
                return

            if path == "/api/settings":
                if not self._authorize_mutation():
                    return
                self._api_settings_post()
                return

            if path == _SELF_VERSION_CHECK_PATH:
                # принудительная проверка — мутация (сетевой поход), та
                # же авторизация, что у остальных POST /api/* (double-submit +
                # локальный Origin); работает БЕЗ лицензии, как и GET-версия.
                if not self._authorize_mutation():
                    return
                self._api_self_version(force=True)
                return

            action = COMPANION_ACTION_ROUTES.get(path)
            if action is not None:
                # Все действия канала — мутации без исключений: даже «просто
                # проверить обновление» ходит в сеть с лицензионным конвертом.
                if not self._authorize_mutation():
                    return
                self._api_companion_action(action)
                return

            if path == "/api/agent/start":
                if not self._authorize_mutation():
                    return
                self._api_agent_start()
                return
            if path == "/api/agent/stop":
                if not self._authorize_mutation():
                    return
                self._api_agent_stop()
                return

            if path == "/api/remote/start":
                if not self._authorize_mutation():
                    return
                self._api_remote_start()
                return
            if path == "/api/remote/stop":
                if not self._authorize_mutation():
                    return
                self._api_remote_stop()
                return
            if path == "/api/remote/token/generate":
                if not self._authorize_mutation():
                    return
                self._api_remote_token_generate()
                return
            if path == "/api/remote/token/reveal":
                if not self._authorize_mutation():
                    return
                self._api_remote_token_reveal()
                return
            if path == "/api/mcp/restart":
                if not self._authorize_mutation():
                    return
                self._api_mcp_restart()
                return
            if path == "/api/remote/logon-task":
                if not self._authorize_mutation():
                    return
                self._api_remote_logon_task_set()
                return

            if path == _STAND_REGISTER_PATH:
                if not self._authorize_mutation():
                    return
                self._api_stand_register()
                return

            if path == _STAND_UPDATE_PATH:
                if not self._authorize_mutation():
                    return
                self._api_stand_update()
                return

            if path == _PROBE_FOLDER_PATH:
                if not self._authorize_mutation():
                    return
                self._api_probe_folder()
                return

            if path == _TEST_CONNECTION_PATH:
                if not self._authorize_mutation():
                    return
                self._api_test_connection()
                return

            if path == _FS_BROWSE_PATH:
                if not self._authorize_mutation():
                    return
                self._api_fs_browse()
                return

            if path == "/api/license/file":
                if not self._authorize_mutation():
                    return
                self._api_license_file()
                return

            # проба связи, повтор активации, архив диагностики —
            # запускают процесс CLI и ходят в сеть/на диск, поэтому авторизуются как
            # мутации (double-submit + локальный Origin), хотя ключ не меняют.
            if path == "/api/license/net-probe":
                if not self._authorize_mutation():
                    return
                self._api_license_net_probe()
                return

            if path == "/api/license/refresh":
                if not self._authorize_mutation():
                    return
                self._api_license_refresh()
                return

            if path == "/api/diag/bundle":
                if not self._authorize_mutation():
                    return
                self._api_diag_bundle()
                return

            if path == "/api/diag/open-folder":
                if not self._authorize_mutation():
                    return
                self._api_diag_open_folder()
                return

            if path == "/api/consent":
                # Мутация согласий — тот же double-submit + локальный
                # Origin, что у прочих мутаций; послаблений «это же локально»
                # нет и здесь.
                if not self._authorize_mutation():
                    return
                self._api_consent_post()
                return

            if path == "/api/data-mode":
                # Ослабление режима открывает данные стенда модели: контур мутаций тот же.
                if not self._authorize_mutation():
                    return
                self._api_data_mode_post()
                return

            if path == "/api/pick":
                if not self._authorize_mutation():
                    return
                self._api_pick()
                return

            if path == "/api/hub/shutdown":
                # Выход — мутация сильнее некуда (процесс завершится), та же
                # связка double-submit + локальный Origin, что у остальных.
                if not self._authorize_mutation():
                    return
                self._api_hub_shutdown()
                return

            if path == "/api/hub/open-folder":
                # открытие фиксированной папки (см. докстринг
                # _api_hub_open_folder) — та же авторизация мутации, что у
                # остальных POST /api/hub/*, хотя сама операция ничего не
                # меняет на диске: она запускает процесс (Проводник).
                if not self._authorize_mutation():
                    return
                self._api_hub_open_folder()
                return

            if path == "/api/hub/restart":
                # Перезапуск БЕЗ повышения прав: процесс будет
                # заменён своей же копией — мутация, авторизация та же.
                if not self._authorize_mutation():
                    return
                self._api_hub_restart()
                return

            if path == "/api/hub/restart-elevated":
                # Мутация в самом сильном смысле: процесс диспетчера будет
                # заменён на elevated. Та же связка double-submit + локальный
                # Origin, что у остальных мутаций.
                if not self._authorize_mutation():
                    return
                self._api_hub_restart_elevated()
                return

            if path == _ELEVATED_OP_PATH:
                # Тоже сильная мутация (новый elevated-процесс), та же связка
                # CSRF-заголовок + локальный Origin.
                if not self._authorize_mutation():
                    return
                self._api_hub_elevated_op_start()
                return

            if path == "/api/shortcut/install":
                if not self._authorize_mutation():
                    return
                self._api_shortcut_install()
                return
            if path == "/api/shortcut/uninstall":
                if not self._authorize_mutation():
                    return
                self._api_shortcut_uninstall()
                return

            m = _SECRET_RE.match(path)
            if m:
                if not self._authorize_mutation():
                    return
                self._api_secret_post(_secret_ref_from_path(m))
                return

            m = _STAND_LOGS_SUB_RE.match(path)
            if m and m.group("sub") == "open-folder":
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_logs_open_folder(m.group("name"), parsed)
                return

            if path == _IIS_DETECT_PATH:
                if not self._authorize_mutation():
                    return
                self._api_iis_detect()
                return

            m = _STAND_ACTION_RE.match(path)
            if m and m.group("action") in ("start", "stop", "restart"):
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_action(
                    m.group("name"), m.group("action"), force=self._force_from_qs(parsed)
                )
                return
            if m and m.group("action") == "adopt":
                # Усыновление — мутация (пишет pidfile и открывает диспетчеру
                # возможность убить найденный процесс), поэтому та же связка
                # CSRF-заголовок + локальный Origin, что у stop/restart.
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_adopt(m.group("name"))
                return
            if m and m.group("action") == "redis-clear":
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_redis_clear(m.group("name"))
                return
            if m and m.group("action") == "probe":
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_probe(m.group("name"))
                return
            if m and m.group("action") == "migrate-secrets":
                if not self._authorize_mutation():
                    return
                if not _security.validate_stand_name(m.group("name")):
                    self._send_json(400, {"error": "invalid stand name"})
                    return
                self._api_stand_migrate_secrets(m.group("name"))
                return

            self._send_unknown_api_route()

        def do_DELETE(self) -> None:  # noqa: N802 - сигнатура BaseHTTPRequestHandler
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/license":
                if not self._authorize_mutation():
                    return
                self._api_license_delete()
                return

            m = _SECRET_RE.match(path)
            if m:
                if not self._authorize_mutation():
                    return
                self._api_secret_delete(_secret_ref_from_path(m))
                return

            self._send_unknown_api_route()

        def do_PUT(self) -> None:  # noqa: N802 - сигнатура BaseHTTPRequestHandler
            """Единственный PUT хаба — запись лицензионного ключа.

            PUT, а не POST, осознанно: ключ на машине один, и запрос заменяет его
            целиком (идемпотентная замена ресурса), а не добавляет ещё один.
            """
            parsed = urlparse(self.path)
            if parsed.path == "/api/license":
                if not self._authorize_mutation():
                    return
                self._api_license_put()
                return
            self._send_json(405, {"error": "method not allowed"})

        def do_PATCH(self) -> None:  # noqa: N802 - сигнатура BaseHTTPRequestHandler
            self._send_json(405, {"error": "method not allowed"})

    return Handler


# Пауза перед самозавершением после успешного запроса UAC. Нужна, чтобы ответ
# 202 успел уйти в браузер: закрой мы сокет сразу — вкладка увидела бы обрыв
# соединения вместо подтверждения и решила бы, что перезапуск не начался.
_SHUTDOWN_DELAY_SEC = 1.0


# Имя файла результата перезапуска в run_dir — предыдущий (от отменённой/
# протухшей попытки) перед НОВЫМ запросом удаляется, чтобы не прочитать чужой
# исход как относящийся к текущей попытке.
_RESTART_RESULT_FILE_NAME = "standkit-hub-restart-result.json"

# Шаг опроса файла результата перезапуска наблюдателем (_watch_restart_result).
_RESTART_RESULT_POLL_INTERVAL_SEC = 0.3


def _watch_restart_result(
    server: "HubHTTPServer",
    result_file: Path,
    handoff: Path,
    *,
    ttl: float = _elevation.HANDOFF_TTL_SEC,
    poll_interval: float = _RESTART_RESULT_POLL_INTERVAL_SEC,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """
    Фоновый наблюдатель за исходом перезапуска «с правами администратора»: опрашивает ``result_file``, который НОВЫЙ процесс
    пишет по протоколу ``standkit_hub.__main__`` (``--initiator-sid``/
    ``--result-file``): ``refused`` (SID не совпал), ``serving`` (bind
    удался — новый процесс обслуживает порт) либо ``failed`` (перехват/bind
    не удались).

    ЭТОТ НАБЛЮДАТЕЛЬ БОЛЬШЕ НЕ РЕШАЕТ СУДЬБУ СТАРОГО ПРОЦЕССА —
    только ОТРАЖАЕТ статус для UI (``GET /api/hub/elevation`` → ``restart``):
      - ``serving`` — успех. Самозавершение старого процесса запускается НЕ
        отсюда, а файлом-запросом остановки (``standkit_hub.instance``,
        Б1), который новый процесс отправляет ГОРАЗДО РАНЬШЕ, на шаге
        перехвата порта, — то есть де-факто уже произошло (или вот-вот
        произойдёт) к моменту, когда здесь появляется ``serving``. Файл
        передачи сессии новый процесс уже прочитал и удалил САМ
        (``read_handoff``) — этот наблюдатель его не трогает.
      - ``refused``/``failed``/таймаут — новый процесс не смог/не имел права
        подхватить работу, а старый как раз ЖИВ (файл-запрос остановки либо
        не отправлялся вовсе (SID не совпал — refused до перехвата), либо
        отправлялся, но сам факт неудачи никак не отменяет уже начатое
        самозавершение старого — см. ниже «остаточный риск»). Состояние
        уходит в ``restart_state`` для UI, файл передачи сессии подчищается
        (новый процесс мог не успеть/не иметь права его прочитать).

    ОСТАТОЧНЫЙ РИСК (сознательно принят, не забыт — см. также докстринг
    ``standkit_hub.__main__._write_relaunch_result``): если новый процесс
    УСПЕЛ отправить файл-запрос остановки (старый начинает самозавершение),
    но ЗАТЕМ не смог выполнить строгий bind (порт неожиданно занят третьим
    процессом, диск недоступен и т.п.) — пользователь на короткое время
    остаётся вообще без диспетчера, до следующего запуска по ярлыку. Полное
    устранение потребовало бы транзакционной передачи слушающего сокета
    между процессами, чего ОС не даёт.

    ``clock``/``sleep`` подменяются в тестах — реальные секунды
    ``HANDOFF_TTL_SEC`` ни один тест ждать не должен.
    """
    deadline = clock() + ttl
    outcome: Optional[dict] = None
    while clock() < deadline:
        outcome = _elevation.read_result(result_file)
        if outcome is not None:
            break
        sleep(poll_interval)
    if outcome is None:
        # Последняя проверка ровно на дедлайне — не потерять результат,
        # появившийся впритык.
        outcome = _elevation.read_result(result_file)

    status = outcome.get("status") if outcome else None

    if status == "serving":
        try:
            result_file.unlink()
        except OSError:
            pass
        with server.restart_lock:
            server.restart_state = None
        return

    try:
        result_file.unlink()
    except OSError:
        pass
    # refused/failed/таймаут — новый процесс либо не читал handoff вовсе
    # (refused до шага 2 протокола), либо чтение уже случилось раньше (и
    # discard — безобидный no-op); в любом случае старому процессу нечего с
    # ним больше делать.
    _elevation.discard_handoff(handoff)

    if status == "refused":
        state = {
            "status": "refused",
            "message": (outcome or {}).get("message") or "Перезапуск отклонён другой учётной записью.",
            "at": (outcome or {}).get("at", time.time()),
        }
    elif status == "failed":
        state = {
            "status": "failed",
            "message": (outcome or {}).get("message") or "Перезапуск не удался.",
            "at": (outcome or {}).get("at", time.time()),
        }
    else:
        state = {
            "status": "failed",
            "message": (
                "Новый процесс диспетчера не ответил — возможно, окно Windows осталось без ответа."
            ),
            "at": time.time(),
        }
    with server.restart_lock:
        server.restart_state = state


def _schedule_shutdown(server, *, delay: float = _SHUTDOWN_DELAY_SEC) -> threading.Thread:
    """
    Планирует остановку хаба в ОТДЕЛЬНОМ потоке.

    Отдельный поток обязателен: ``shutdown()`` ждёт выхода из цикла
    ``serve_forever``, а вызванный из потока-обработчика запроса он бы ждал
    сам себя (взаимная блокировка).
    """

    def _run() -> None:
        time.sleep(delay)
        server.shutdown()

    thread = threading.Thread(target=_run, name="standkit-hub-shutdown", daemon=True)
    thread.start()
    return thread


# Как часто опрашивать файл-запрос остановки. Раз в ~0.5с —
# достаточно быстро (перехват не должен ощутимо тормозить перезапуск), но не
# нагружает диск/CPU фонового потока.
_STOP_REQUEST_POLL_INTERVAL_SEC = 0.5

# Старше скольких секунд файл-запрос остановки игнорируется как протухший
# (M7) — с запасом покрывает stop_request_timeout (по умолчанию 5с в
# standkit_hub.instance) плюс сетевые/дисковые задержки, но не настолько
# большой, чтобы законный медленный запрос отбросить как чужой.
_STOP_REQUEST_MAX_AGE_SEC = 60.0


# Как часто проверять условие простоя. Раз в 15 с: таймер
# считается в МИНУТАХ, поэтому доля минуты на точность срабатывания не влияет,
# а фоновый поток при этом почти ничего не стоит.
_IDLE_CHECK_INTERVAL_SEC = 15.0

# Во сколько раз снапшот поллера может быть старше периода опроса, прежде чем
# перестанет считаться знанием. Три круга — это уже не «тик задержался»,
# а «поллер не отдаёт свежих данных»: зависшая проба, уснувшая машина, забитый
# пул потоков. Решать по такому снапшоту вопрос выхода нельзя: он описывает
# мир, которого могло не стать несколько минут назад.
_SNAPSHOT_STALE_FACTOR = 3.0


class _IdleShutdownWatcher:
    """
    Фоновый поток автовыхода по простою (Д-3/``idle_shutdown_min``).

    ЗАЧЕМ. Диспетчер живёт под ``pythonw.exe`` без окна: закрыв вкладку,
    человек не закрывает процесс — тот держит порт 8770 и мьютекс до
    перезагрузки, а установщик BPMkit потом отказывается работать «диспетчер
    запущен», хотя пользователь давно о нём забыл. Кнопка «Выход» решает это
    для того, кто о ней знает; таймер — для всех остальных.

    УСЛОВИЕ ПРОСТОЯ — конъюнкция, оба слагаемых обязательны:

    1. нет ни одного открытого SSE-клиента (``sse_client_count() == 0``) —
       «дашборд никто не смотрит»;
    2. ни у одного стенда проба ``process`` не вернула ``ProbeState.OK`` —
       «диспетчер сейчас ничем не управляет». Состояния ``running`` в
       ``ProbeState`` НЕТ вовсе (``ok``/``down``/``unknown``/``skipped``), и
       сравнение с этой строкой было тождественно ложным; здесь и
       ниже речь идёт ровно о ``ProbeState.OK`` ПО ФАКТУ ПРОБЫ.

    СТЕНДЫ НА ТРАНСПОРТЕ ``http`` (удалённый стенд без агента) в
    условие НЕ входят и войти не могут: процесса у такой записи нет (проба
    ``process`` возвращает ``SKIPPED``), диспетчер его не запускал и не может
    ни остановить, ни усыновить. Терять при выходе нечего — поэтому реестр
    из одних только http-стендов считается простоем, и диспетчер выйдет по
    таймауту, а сами стенды продолжат работать, как работали до него.

    Почему именно И, а не ИЛИ. Закрытая вкладка при живых стендах — штатная
    работа: стенды подняли через диспетчер и ушли ими пользоваться, выйти
    сейчас значит потерять управление ими (усыновление, ``external``-бейдж).
    Открытая вкладка без стендов — человек смотрит на пустой список, но
    смотрит; закрыть страницу у него под руками нельзя.

    Таймер СБРАСЫВАЕТСЯ при каждой проверке, когда условие не выполняется, —
    отсчёт всегда идёт от последнего момента активности, а не от старта хаба.

    ``--desktop`` (pywebview) — особый случай (решение по дизайну Д-3): там
    вкладки нет вовсе, окно и есть процесс, а SSE-поток может пересоздаваться
    при перерисовке. Признак «никто не смотрит» в этом режиме недостоверен,
    поэтому условие сводится ТОЛЬКО к стендам: пока их нет — считаем простой.
    Закрытие окна в этом режиме и так завершает процесс штатно.

    Настройка перечитывается перед каждой проверкой (как у ``poll_interval_of``):
    правка ``idle_shutdown_min`` в форме настроек применяется без перезапуска, и
    ``0`` останавливает отсчёт немедленно.
    """

    def __init__(self, server: "HubHTTPServer", config_path: Path, *,
                 desktop: bool = False,
                 check_interval: float = _IDLE_CHECK_INTERVAL_SEC,
                 now: "Optional[Callable[[], float]]" = None,
                 wall_now: "Optional[Callable[[], float]]" = None):
        self._server = server
        self._config_path = config_path
        self._desktop = bool(desktop)
        self._check_interval = check_interval
        # Подменяемые часы — чтобы тест проверял 30-минутный таймер, не ожидая
        # 30 минут (и не подменяя time.monotonic глобально, что ломает соседей).
        self._now = now or time.monotonic
        # Возраст снапшота считается по СТЕННЫМ часам, а не по monotonic:
        # ``StatusSnapshot.generated_at`` заполняется ``time.time()``, и мерить
        # его подменяемым таймером таймаута нельзя (тест ускоряет один и
        # тормозит другой).
        self._wall_now = wall_now or time.time
        self._stop_event = threading.Event()
        self._idle_since: Optional[float] = None
        # версия пакета на диске, которую мы УЖЕ читали успешно.
        # Нужна, чтобы отличить «читать было нечего с самого начала» (обычная
        # frozen-сборка: исходника standkit/__init__.py на диске нет) от
        # «файл был, а теперь не читается» — второе означает, что пакет
        # обновляют прямо сейчас, и это рассинхрон, а не «беда при чтении».
        self._version_seen_on_disk: str = ""
        # Троттлинг WARN о протухшем снапшоте: сторож тикает раз в 15 с, и
        # зависший поллер иначе залил бы лог одной и той же строкой.
        self._stale_warned: bool = False
        self._thread = threading.Thread(target=self._run, name="standkit-hub-idle-watch", daemon=True)

    def start(self) -> None:
        # INFO ПРИ СТАРТЕ. До этой строки «сторож не запустился»,
        # «конфиг не прочитан», «таймаут выключен нулём» и «стенды считаются
        # живыми» выглядели в hub.log ОДИНАКОВО — никак: единственная запись
        # сторожа появлялась в момент выхода, то есть ровно тогда, когда
        # выхода и не происходило. Живой прогон VM 20.09 уткнулся
        # именно в это: диспетчер не вышел, и в логе не было НИ СЛОВА о том,
        # почему. Поэтому сторож теперь представляется сам.
        timeout_min = self.idle_timeout_sec() / 60.0
        _log.info(
            "сторож простоя: таймаут %.0f мин (%s), config=%s, desktop=%s, проверка раз в %.0f с",
            timeout_min,
            "включён" if timeout_min > 0 else "ВЫКЛЮЧЕН (idle_shutdown_min=0)",
            self._config_path,
            self._desktop,
            self._check_interval,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)

    # --- предикаты (публичные ради тестов: каждый проверяется отдельно) ---

    def idle_timeout_sec(self) -> float:
        """``idle_shutdown_min`` из конфига в секундах; ``0.0`` — выключено.

        Битый/недоступный конфиг НЕ имеет права уронить фоновый поток и НЕ
        имеет права выключить таймер молча: отдаём дефолт, ровно как
        ``poll_interval_of``."""
        try:
            minutes = normalize_idle_shutdown_min(
                _load_config(self._config_path).idle_shutdown_min)
        except (OSError, TypeError, ValueError):
            minutes = normalize_idle_shutdown_min(HubConfig().idle_shutdown_min)
        return float(minutes) * 60.0

    def has_running_stands(self) -> bool:
        """Есть ли хоть один ЖИВОЙ стенд — или повод считать, что он есть.

        Берём ГОТОВЫЙ снапшот фонового поллера и НЕ опрашиваем стенды сами:
        своя проба из этого потока стоила бы столько же, сколько тик поллера,
        и удваивала бы сетевую нагрузку ради вопроса, ответ на который уже
        собран рядом.

        НЕЗНАНИЕ = ОСТАЁМСЯ. Ошибочно оставшийся процесс человек закроет
        кнопкой; ошибочно закрывшийся уносит с собой управление живыми
        стендами. Поэтому ``True`` («стенды есть», то есть НЕ выходим)
        отвечается во ВСЕХ случаях, когда ответ неизвестен:

        * поллера нет или он ещё не отдал первый снапшот;
        * снапшот пришёл с ``error`` — это снапшот-ОТКАЗ ``_safe_build``
          (``stands=[]``, ``probed=False``), то есть «опрос не состоялся», а
          вовсе не «стендов нет». Ровно это и произошло 18.09.2026 20:56: пустой список из отказа был прочитан как простой, и хаб
          вышел при трёх живых стендах;
        * ``probed=False`` — слепок реестра БЕЗ единой пробы: состояния в нём
          заглушечные (``pending``), решать по ним вопрос выхода нельзя;
        * снапшот СТАРШЕ ``_SNAPSHOT_STALE_FACTOR`` периодов опроса:
          зависшая проба, уснувшая и проснувшаяся машина, забитый пул потоков
          — во всех этих случаях поллер продолжает отдавать последний
          успешный снапшот, и тот тем увереннее врёт, чем он старше. Пустой
          список трёхминутной давности — это «мы не знаем, что там сейчас», а
          не «стендов нет»; рецидив 18.09 отличался от этого только
          источником пустого списка;
        * запись стенда не разобралась (мусор вместо словаря).

        ЖИВОЙ — ЭТО ``ProbeState.OK`` ПО ФАКТУ ПРОБЫ, а не «запущен нами». Проба ``process`` смотрит на порт/pid, поэтому усыновлённый
        или поднятый мимо диспетчера стенд (``process.external``, см.
        ``_is_external`` и ``standkit.adopt``) для неё такой же живой, как
        свой: родитель мёртв, стенд работает, и потерять управление им ничуть
        не лучше. Прежний код сравнивал состояние со строкой ``"running"``,
        которой в ``ProbeState`` нет вообще (``ok``/``down``/``unknown``/
        ``skipped``) — предикат был тождественно ложным на любом реальном
        снапшоте, а тесты этого не ловили, подставляя выдуманное значение.
        """
        poller = getattr(self._server, "status_poller", None)
        if poller is None:
            return True
        snapshot = poller.snapshot()
        if snapshot is None:
            return True
        # Снапшот, которому нельзя верить, — это незнание, а не пустота.
        if getattr(snapshot, "error", None):
            return True
        if not getattr(snapshot, "probed", False):
            return True
        if self.snapshot_is_stale(snapshot):
            return True
        self._stale_warned = False
        for stand in getattr(snapshot, "stands", []) or []:
            if not isinstance(stand, dict):
                return True
            process = stand.get("process")
            if not isinstance(process, dict):
                return True
            if process.get("state") == ProbeState.OK.value:
                return True
        return False

    def snapshot_is_stale(self, snapshot) -> bool:
        """Снапшот старше ``_SNAPSHOT_STALE_FACTOR`` периодов опроса.

        Порог считается ОТ ТЕКУЩЕЙ настройки ``refresh_interval_sec``, а не от
        константы: у человека, поставившего опрос раз в минуту, трёхминутный
        снапшот — норма, а у дефолтных 10 с — уже авария.

        ``generated_at`` без значения (``0``/мусор) — тоже «не знаем, когда
        собран», то есть протухший: датировать снапшот задним числом дешевле,
        чем объяснять потом, почему диспетчер ушёл.

        Протухание пишется в лог ОДИН раз на серию (``_stale_warned``): сторож
        тикает раз в 15 с, и зависший поллер иначе превратил бы hub.log в одну
        бесконечную строку.
        """
        try:
            interval = float(poll_interval_of(self._config_path))
        except (OSError, TypeError, ValueError):
            interval = float(HubConfig().refresh_interval_sec)
        limit = max(1.0, interval) * _SNAPSHOT_STALE_FACTOR
        generated_at = getattr(snapshot, "generated_at", 0.0) or 0.0
        try:
            age = float(self._wall_now()) - float(generated_at)
        except (TypeError, ValueError):
            age = limit + 1.0
        if age < limit:
            return False
        if not self._stale_warned:
            self._stale_warned = True
            _log.warning(
                "снапшот стендов протух: возраст %.0f с при пороге %.0f с "
                "(%.0f × refresh_interval=%.0f с) — считаем, что о стендах НИЧЕГО не известно, "
                "и остаёмся (автовыход по простою отложен)",
                age, limit, _SNAPSHOT_STALE_FACTOR, interval,
            )
        return True

    def version_desynced(self) -> bool:
        """Заменили ли файлы пакета под живым процессом.

        ``pip install`` поверх работающего диспетчера оставляет на диске новый
        код, а в памяти — старый. Владелец сделал ровно это за два часа до
        инцидента 18.09. Детект у хаба уже был (страница сверяет версию с
        диска с ``/api/version`` из памяти и показывает плашку «перезапустите»),
        но АВТОВЫХОД про рассинхрон не знал и выходил как обычно — унося с
        собой стенды, которыми больше некому управлять.

        Решение владельца 19.09 — НЕ ВЫХОДИТЬ. Перезапускать себя самостоятельно
        хаб здесь не пытается: ``/api/hub/restart`` существует и вызывается
        ЧЕЛОВЕКОМ с открытой страницы, а молчаливый самоперезапуск фонового
        процесса — это ровно тот класс действий, из-за которого разбирают
        инциденты вроде этого.

        Любая беда при чтении версии — ``False`` (тихий фолбэк, как и у самой
        сверки §4): «не смогли прочитать» не повод ни объявлять
        рассинхрон, ни запрещать автовыход навсегда.

        ОДНО ИСКЛЮЧЕНИЕ: версия, которую мы УЖЕ читали успешно, а
        сейчас прочитать не можем, — это НЕ «не смогли», а окно замены пакета.
        ``pip install`` снимает ``standkit/__init__.py`` и кладёт новый не
        атомарно; попасть тиком сторожа ровно в это окно — вопрос времени, а
        цена ошибки прежняя: выход с живыми стендами посреди обновления.
        Поэтому исчезнувший файл после прочитанного считается рассинхроном.
        Никогда не читавшаяся версия (frozen-сборка: исходника пакета на диске
        нет вовсе) остаётся ``False`` — иначе exe-поставка запретила бы себе
        автовыход навсегда.
        """
        try:
            on_disk = (self._version_on_disk() or "").strip()
            in_memory = (self._version_in_memory() or "").strip()
        except Exception:  # noqa: BLE001 - сверка версий не роняет сторожа
            return False
        if not in_memory:
            return False
        if not on_disk:
            return bool(self._version_seen_on_disk)
        self._version_seen_on_disk = on_disk
        return on_disk != in_memory

    @staticmethod
    def _version_on_disk() -> str:
        """Версия пакета ПО ФАЙЛАМ НА ДИСКЕ (подменяется в тестах)."""
        return on_disk_standkit_version("")

    @staticmethod
    def _version_in_memory() -> str:
        """Версия пакета, загруженная в этот процесс (подменяется в тестах)."""
        return _standkit_version

    def is_idle(self) -> bool:
        """Выполнено ли условие простоя ПРЯМО СЕЙЧАС (без учёта таймера)."""
        if self.has_running_stands():
            return False
        if self.version_desynced():
            # Файлы пакета заменили под живым процессом: выйти сейчас значит
            # унести стенды ради обновления, которое человек всё равно обязан
            # завершить сам перезапуском.
            return False
        if self._desktop:
            # См. docstring класса: в режиме окна признак «никто не смотрит»
            # недостоверен, условие сводится к стендам.
            return True
        return self._server.sse_client_count() == 0

    # --- сам цикл ---

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - фоновый поток не имеет права упасть молча и навсегда
                self._idle_since = None
            self._stop_event.wait(self._check_interval)

    def _debug_tick(self, timeout: float, idle: "Optional[bool]", waited: float) -> None:
        """DEBUG-строка одного тика решения.

        Сторож принимает самое громкое решение диспетчера — завершение
        процесса, — и до 20.09.2026 объяснял его ровно один раз: в момент
        выхода. Когда выхода НЕ происходило (живой прогон VM 20.09), в
        hub.log не оставалось ничего, и «сторож не запустился», «конфиг не
        прочитан», «стенды считаются живыми» и «дашборд открыт в браузере»
        были неразличимы. Уровень DEBUG, а не INFO: раз в 15 с круглые сутки —
        это лог ради лога, пока никто не разбирает инцидент; включается
        настройкой уровня, см. ``hub_logging.setup_logging``.
        """
        if not _log.isEnabledFor(logging.DEBUG):
            # Факты для строки собираются не бесплатно (снапшот, три
            # предиката): при выключенном DEBUG тик обязан стоить столько же,
            # сколько стоил раньше.
            return
        snapshot = None
        poller = getattr(self._server, "status_poller", None)
        if poller is not None:
            try:
                snapshot = poller.snapshot()
            except Exception:  # noqa: BLE001 - диагностика не роняет сторожа
                snapshot = None
        generated_at = getattr(snapshot, "generated_at", 0.0) or 0.0
        try:
            age = round(float(self._wall_now()) - float(generated_at), 1) if generated_at else None
        except (TypeError, ValueError):
            age = None
        _log.debug(
            "тик сторожа простоя: таймаут=%.0f с idle=%s накоплено=%.0f с "
            "sse_client_count=%s has_running_stands=%s version_desynced=%s desktop=%s "
            "snapshot_probed=%s snapshot_error=%s snapshot_stands=%s snapshot_age_sec=%s",
            timeout, idle, waited,
            self._server.sse_client_count(),
            self.has_running_stands(),
            self.version_desynced(),
            self._desktop,
            getattr(snapshot, "probed", None),
            getattr(snapshot, "error", None),
            len(getattr(snapshot, "stands", []) or []) if snapshot is not None else None,
            age,
        )

    def _tick(self) -> None:
        timeout = self.idle_timeout_sec()
        if timeout <= 0.0:
            self._idle_since = None  # выключено — забываем накопленный отсчёт
            self._debug_tick(timeout, None, 0.0)
            return
        idle = self.is_idle()
        moment = self._now()
        waited = 0.0 if (not idle or self._idle_since is None) else moment - self._idle_since
        self._debug_tick(timeout, idle, waited)
        if not idle:
            self._idle_since = None
            return
        if self._idle_since is None:
            self._idle_since = moment
            return
        if moment - self._idle_since < timeout:
            return
        self._idle_since = None
        # В ЛОГ, А НЕ В stderr, и ФАКТАМИ, а не выводом. Под
        # pythonw.exe stderr не подключён никуда, поэтому прежний print делал
        # самое громкое решение диспетчера — завершение процесса — ровно тем
        # событием, о котором назавтра нельзя узнать ничего. Разбор инцидента
        # начинается с вопроса «сколько было клиентов и что показывал
        # снапшот», поэтому здесь записываются ответы именно на него.
        snapshot = None
        poller = getattr(self._server, "status_poller", None)
        if poller is not None:
            try:
                snapshot = poller.snapshot()
            except Exception:  # noqa: BLE001 - диагностика не роняет сторожа
                snapshot = None
        _log.info(
            "автовыход по простою: простой дольше %.0f мин — диспетчер завершается "
            "(запущенные стенды продолжат работать). Факты решения: "
            "sse_client_count=%s has_running_stands=%s desktop=%s "
            "snapshot_probed=%s snapshot_error=%s snapshot_stands=%s",
            timeout / 60.0,
            self._server.sse_client_count(),
            self.has_running_stands(),
            self._desktop,
            getattr(snapshot, "probed", None),
            getattr(snapshot, "error", None),
            len(getattr(snapshot, "stands", []) or []) if snapshot is not None else None,
        )
        self._server.request_self_shutdown()


def _process_name(pid) -> str:
    """Имя процесса по pid, best-effort. Пустая строка — не определили.

    Диагностика, и только: любой отказ (нет такого процесса, нет прав, нет
    `tasklist`, экзотическая платформа) — пустая строка, НИКОГДА исключение.
    Уронить перехват стоп-запроса из-за того, что не удалось назвать
    инициатора, было бы обменом работающей функции на подпись к ней.
    """
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    try:
        if os.name == "nt":
            proc = _platform.run_console(
                ["tasklist", "/FI", f"PID eq {value}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5)
            return _parse_tasklist_csv(proc.stdout or "", value)
        return Path(f"/proc/{value}/comm").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 - см. докстринг: диагностика не роняет перехват
        return ""


def _requester_label(request: dict) -> str:
    """«Кто просил» для строки лога перехвата.

    ЧТО БЫЛО. Читатель спрашивал у запроса поля ``by``/``source``, которых
    писатель (`instance.write_stop_request`) не кладёт НИКОГДА: он пишет
    ``requester_pid``. В логе поэтому стояло «инициатор=не указан» при ЛЮБОМ
    перехвате — разобрать, кто погасил диспетчер (мастер установщика,
    `hub-stop`, перехват порта другим экземпляром, чужой процесс), было нечем,
    хотя нужное число лежало в том же файле.

    Имя процесса рядом с pid обязательно: к моменту разбора инцидента
    инициатор давно мёртв, и голое число в логе не отвечает ни на один вопрос.
    Имя не определилось — печатается один pid, а не «не указан»: это разные
    факты.
    """
    pid = request.get("requester_pid")
    if pid in (None, ""):
        return "не указан"
    name = _process_name(pid)
    return f"pid={pid} ({name})" if name else f"pid={pid}"


class _StopRequestWatcher:
    """
    Фоновый поток, слушающий файл-запрос остановки (``standkit_hub.instance``).

    ЗАЧЕМ. Перехват порта раньше убивал процесс диспетчера напрямую
    (``taskkill``/``SIGKILL``) — а вместе с ним ``/T`` (дерево процессов) у
    Windows гасил и ВСЕ дочерние процессы: живые kestrel-стенды и локальный
    агент — ПРЯМЫЕ дети хаба (``standkit.platform.spawn_hidden``). Теперь
    перехватывающий процесс сперва просит СТАРЫЙ хаб остановиться штатно
    (файл ``standkit-hub-stop-request.json`` с ``target_pid``), и только если
    тот не отреагировал за разумное время — эскалирует до жёсткого
    убийства, но БЕЗ дерева (``platform.stop(..., tree=False)``).

    Этот наблюдатель — сторона ПОЛУЧАТЕЛЯ запроса: увидев файл с
    ``target_pid == os.getpid()``, удаляет его и запускает завершение —
    ``server.on_stop_request()``, если задан (desktop-режим
    подставляет туда закрытие окон pywebview ПЛЮС ``shutdown()`` — одного
    ``shutdown()`` недостаточно, ``webview.start()`` в главном потоке
    продолжал бы блокировать процесс), иначе прежний путь —
    ``_schedule_shutdown`` (сервер закрывает СВОЙ сокет и выходит из
    ``serve_forever``, дети остаются жить: их усыновляет init/system, либо
    они просто продолжают слушать свой порт).

    ``at`` СТАРШЕ ``_STOP_REQUEST_MAX_AGE_SEC`` (M7) — запрос игнорируется и
    удаляется, а не исполняется: файл, залежавшийся дольше разумного (напр.
    переиспользованный pid унаследовал файл-запрос от давно закончившегося
    перехвата, адресованный СЛУЧАЙНО тому же числу) не должен гасить только
    что запущенный, ни в чём не виноватый процесс.
    """

    def __init__(self, server: "HubHTTPServer", run_dir: Path, *, poll_interval: float = _STOP_REQUEST_POLL_INTERVAL_SEC):
        self._server = server
        self._path = _instance.stop_request_path(run_dir)
        self._poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="standkit-hub-stop-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        # join с таймаутом — уборка (server_close) не должна зависнуть,
        # если поток почему-то не просыпается вовремя; поток daemon=True в
        # любом случае не помешает процессу завершиться.
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            request = _instance.read_stop_request(self._path)
            if request is not None and request.get("target_pid") == os.getpid():
                age = time.time() - float(request.get("at") or 0.0)
                _instance.discard_stop_request(self._path)
                if age > _STOP_REQUEST_MAX_AGE_SEC:
                    # Протухший запрос — след чужого завершившегося перехвата
                    # (см. докстринг класса). Он не причина выхода, но в логе
                    # обязан остаться: иначе «почему диспетчер не закрылся по
                    # запросу установщика» тоже становится неразбираемым.
                    _log.warning(
                        "стоп-запрос проигнорирован: он старше %.0f с (возраст %.0f с), "
                        "запросивший процесс уже не ждёт ответа",
                        _STOP_REQUEST_MAX_AGE_SEC, age)
                    self._stop_event.wait(self._poll_interval)
                    continue
                _log.info(
                    "получен стоп-запрос (возраст %.1f с, инициатор=%s) — завершаемся",
                    age, _requester_label(request))
                self._trigger_stop()
                return
            self._stop_event.wait(self._poll_interval)

    def _trigger_stop(self) -> None:
        # M7: не дёргать shutdown() ДО того, как serve_forever реально
        # начал работать — иначе BaseServer.shutdown() ждёт Event, который
        # выставляется только по ЗАВЕРШЕНИИ serve_forever, а сам
        # serve_forever, увидев shutdown_request=True ДО первой итерации,
        # выходит почти мгновенно, так и не начав обслуживать запросы.
        # Ждём ограниченно — если serve_forever так и не стартовал (процесс
        # падает раньше), лучше дёрнуть shutdown() всё равно, чем зависнуть.
        started = getattr(self._server, "_serve_forever_started", None)
        if started is not None:
            started.wait(timeout=5.0)
        callback = getattr(self._server, "on_stop_request", None)
        if callback is not None:
            try:
                callback()
                return
            except Exception:
                pass  # упавший колбэк не должен оставить процесс висящим без shutdown()
        _schedule_shutdown(self._server, delay=0.0)


def poll_interval_of(config_path: Path) -> float:
    """
    Желаемый период фонового опроса в секундах — ``refresh_interval_sec`` из
    конфига хаба.

    Читается ПЕРЕД каждым ожиданием поллера (см. ``StatusPoller``), поэтому
    правка настройки применяется без перезапуска хаба. Нижняя граница —
    забота поллера (``MIN_POLL_INTERVAL_SEC``), здесь её не дублируем.
    Битый/недоступный конфиг не имеет права уронить фоновый поток: в этом
    случае отдаём дефолт.
    """
    try:
        return float(_load_config(config_path).refresh_interval_sec)
    except (OSError, TypeError, ValueError):
        return float(HubConfig().refresh_interval_sec)


class HubHTTPServer(ThreadingHTTPServer):
    """
    ``ThreadingHTTPServer`` + фоновый опрос стендов + канал обновлений издателя.

    Поллер живёт ровно столько же, сколько сам сервер: стартует после
    успешного bind (если бы bind упал, лишний поток вообще не создавался бы) и
    останавливается в ``server_close()``. Обработчики достают его через
    ``self.server.status_poller`` (см. ``Handler._poller``) — атрибут может
    быть ``None``, если сервер подняли с ``poll=False``.

    Планировщик канала (``companion_runner``) поднимается там же и по тем же
    правилам, но при ДВУХ дополнительных условиях: установлена редакция с
    каналом (пакет ``standkit_companion``) и включён главный рубильник
    ``companion.enabled``. Выключенный настройкой канал не поднимает поток
    вовсе — «выключен» обязано означать «ничего не тикает», а не «тикает, но
    молчит»; статус в этом случае отдаётся снимком с диска
    (``runner.status_snapshot``).
    """

    daemon_threads = True

    def __init__(self, server_address, handler_cls, *, config_path: Path, poll: bool = True,
                 desktop: bool = False):
        super().__init__(server_address, handler_cls)
        self.config_path = config_path
        self.status_poller: Optional[StatusPoller] = None
        # Д-3/. Счётчик открытых SSE-потоков — признак «дашборд смотрят»
        # для автовыхода по простою (см. _IdleShutdownWatcher). Под Lock'ом, а
        # не просто int: ThreadingHTTPServer ведёт КАЖДОЕ соединение в своём
        # потоке, и += над обычным int здесь не атомарен.
        self._sse_lock = threading.Lock()
        self._sse_clients = 0
        # Путь файла состояния экземпляра (standkit_hub.instance): штатный выход
        # обязан подчистить его ДО завершения, иначе следующий запуск увидит
        # «диспетчер уже работает» с pid'ом мёртвого процесса. Подставляется
        # из __main__ после write_state; None — состояние не ведётся (тесты).
        self.instance_state_file: Optional[Path] = None
        # Запрошен ли штатный выход (Д-3): POST /api/hub/shutdown и автовыход по
        # простою идут ОДНИМ путём (request_self_shutdown) и не должны
        # сработать дважды — второй shutdown() по уже закрытому серверу.
        self._self_shutdown_lock = threading.Lock()
        self.self_shutdown_requested = False
        # Состояние перезапуска "с правами администратора" —
        # общее для всех потоков-обработчиков ОДНОГО сервера, поэтому под
        # своим Lock'ом, а не полем Handler'а (Handler создаётся на каждый
        # запрос заново). None — перезапуск не запрашивался (или прошлый уже
        # завершился успехом и хаб всё равно скоро остановится).
        self.restart_lock = threading.Lock()
        self.restart_state: Optional[dict] = None
        # Слепки одноразовых операций с правами над стендом IIS:
        # op_id -> started_at (монотонное время запуска runas). Нужно только
        # чтобы отличить "ещё идёт" от "протухло, ответа от Windows не будет"
        # в GET /api/hub/elevated-op/<id> — сам результат лежит в файле.
        self.elevated_op_lock = threading.Lock()
        self.elevated_ops: dict = {}
        # Имена стендов с АКТИВНОЙ одноразовой операцией — одна
        # операция на стенд одновременно, повторный POST для того же стенда
        # получает понятный 409, а не второе окно UAC.
        self.elevated_op_stands: set = set()
        # Колбэк на стоп-запрос — по умолчанию None, тогда
        # _StopRequestWatcher планирует обычный `_schedule_shutdown` (закрыть
        # сокет, выйти из serve_forever). Desktop-режим (pywebview) переопределяет
        # его в __main__._serve_inner: одного `shutdown()` там недостаточно —
        # `webview.start()` в главном потоке продолжал бы блокировать процесс
        # даже после закрытия HTTP-сокета, колбэк обязан ЕЩЁ и закрыть окна.
        self.on_stop_request: Optional[Callable[[], None]] = None
        # Флаг «serve_forever реально стартовал» — защита от
        # вызова shutdown() ДО входа в цикл обслуживания: BaseServer.shutdown()
        # ждёт internal Event, который serve_forever выставляет только по
        # ЗАВЕРШЕНИИ цикла — если стоп-запрос (маловероятно, но теоретически:
        # переиспользованный pid с оставшимся файлом-запросом от прошлого
        # процесса) подоспел раньше самого первого входа в serve_forever,
        # наблюдатель ждёт этот флаг, а не бросается в shutdown() немедленно.
        self._serve_forever_started = threading.Event()
        # Наблюдатель за файлом-запросом остановки — см.
        # _StopRequestWatcher. Работает ВСЕГДА (не только при poll=True):
        # именно он гасит хаб штатно при перехвате порта, независимо от того,
        # поднят ли фоновый опрос стендов.
        try:
            run_dir = HubConfig.load(config_path).resolve_run_dir()
        except Exception:  # noqa: BLE001 - битый конфиг не должен ронять bind
            run_dir = None
        self._stop_request_watcher: Optional[_StopRequestWatcher] = None
        if run_dir is not None:
            self._stop_request_watcher = _StopRequestWatcher(self, run_dir)
            self._stop_request_watcher.start()
        # Канал обновлений: атрибуты существуют ВСЕГДА, включая свободную
        # редакцию, — обработчики читают их через getattr и не обязаны знать,
        # какая редакция установлена.
        self.companion_runner = None
        self.companion_error = ""
        # Канал поднимается ДО поллера намеренно. Он читает конфиг и файл
        # состояния, то есть занимает несколько миллисекунд, — и делай он это
        # ПОСЛЕ старта поллера, эти миллисекунды растянули бы промежуток между
        # первым фоновым опросом и первым запросом клиента. Промежуток не
        # безобидный: ``_api_stands`` отдаёт готовый снапшот поллера, как только
        # тот появился, и «свежесть» ответа сразу после старта зависела бы от
        # того, сколько работы успело набежать между ними.
        if companion_available():
            try:
                enabled = bool(HubConfig.load(config_path).companion.enabled)
            except Exception as exc:  # noqa: BLE001 - битый конфиг не роняет хаб
                enabled = False
                self.companion_error = f"настройки канала не прочитаны: {exc}"
            if enabled:
                # Отказ старта канала НЕ роняет сервер: хаб — про управление
                # стендами, и они обязаны работать, даже если канал обновлений
                # не поднялся. Причина оседает в состоянии сервера и уходит в
                # статус вкладки «Обновления», а не в трейсбек при запуске.
                self.companion_runner, error = build_companion_runner(config_path)
                if error:
                    self.companion_error = error
        if poll:
            self.status_poller = StatusPoller(
                build=lambda: build_snapshot(config_path, probe=True),
                interval=lambda: poll_interval_of(config_path),
            )
            self.status_poller.start()
        # Автовыход по простою поднимается ПОСЛЕ поллера: он
        # читает именно его снапшот (см. _IdleShutdownWatcher.has_running_stands),
        # и до старта поллера отвечал бы «стенды есть» на пустом месте.
        # Поток создаётся всегда — сам таймер включается/выключается настройкой
        # idle_shutdown_min, которую он перечитывает перед каждой проверкой;
        # так правка в форме применяется без перезапуска хаба.
        self.idle_watcher: Optional[_IdleShutdownWatcher] = _IdleShutdownWatcher(
            self, config_path, desktop=desktop)
        self.idle_watcher.start()

    # --- Д-3/учёт SSE-клиентов и штатный выход ---

    def sse_client_opened(self) -> None:
        with self._sse_lock:
            self._sse_clients += 1

    def sse_client_closed(self) -> None:
        with self._sse_lock:
            # max(0, ...) — защита от рассинхрона (двойной finally при
            # экзотическом обрыве): отрицательный счётчик навсегда убедил бы
            # сторожа простоя, что клиентов «меньше нуля», то есть нет.
            self._sse_clients = max(0, self._sse_clients - 1)

    def sse_client_count(self) -> int:
        with self._sse_lock:
            return self._sse_clients

    def request_self_shutdown(self) -> bool:
        """
        Штатный выход диспетчера (Д-3): и кнопка «Выход»
        (``POST /api/hub/shutdown``), и автовыход по простою идут сюда.

        Порядок шагов не произволен:

        1. ``release_hub_mutex()`` — СРАЗУ, до всякой уборки. Именно ради
           мьютекса чаще всего и нажимают «Выход» (установщик BPMkit иначе
           отказывается работать), а уборка ниже занимает заметное время.
        2. ``clear_state`` — файл состояния экземпляра убирается ДО завершения,
           иначе следующий запуск увидит «диспетчер уже работает» с pid'ом
           мёртвого процесса и откажется подниматься. ``pid=os.getpid()`` —
           защита от гонки: если наш порт УЖЕ перехватил новый экземпляр
           (перезапуск с правами), файл состояния теперь его, и трогать его
           нельзя.
        3. ``on_stop_request``/``_schedule_shutdown`` — ровно тот же путь
           завершения, что у перехвата порта: в desktop-режиме
           одного ``shutdown()`` мало, надо ещё закрыть окна pywebview.

        ДЕТЕЙ НЕ ТРОГАЕМ вовсе: запущенные через диспетчер стенды (kestrel) и
        локальный агент — прямые потомки этого процесса, и они обязаны пережить
        его выход. Их усыновит init/system, они продолжат слушать свои порты.
        Это и обещано пользователю в подтверждении кнопки «Выход».

        Возвращает False, если выход уже был запрошен раньше (повторный вызов
        ничего не делает — второй ``shutdown()`` по закрытому серверу).
        """
        with self._self_shutdown_lock:
            if self.self_shutdown_requested:
                return False
            self.self_shutdown_requested = True

        # Единственная точка выхода — единственное место, где о нём можно
        # написать. Сюда приходят и кнопка «Выход», и автовыход по
        # простою, и стоп-запрос установщика: в логе они различаются тем, что
        # вызывающий записал ДО этого вызова.
        _log.info("запрошен штатный выход диспетчера (pid=%s)", os.getpid())

        try:
            release_hub_mutex()
        except Exception:  # noqa: BLE001 - мьютекс не имеет права помешать выходу
            pass

        state_file = getattr(self, "instance_state_file", None)
        if state_file is not None:
            try:
                _instance.clear_state(state_file, pid=os.getpid())
            except Exception:  # noqa: BLE001 - то же: уборка не блокирует выход
                pass

        callback = getattr(self, "on_stop_request", None)
        if callback is not None:
            try:
                callback()
                return True
            except Exception:  # noqa: BLE001
                pass  # упавший колбэк не должен оставить процесс висящим
        _schedule_shutdown(self, delay=_SHUTDOWN_DELAY_SEC)
        return True

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        # M7: выставляем ФЛАГ первым делом, до того, как реально
        # войти в цикл `socketserver.BaseServer.serve_forever` — см.
        # `_serve_forever_started` в `__init__` и `_StopRequestWatcher`.
        self._serve_forever_started.set()
        super().serve_forever(poll_interval)

    def server_close(self) -> None:
        # Сначала гасим фоновые потоки, потом закрываем сокет: иначе поллер мог
        # бы продолжать пробы, а канал — тик уже после «остановки» хаба. Для
        # канала это к тому же испорченные соседние тесты: забытый поток
        # продолжает дёргать модульные функции, которые следующий тест
        # подменяет через monkeypatch (ровно та история, что у поллера).
        watcher = getattr(self, "_stop_request_watcher", None)
        if watcher is not None:
            watcher.stop()
            self._stop_request_watcher = None
        idle = getattr(self, "idle_watcher", None)
        if idle is not None:
            idle.stop()
            self.idle_watcher = None
        poller = getattr(self, "status_poller", None)
        if poller is not None:
            poller.stop()
            self.status_poller = None
        companion = getattr(self, "companion_runner", None)
        if companion is not None:
            try:
                companion.stop()
            except Exception:  # noqa: BLE001 - уборка не имеет права упасть
                pass
            self.companion_runner = None
        super().server_close()


def create_hub_server(
    host: str,
    port: int,
    *,
    config_path: Path,
    session_token: str,
    web_dir: Optional[Path] = None,
    insecure: bool = False,
    poll: bool = True,
    desktop_mode: bool = False,
) -> HubHTTPServer:
    """
    Биндит и возвращает готовый ``HubHTTPServer`` (БЕЗ ``serve_forever``)
    — вынесено отдельно от блокирующего запуска, чтобы вызывающая сторона
    (``standkit_hub.__main__``) могла узнать реальный порт (важно при
    ``port=0`` — эфемерный порт) ДО того, как открыть браузер, и чтобы тесты
    могли поднимать сервер в отдельном потоке без дублирования bind-логики.

    Fail-closed bind-проверка (см. standkit_hub.security.validate_bind_security)
    выполняется ДО открытия сокета — как и у headless-агента.

    ``poll=False`` поднимает сервер БЕЗ фонового опроса — тогда ``GET
    /api/stands`` честно опрашивает стенды синхронно (прежнее поведение), а
    ``GET /api/events`` отвечает 503.
    """
    _security.validate_bind_security(host, tls_enabled=False, insecure=insecure)
    handler_cls = make_handler(
        config_path=config_path,
        session_token=session_token,
        web_dir=web_dir,
        desktop_mode=desktop_mode,
        insecure_mode=insecure,
    )
    return HubHTTPServer((host, port), handler_cls, config_path=config_path, poll=poll,
                         desktop=desktop_mode)


# Коды ошибок bind'а, которые означают «порт занят/недоступен» и оправдывают
# откат на эфемерный порт. EACCES — Windows отдаёт его, когда порт попал в
# исключённый диапазон (netsh interface portproxy, Hyper-V) — для пользователя
# это ровно то же «порт занять нельзя».
_PORT_BUSY_ERRNOS = frozenset({errno.EADDRINUSE, errno.EACCES})


def probe_hub_instance(host: str, port: int, *, timeout: float = 1.5) -> Optional[str]:
    """
    Отвечает ли на ``host:port`` уже работающий standkit-hub?

    Возвращает строку версии из заголовка ``X-Standkit-Hub`` либо ``None``,
    если порт занят чем-то другим (или не отвечает вовремя).

    ЗАЧЕМ. Ярлык на рабочем столе запускает хаб через ``pythonw.exe`` — без
    консоли. Закрытие окна браузера НЕ останавливает процесс (сервер живёт в
    ``serve_forever``, idle-shutdown нет), поэтому повторный клик по ярлыку
    раньше поднимал ВТОРОЙ экземпляр: порт 8770 занят → откат на эфемерный →
    два фоновых поллера дёргают health-пробы и ``subprocess`` бэкендов
    хостинга над одним ``projects.json``, а origin у второго окна другой, то
    есть своя копия localStorage. Сообщение об откате уходило в ``stderr``,
    которого при ``pythonw`` никто не видит.

    Запрос НАМЕРЕННО неаутентифицированный: сессионного токена работающего
    экземпляра у нас нет и быть не может. Поэтому опознание идёт по
    заголовку, который хаб ставит на любой ответ, включая 401 — отдавать
    токен или иную чувствительную информацию в обмен на «постучались с
    loopback» нельзя, это был бы обход аутентификации.

    Сетевые ошибки здесь не исключение, а нормальный ответ «не хаб»: чужой
    сервис может рвать соединение, отвечать мусором или молчать. Любой сбой
    трактуем консервативно — ``None``, то есть «не наш», и вызывающий уходит
    в прежний откат на эфемерный порт.
    """
    import http.client

    conn = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        # HEAD, а не GET: опознавательный заголовок есть и здесь, а тело
        # (index.html целиком) читать незачем.
        conn.request("HEAD", "/")
        resp = conn.getresponse()
        value = resp.getheader(HUB_IDENTITY_HEADER)
        return value or None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class HubAlreadyRunning(RuntimeError):
    """
    На запрошенном порту уже работает standkit-hub.

    Не ошибка в привычном смысле, а сигнал вызывающему (CLI): второй процесс
    поднимать не нужно, надо открыть браузер на уже работающем экземпляре.
    """

    def __init__(self, host: str, port: int, version: Optional[str] = None) -> None:
        self.host = host
        self.port = port
        self.version = version
        super().__init__(f"диспетчер уже работает на {host}:{port}")

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"


def bind_hub_server(
    host: str,
    port: int,
    *,
    config_path: Path,
    session_token: str,
    web_dir: Optional[Path] = None,
    insecure: bool = False,
    poll: bool = True,
    on_fallback: Optional[Callable[[int, OSError], None]] = None,
    single_instance: bool = True,
    desktop_mode: bool = False,
    strict_port: bool = False,
) -> HubHTTPServer:
    """
    ``create_hub_server`` + откат на эфемерный порт, если запрошенный занят.

    ЗАЧЕМ. Хаб слушает ФИКСИРОВАННЫЙ порт (``DEFAULT_HUB_PORT``), потому что
    origin (схема+хост+порт) — ключ браузерного localStorage и HTTP-кэша:
    на эфемерном порту каждый запуск давал новый origin, пустое хранилище и
    холодный кэш статики. Но фиксированный порт можно и не получить (второй
    экземпляр хаба, чужой сервис) — падать из-за этого нельзя, поэтому
    занятый порт — не ошибка, а откат на эфемерный.

    ``on_fallback(requested_port, exc)`` вызывается ПЕРЕД повторным bind'ом,
    чтобы вызывающий (CLI) мог сообщить пользователю причину. Ошибки, не
    связанные с занятостью порта, пробрасываются как есть — «честный отказ».

    ``single_instance=True`` (по умолчанию): перед bind'ом проверяем, не занял
    ли порт НАШ ЖЕ работающий хаб (см. ``probe_hub_instance``) — если да,
    второй экземпляр не поднимается, бросается ``HubAlreadyRunning``, и CLI
    просто открывает браузер на уже работающем. Откат на эфемерный остаётся
    для случая «порт занял чужой сервис»: тогда второй хаб действительно нужен.
    ``single_instance=False`` возвращает прежнее безусловное поведение и
    нужен тестам, которым надо поднять два хаба подряд.

    ``strict_port=True`` — отключает откат на эфемерный порт
    ПОЛНОСТЬЮ: используется процессом, перехватывающим порт у другого
    экземпляра диспетчера (перезапуск с правами администратора, ручной
    перехват). Смысла в перехвате не было бы вовсе, если бы новый процесс,
    не сумев тут же занять именно ЭТОТ порт, тихо укатился на случайный —
    вкладка/URL пользователя завязаны на конкретный порт. Вызывающий сам
    отвечает за повтор (см. ``standkit_hub.__main__._bind_with_retries``):
    здесь — одна попытка, честная ошибка при неудаче.
    """
    # Проверка ДО bind'а, а не в обработчике OSError — и это принципиально.
    # ``ThreadingHTTPServer.allow_reuse_address = 1`` (SO_REUSEADDR), а на
    # Windows SO_REUSEADDR разрешает второму процессу занять УЖЕ слушаемый
    # порт: bind проходит успешно, EADDRINUSE не возникает, и два хаба
    # оказываются на одном 8770 — входящие соединения распределяются между
    # ними непредсказуемо. То есть на Windows отката на эфемерный порт даже не
    # случалось, было тихое раздвоение (обнаружено тестом
    # tests/test_hub_single_instance.py). Единственный переносимый способ
    # узнать правду — постучаться и посмотреть, кто ответит.
    if single_instance and port != 0:
        running = probe_hub_instance(host, port)
        if running is not None:
            raise HubAlreadyRunning(host, port, running)

    try:
        return create_hub_server(
            host,
            port,
            config_path=config_path,
            session_token=session_token,
            web_dir=web_dir,
            insecure=insecure,
            poll=poll,
            desktop_mode=desktop_mode,
        )
    except OSError as exc:
        if strict_port or port == 0 or exc.errno not in _PORT_BUSY_ERRNOS:
            raise
        if on_fallback is not None:
            on_fallback(port, exc)
        return create_hub_server(
            host,
            0,
            config_path=config_path,
            session_token=session_token,
            web_dir=web_dir,
            insecure=insecure,
            poll=poll,
            desktop_mode=desktop_mode,
        )
