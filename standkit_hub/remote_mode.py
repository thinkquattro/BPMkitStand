"""
Удалённый режим BPMkit в диспетчере: запуск и остановка ``BPMkit.exe serve-http``
(``POST /api/remote/start``, ``POST /api/remote/stop``, ``GET /api/remote/status``).

``serve-http`` -- транспорт Streamable HTTP с Bearer-токеном, который сервер BPMkit
поднимает для потребителей, подключающих MCP по адресу (платформа ИИ-агентов BPMSoft 2.0,
облачные агентные платформы, IDE с MCP по URL). Раньше его запускали командой в консоли;
здесь -- кнопка в диспетчере.

Что делает модуль и чего НЕ делает.

* Процесс -- ДОЧЕРНИЙ процесс пользователя (как локальный агент, см.
  ``standkit_hub.agent_control``): ``standkit.platform.spawn_hidden`` (CREATE_NO_WINDOW,
  без консоли), pid в pid-файле ``run_dir`` -- процесс находится и после перезапуска
  диспетчера. Службу Windows модуль не регистрирует (нужны права администратора, ``BPMkit.exe``
  не является службой) -- «поднимать само после перезагрузки хоста» закрывает флаг
  ``remote_autostart`` (старт вместе с диспетчером), а настоящая служба -- отдельный остаток.
* Токен -- ТОЛЬКО ссылка (``remote_token_ref`` -> ``--token-ref``). Значение секрета
  не читается, не печатается, в argv и в ответы API не попадает. Токен читает ``serve-http``
  из хранилища секретов BPMkit (сервис «bpmkit», ``secrets.enc``), а НЕ из хранилища standkit
  (сервис «standkit»): раньше хаб спрашивал «есть ли секрет» у своего хранилища, и круг
  замыкался -- токен, созданный предложенной хабом командой ``setup remote-token``, хаб не видел,
  а токен, заданный кнопкой «Задать…», не видел сервер (приёмка 13.10.2026). Теперь
  наличие проверяет ``BPMkit.exe setup remote-token --status --ref``, а задаёт/создаёт токен
  ``setup remote-token --from-env`` / ``--generate`` (значение уходит переменной окружения
  процесса, не argv). Токен в командной строке ``serve-http`` сам отвергает.
* Сервер, поднятый задачей Планировщика «при входе» (или той же командой в консоли), pid-файла
  диспетчера не имеет. Его находит ``standkit_hub.serve_processes`` по таблице процессов и портов,
  без запуска утилит. Останавливается только процесс с доказанной принадлежностью; на остальных
  диспетчер пишет «не останавливает».
* Живость -- по ``GET /healthz`` (отвечает без авторизации и без секретов): процесс жив,
  но порт не отвечает -- это «запускается» либо «не отвечает», а не «работает».
* Резолв ``BPMkit.exe`` -- ТОТ ЖЕ, что у экрана лицензии и канала обновлений
  (``license_api.find_cli``: ``companion.mcp_cli`` -> ``BPMKIT_CLI`` -> автодетект рядом с
  поставкой -> запуск из исходников): у хаба один путь к MCP, второго поля не заводим.
"""

from __future__ import annotations

import csv
import io
import json
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional

from standkit.platform import (
    ProcessError, is_alive, process_create_time, process_image_path, run_console, run_console_tree,
    spawn_hidden, stop,
)
from standkit.secrets import has_secret as _default_has_secret
from standkit_hub import license_api
from standkit_hub.config import (
    DEFAULT_REMOTE_PATH,
    DEFAULT_REMOTE_TOKEN_REF,
    HubConfig,
)
from standkit_hub.serve_processes import (
    ServeServer, command_of, find_server, port_owners, still_same, system_table,
)

_PID_FILE_NAME = "standkit-hub-remote.json"
_LOG_FILE_NAME = "standkit-hub-remote.log"
#: Команды, которые диспетчер записывал в задачу «при входе»: сервер задачи может работать со
#: старыми настройками после их смены и после удаления задачи.
_TASK_COMMANDS_FILE_NAME = "remote-task-commands.json"
_TASK_COMMANDS_KEEP = 5
#: На сколько время создания процесса может отличаться от записи в pid-файле, секунд.
_CREATED_TOLERANCE_S = 60.0

#: Ответ ``/healthz`` ждём недолго: проба идёт из потока запроса хаба, а опрос статуса
#: частый. Живой локальный сервер отвечает за миллисекунды.
_HEALTH_TIMEOUT_S = 1.5

#: Сколько start() ждёт, пока процесс либо ответит на /healthz, либо умрёт (например,
#: сразу отказал: нет токена, порт занят). Дольше -- UI не должен висеть на кнопке.
_STARTUP_WAIT_S = 6.0
_STARTUP_POLL_S = 0.25
#: Сколько живой процесс без ответа /healthz считается «запускается»: холодный старт
#: ``BPMkit.exe`` на медленной машине -- больше минуты.
_STARTING_WINDOW_S = 120.0
#: Процесс, умерший раньше этого срока после старта, -- отказ запуска, а не штатный конец.
_EARLY_EXIT_S = 300.0
#: Причина последнего отказа запуска: путь pid-файла -> текст (в памяти диспетчера).
_LAST_EXIT: dict = {}

#: Подмножество допустимых значений ``--profile`` для проверки ДО запуска: формат, а не список
#: (список профилей живёт в ``toolsets.PROFILES`` сервера BPMkit, хаб его не импортирует).
_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.:\[\]_-]{1,255}$")

_WILDCARD_HOSTS = ("0.0.0.0", "::", "[::]", "")

#: Имя переменной окружения, через которую значение токена передаётся ``setup remote-token
#: --from-env`` (то же, что ``remote_transport.ENV_TOKEN_VALUE`` сервера BPMkit).
TOKEN_ENV_VAR = "BPMKIT_REMOTE_TOKEN_VALUE"

#: Наличие токена по ответу CLI. «Не удалось узнать» -- отдельный ответ: медленный CLI не
#: значит, что токена нет.
TOKEN_PRESENT = "present"
TOKEN_ABSENT = "absent"
TOKEN_CHECKING = "checking"
TOKEN_UNKNOWN = "unknown"

#: Сколько живёт ответ CLI, секунд от КОНЦА проверки. Запуск ``BPMkit.exe`` на медленной машине
#: идёт до полутора минут, поэтому срок, отсчитанный от начала, истекал бы раньше ответа.
_TOKEN_TTL_S = {TOKEN_PRESENT: 600.0, TOKEN_ABSENT: 60.0, TOKEN_UNKNOWN: 60.0}
#: Сколько запрос статуса ждёт идущую проверку: дольше страница не висит, ответ -- «проверяется».
_TOKEN_STATUS_WAIT_S = 1.5
#: Сколько «Запустить» ждёт проверку. Не дождались -- запускаем: ``serve-http`` проверяет токен
#: сам и без него не стартует.
_START_TOKEN_WAIT_S = 45.0
#: Таймаут самого процесса проверки. Она идёт в фоне и одна на диспетчер, поэтому потолок выше
#: холодного старта ``BPMkit.exe`` под нагрузкой (замер приёмки -- 81 с).
_TOKEN_CLI_TIMEOUT_S = 120.0
#: Таймаут запуска CLI для ЗАПИСИ в хранилище секретов (создать/задать токен). Это разовое
#: действие человека по кнопке: убитый по таймауту процесс мог уже записать токен, поэтому ждём
#: заведомо дольше холодного старта. Страница на это время показывает, что идёт работа.
_TOKEN_WRITE_CLI_TIMEOUT_S = 180.0
#: Тот же срок -- для записи секретов стендов (``standkit_hub.bpmkit_secrets``).
WRITE_CLI_TIMEOUT_S = _TOKEN_WRITE_CLI_TIMEOUT_S
#: Файл-метка «токена нет» в каталоге запуска: переживает перезапуск диспетчера, чтобы
#: автозапуск не гонял холодный ``BPMkit.exe setup remote-token --status`` на каждом старте.
_TOKEN_ABSENT_FILE_NAME = "remote-token-absent.json"
_TOKEN_CACHE: dict = {}
_TOKEN_CACHE_LOCK = threading.Lock()
#: Идущие проверки токена: ключ -> ``_TokenProbe``. Одна на пару «CLI + ссылка», сколько бы
#: вкладок и запросов ни спрашивало.
_TOKEN_PROBES: dict = {}
#: Создание/смена токена -- по одному за раз.
_TOKEN_WRITE_LOCK = threading.Lock()


#: Процесс проверки -- один на диспетчер: новая проверка ждёт конца прошлой, даже если ответ
#: прошлой уже не нужен (токен за это время сменили).
_TOKEN_RUN_LOCK = threading.Lock()


class _TokenProbe:
    """Одна идущая проверка токена; ждать её могут несколько запросов."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.state = TOKEN_UNKNOWN
        #: Когда запущен процесс (``time.monotonic``); ``None`` -- ещё в очереди.
        self.started: Optional[float] = None
        #: Токен записан после начала проверки: её ответ не годится никому.
        self.stale = False


def _drop_token_state_locked() -> None:
    """Забыть ответы и обесценить идущие проверки. Вызывать под ``_TOKEN_CACHE_LOCK``."""
    _TOKEN_CACHE.clear()
    for probe in _TOKEN_PROBES.values():
        probe.stale = True
    _TOKEN_PROBES.clear()


def invalidate_token_cache() -> None:
    """Сбросить кэш статуса токена (после создания/смены токена). Ответ уже идущей проверки
    в кэш не попадёт: он мог быть снят до смены."""
    with _TOKEN_CACHE_LOCK:
        _drop_token_state_locked()


def remember_token_state(cli: list, ref: str, state: Optional[str]) -> None:
    """Запомнить состояние секрета ``ref`` сразу после записи (``None`` -- исход неизвестен,
    спросить заново). Ответ проверки, начатой до записи, обесценивается."""
    key = (tuple(cli), ref)
    with _TOKEN_CACHE_LOCK:
        probe = _TOKEN_PROBES.pop(key, None)
        if probe is not None:
            probe.stale = True
        _TOKEN_CACHE.pop(key, None)
        if state is not None:
            _TOKEN_CACHE[key] = (time.monotonic(), state)


def _token_state_from_cli(rc: int, out: str, ref: str) -> str:
    """Ответ ``setup remote-token --status`` -> состояние токена.

    Код 1 CLI отдаёт и на «токена нет», и на отказ хранилища (в JSON есть ``error``), и на
    собственное падение (JSON нет) -- «нет» только в первом случае."""
    if rc == 0:
        return TOKEN_PRESENT
    if rc == 2:   # старый CLI не знает команду: прежняя проверка по хранилищу standkit
        return TOKEN_PRESENT if _default_has_secret(ref) else TOKEN_ABSENT
    if rc != 1:
        return TOKEN_UNKNOWN
    text = out or ""
    try:
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return TOKEN_UNKNOWN
    return TOKEN_UNKNOWN if isinstance(data, dict) and data.get("error") else TOKEN_ABSENT


def default_cli_runner(argv: list, env: Optional[dict] = None, timeout: float = _TOKEN_CLI_TIMEOUT_S) -> tuple:
    """Запуск CLI BPMkit: ``(rc, stdout, stderr)``; любой сбой запуска -- ``rc=-1``.

    Таймаут выбирает вызывающий: чтение статуса -- ``_TOKEN_CLI_TIMEOUT_S``, запись в хранилище
    секретов -- ``_TOKEN_WRITE_CLI_TIMEOUT_S``. Отказ по таймауту -- ``rc=-1`` с понятным текстом.

    ``run_console_tree``: без мигающего окна, по таймауту умирает всё дерево, stdin -- DEVNULL."""
    import os
    kwargs: dict = dict(capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=timeout)
    if env:
        merged = dict(os.environ)
        merged.update(env)
        kwargs["env"] = merged
    try:
        proc = run_console_tree(list(argv), **kwargs)
    except Exception as exc:  # noqa: BLE001 - один вид отказа наружу
        if isinstance(exc, subprocess.TimeoutExpired):
            return -1, "", (f"BPMkit.exe не ответил за {int(timeout)} с (медленная машина или "
                            "антивирус проверяет запуск).")
        return -1, "", f"{type(exc).__name__}: {exc}"
    rc = proc.returncode if proc.returncode is not None else -1
    return int(rc), proc.stdout or "", proc.stderr or ""


def _cli_error_text(stdout: str, stderr: str) -> str:
    """Человеческий текст отказа из JSON-ответа CLI (поле ``error``) либо хвост stderr."""
    text = (stdout or "").strip()
    try:
        start, end = text.index("{"), text.rindex("}")
        data = json.loads(text[start:end + 1])
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:400]
    except (ValueError, TypeError):
        pass
    tail = (stderr or text or "").strip().splitlines()
    return (tail[-1] if tail else "CLI BPMkit не ответил")[:400]


#: Один замок на процесс диспетчера: контроллер создаётся на КАЖДЫЙ запрос хаба, поэтому
#: замок на экземпляре два одновременных POST не разведёт.
_CONTROL_LOCK = threading.Lock()

#: Подстроки имени образа, по которым процесс считается «нашим»: собранный BPMkit.exe
#: либо python (запуск из исходников).
_IMAGE_MARKERS = ("bpmkit", "python")


class RemoteModeError(Exception):
    """Отказ запуска/остановки удалённого режима (текст пригоден для показа пользователю)."""


@dataclass
class RemoteStartResult:
    pid: int
    log_path: str
    url: str
    healthy: bool


def validate_remote_config(config: HubConfig) -> list[str]:
    """Список понятных проблем настроек ДО спавна (пустой -- можно запускать).

    Не бросает: хаб сам решает, как показать список."""
    problems: list[str] = []
    host = str(config.remote_host or "").strip()
    if not host or not _HOST_RE.match(host):
        problems.append("Адрес удалённого режима (remote_host) не задан или содержит недопустимые символы.")
    port = config.remote_port
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        problems.append("Порт удалённого режима (remote_port) должен быть целым числом от 1 до 65535.")
    profile = str(config.remote_profile or "").strip()
    if not _PROFILE_RE.match(profile):
        problems.append("Профиль (remote_profile) -- латиница, цифры, «_» и «-», например default, cursor, all, auto.")
    ref = str(config.remote_token_ref or "").strip()
    if not ref or not _REF_RE.match(ref):
        problems.append("Не задана ссылка на токен (remote_token_ref).")
    return problems


def build_serve_argv(config: HubConfig, cli_argv: list[str]) -> list[str]:
    """argv запуска: ``<CLI BPMkit> serve-http --host .. --port .. --profile .. --token-ref ..``.

    Чистая функция. Секретов в argv нет -- только ref (сам ``serve-http`` отказывается
    от токена в командной строке)."""
    argv = list(cli_argv) + [
        "serve-http",
        "--host", str(config.remote_host).strip(),
        "--port", str(int(config.remote_port)),
        "--profile", str(config.remote_profile).strip(),
        "--token-ref", str(config.remote_token_ref).strip(),
    ]
    if config.remote_allow_query_token:
        argv.append("--allow-query-token")
    return argv


def _probe_host(host: str) -> str:
    """Адрес, по которому диспетчер сам стучится в /healthz: wildcard -> loopback."""
    host = str(host or "").strip()
    if host in _WILDCARD_HOSTS:
        return "127.0.0.1"
    return host


def _url_host(host: str) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def connection_url(config: HubConfig) -> str:
    """Адрес подключения ``http://<хост>:<порт>/mcp``. Для «все интерфейсы» подставляется
    имя этой машины: wildcard-адрес клиенту ничего не говорит."""
    host = str(config.remote_host or "").strip()
    if host in _WILDCARD_HOSTS:
        try:
            host = socket.gethostname() or "<имя-сервера>"
        except Exception:  # noqa: BLE001
            host = "<имя-сервера>"
    return f"http://{_url_host(host)}:{int(config.remote_port)}{DEFAULT_REMOTE_PATH}"


def default_health_probe(host: str, port: int, *, timeout: float = _HEALTH_TIMEOUT_S) -> Optional[dict]:
    """``GET /healthz`` -> разобранный JSON либо ``None`` (не отвечает / не JSON / не 200).

    Прокси окружения обходим: пробуем локальный/корпоративный адрес напрямую."""
    url = f"http://{_url_host(_probe_host(host))}:{int(port)}/healthz"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:  # noqa: S310 - http, адрес из настроек
            if resp.status != 200:
                return None
            data = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("ok") else None


def default_image_of(pid: int) -> Optional[str]:
    """Имя образа процесса по pid (``BPMkit.exe``) либо ``None``, если узнать не удалось.

    Windows -- WinAPI, запасной путь -- ``tasklist`` через ``run_console`` (без окна);
    Linux -- ``/proc/<pid>/comm``."""
    try:
        if sys.platform == "win32":
            path = process_image_path(int(pid))
            if path:
                return path.replace("/", "\\").rsplit("\\", 1)[-1]
            proc = run_console(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, timeout=10,
                               encoding="utf-8", errors="replace")
            for row in csv.reader(io.StringIO(proc.stdout or "")):
                if len(row) >= 2 and row[1].strip() == str(int(pid)):
                    return row[0].strip()
            return None
        return Path(f"/proc/{int(pid)}/comm").read_text(encoding="utf-8").strip() or None
    except Exception:  # noqa: BLE001 - «не знаю» = None
        return None


class RemoteModeController:
    """Управляет ОДНИМ процессом ``BPMkit.exe serve-http``, запущенным из диспетчера.

    Состояние между запусками диспетчера -- JSON-файл в ``run_dir`` (pid, host, port,
    время старта): процесс, поднятый прошлым экземпляром диспетчера, виден и управляем.
    Живость pid сверяется ещё и по /healthz на сохранённом адресе: pid мог достаться
    постороннему процессу."""

    def __init__(self, config: HubConfig, *,
                 cli_resolver: Optional[Callable[[], Optional[list]]] = None,
                 spawn: Callable = spawn_hidden,
                 alive: Callable[[int], bool] = is_alive,
                 stopper: Callable = stop,
                 probe: Callable[[str, int], Optional[dict]] = default_health_probe,
                 has_secret: Optional[Callable[[str], bool]] = None,
                 cli_runner: Optional[Callable] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 image_of: Callable[[int], Optional[str]] = default_image_of,
                 startup_wait: float = _STARTUP_WAIT_S,
                 processes=None):
        self.config = config
        self._cli_resolver = cli_resolver or (lambda: license_api.find_cli(config.companion))
        self._spawn = spawn
        self._alive = alive
        self._stopper = stopper
        self._probe = probe
        #: ``has_secret`` задан явно (тесты, встраивание) -- наличие токена решает он; иначе токен
        #: спрашивается у CLI BPMkit, то есть у того хранилища, которое читает serve-http.
        self._has_secret_override = has_secret
        self._has_secret = has_secret or _default_has_secret
        self._cli_runner = cli_runner or default_cli_runner
        self._sleep = sleep
        self._image_of = image_of
        self._startup_wait = startup_wait
        #: Таблица процессов и портов (``serve_processes``); ``None`` -- не Windows.
        self._processes = processes if processes is not None else system_table()

    # --- пути ---

    def _state_file(self) -> Path:
        return self.config.resolve_run_dir() / _PID_FILE_NAME

    def _absent_marker(self) -> Path:
        return self.config.resolve_run_dir() / _TOKEN_ABSENT_FILE_NAME

    def _read_absent_marker(self) -> Optional[dict]:
        """Запись «токена нет» для ТЕКУЩЕЙ ссылки, или ``None``."""
        try:
            data = json.loads(self._absent_marker().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        ref = str(self.config.remote_token_ref or "").strip()
        if isinstance(data, dict) and data.get("ref") == ref:
            return data
        return None

    def _write_absent_marker(self, *, warned: bool = False) -> None:
        try:
            path = self._absent_marker()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "ref": str(self.config.remote_token_ref or "").strip(),
                "warned": bool(warned)}), encoding="utf-8")
        except OSError:
            pass

    def _mark_absence_warned(self) -> bool:
        """Отметить, что об отсутствии токена предупредили. Метки нет (токен успели создать) --
        ничего не пишет и возвращает ``False``."""
        with _TOKEN_CACHE_LOCK:
            if self._read_absent_marker() is None:
                return False
            self._write_absent_marker(warned=True)
            return True

    def _clear_absent_marker(self) -> None:
        try:
            self._absent_marker().unlink()
        except OSError:
            pass

    def _log_file(self) -> Path:
        base = Path(self.config.log_dir) if self.config.log_dir else Path.home() / ".standkit" / "logs"
        return base / _LOG_FILE_NAME

    def _read_state(self) -> Optional[dict]:
        try:
            data = json.loads(self._state_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("pid"), int):
            return None
        return data

    def _write_state(self, pid: int) -> None:
        path = self._state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": pid,
            "host": str(self.config.remote_host).strip(),
            "port": int(self.config.remote_port),
            "started": time.time(),
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _clear_state(self) -> None:
        try:
            self._state_file().unlink()
        except OSError:
            pass

    # --- сервер, поднятый не диспетчером ---

    def _task_commands(self) -> list:
        """Команды задачи «при входе», которые записал сам диспетчер: ``[(exe, аргументы)]``."""
        try:
            data = json.loads((self.config.resolve_run_dir() / _TASK_COMMANDS_FILE_NAME)
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = data if isinstance(data, list) else []
        return [(row[0], row[1]) for row in rows
                if isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) for v in row)]

    def remember_task_command(self, command: str, arguments: str) -> None:
        """Запомнить команду задачи: по ней узнаётся сервер, который эта задача подняла."""
        entry = (str(command), str(arguments))
        known = self._task_commands()
        if not command or "serve-http" not in entry[1].split() or (known and known[0] == entry):
            return
        rows = [entry] + [row for row in known if row != entry]
        path = self.config.resolve_run_dir() / _TASK_COMMANDS_FILE_NAME
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rows[:_TASK_COMMANDS_KEEP], ensure_ascii=False),
                            encoding="utf-8")
        except OSError:
            pass

    def _outside_server(self) -> Optional[ServeServer]:
        """Свой ``serve-http``, поднятый не диспетчером, или ``None``. Процессов не запускает."""
        if self._processes is None:
            return None
        commands = self._task_commands()
        cli = self._cli_or_none()
        if cli and not validate_remote_config(self.config):
            commands.insert(0, command_of(build_serve_argv(self.config, cli)))
        try:
            return find_server(self._processes, commands, int(self.config.remote_port))
        except Exception:  # noqa: BLE001 - не прочиталось = не доказано
            return None

    def _foreign_note(self) -> tuple:
        """``(это сервер BPMkit, текст)`` о постороннем на порту из настроек; порт свободен --
        ``(False, "")``. Адрес спрашиваем, только если порт кто-то слушает."""
        if self._processes is None:
            return False, ""
        host, port = str(self.config.remote_host).strip(), int(self.config.remote_port)
        try:
            owners = port_owners(self._processes, port)
        except Exception:  # noqa: BLE001
            owners = []
        if not owners:
            return False, ""
        if self._probe(host, port) is None:
            return False, f"порт {port} занят другой программой (pid {owners[0]})"
        return True, (f"на {host}:{port} отвечает сервер BPMkit (pid {owners[0]}), но не "
                      "подтвердилось, что его поднял диспетчер или его задача: диспетчер его не "
                      "останавливает. Остановите его там, где запускали, или смените порт")

    def _outside_note(self, server: ServeServer) -> str:
        note = ("поднят задачей «Автозапуск при входе в Windows»" if server.by_task
                else "запущен не из диспетчера, с настройками диспетчера")
        host, port = str(self.config.remote_host).strip(), int(self.config.remote_port)
        if (server.host, server.port) != (host, port):
            note += (f"; работает на прежнем адресе, в настройках {host}:{port}: "
                     "нажмите «Остановить», затем «Запустить»")
        return note

    def _stop_outside(self, server: ServeServer, timeout: float) -> bool:
        """Остановить найденный сервер. Каждый процесс сверяется заново прямо перед остановкой."""
        # Верхний процесс -- вместе с потомками; остальные -- если пережили его.
        order = [server.root] + sorted(pid for pid in server.processes if pid != server.root)
        for pid in order:
            if not self._alive(pid):
                continue
            if not still_same(self._processes, server, pid):
                if pid != server.root:
                    continue        # сам завершился, а pid уже у другого процесса
                raise RemoteModeError(
                    "Процесс сервера сменился, пока шла проверка, -- ничего не остановлено. "
                    "Нажмите «Остановить» ещё раз.")
            try:
                self._stopper(pid, timeout=timeout)
            except ProcessError as exc:
                raise RemoteModeError(f"Не удалось остановить удалённый режим: {exc}") from exc
        return not any(self._alive(pid) and still_same(self._processes, server, pid)
                       for pid in order)

    def _log_tail(self, lines: int = 6) -> str:
        """Хвост журнала процесса (stderr serve-http: причина отказа). Сервер не пишет в журнал
        токен -- параметр ``token`` в адресе вырезается до access-лога, ref не секрет."""
        try:
            raw = self._log_file().read_bytes()[-4000:].decode("utf-8", errors="replace")
        except OSError:
            return ""
        tail = [ln.strip() for ln in raw.splitlines() if ln.strip()][-lines:]
        return " | ".join(tail)[:600]

    # --- токен (хранилище BPMkit, через CLI) ---

    def _cli_or_none(self) -> Optional[list]:
        try:
            return self._cli_resolver()
        except Exception:  # noqa: BLE001
            return None

    def token_state(self, *, fresh: bool = False, wait: float = _TOKEN_STATUS_WAIT_S) -> str:
        """Есть ли токен в хранилище, которое читает ``serve-http`` (спрашивает CLI BPMkit):
        ``present`` | ``absent`` | ``checking`` (ответа ещё нет) | ``unknown`` (узнать не удалось).

        Проверка -- один фоновый процесс на диспетчер; вызов ждёт её не дольше ``wait`` секунд и
        до ответа отдаёт прошлое известное состояние. ``fresh`` (перед запуском) верит кэшу
        только в «есть»: пропажу токена ``serve-http`` заметит сам, а «нет» могло устареть.
        По той же причине ``fresh`` не верит «нет» от проверки, начатой до его вызова: токен
        могли создать (кнопкой или командой в терминале), пока она шла, -- проверяет заново."""
        ref = str(self.config.remote_token_ref or "").strip()
        if not ref:
            return TOKEN_ABSENT
        if self._has_secret_override is not None:
            return TOKEN_PRESENT if self._has_secret_override(ref) else TOKEN_ABSENT
        cli = self._cli_or_none()
        if not cli:
            return TOKEN_UNKNOWN
        key = (tuple(cli), ref)
        asked = time.monotonic()
        while True:
            probe = None
            created = False
            with _TOKEN_CACHE_LOCK:
                hit = _TOKEN_CACHE.get(key)
                if hit is not None and time.monotonic() - hit[0] < _TOKEN_TTL_S[hit[1]]:
                    if not fresh or hit[1] == TOKEN_PRESENT:
                        return hit[1]
                last = hit[1] if hit is not None and not fresh else TOKEN_CHECKING
                # Пока токен создаётся, проверять нечего: лишний процесс только замедлит запись.
                if fresh or not _TOKEN_WRITE_LOCK.locked():
                    probe = _TOKEN_PROBES.get(key)
                    if probe is None:
                        probe = _TOKEN_PROBES[key] = _TokenProbe()
                        created = True
            if probe is None:
                return last
            if created:
                threading.Thread(target=self._run_token_probe, args=(key, probe),
                                 name="remote-token-status", daemon=True).start()
            if not probe.done.wait(max(0.0, asked + wait - time.monotonic())):
                return last
            with _TOKEN_CACHE_LOCK:
                own = probe.started is not None and probe.started >= asked
                if not probe.stale and (not fresh or own or probe.state == TOKEN_PRESENT):
                    if fresh and probe.state == TOKEN_ABSENT:
                        warned = bool((self._read_absent_marker() or {}).get("warned"))
                        self._write_absent_marker(warned=warned)
                    return probe.state
            # Ответ чужой старой проверки не годится: следующий виток запускает свою.

    def _status_tail(self, ref: str) -> list:
        """Команда CLI «есть ли секрет»: rc 0 -- есть, 1 -- нет (JSON)."""
        return ["setup", "remote-token", "--status", "--ref", ref]

    def _run_token_probe(self, key: tuple, probe: _TokenProbe) -> None:
        cli, ref = key
        state = TOKEN_UNKNOWN
        try:
            with _TOKEN_RUN_LOCK:
                if probe.stale:   # обесценена, пока ждала очереди: процесс не нужен
                    return
                probe.started = time.monotonic()
                rc, out, _err = self._cli_runner(
                    list(cli) + self._status_tail(ref),
                    None, _TOKEN_CLI_TIMEOUT_S)
            state = _token_state_from_cli(rc, out, ref)
        except Exception:  # noqa: BLE001 - сбой проверки = «узнать не удалось»
            state = TOKEN_UNKNOWN
        finally:
            with _TOKEN_CACHE_LOCK:
                probe.state = state
                if _TOKEN_PROBES.get(key) is probe:
                    del _TOKEN_PROBES[key]
                if not probe.stale:
                    _TOKEN_CACHE[key] = (time.monotonic(), state)
                    # даже если ответа уже никто не ждёт; метка другого ref не наша
                    if state == TOKEN_PRESENT and self._read_absent_marker() is not None:
                        self._clear_absent_marker()
            probe.done.set()

    def token_present(self, *, fresh: bool = False) -> bool:
        """Токен точно есть. «Нет» и «не удалось узнать» различает ``token_state``."""
        return self.token_state(fresh=fresh) == TOKEN_PRESENT

    def _write_token(self, cli: list, argv_tail: list, env: Optional[dict]) -> tuple:
        """Общая часть «Задать…»/«Сгенерировать»: ``(ok, текст отказа)``."""
        ref = str(self.config.remote_token_ref).strip()
        if not _TOKEN_WRITE_LOCK.acquire(blocking=False):
            return False, "Токен уже создаётся: дождитесь окончания."
        try:
            rc, out, err = self._cli_runner(
                list(cli) + ["setup", "remote-token"] + argv_tail, env, _TOKEN_WRITE_CLI_TIMEOUT_S)
        finally:
            _TOKEN_WRITE_LOCK.release()
        # Одним куском: идущая проверка не успеет вернуть «нет» и метку между шагами.
        with _TOKEN_CACHE_LOCK:
            _drop_token_state_locked()
            self._clear_absent_marker()
            if rc == 0:
                _TOKEN_CACHE[(tuple(cli), ref)] = (time.monotonic(), TOKEN_PRESENT)
        if rc == 0:
            return True, ""
        text = _cli_error_text(out, err)
        if rc == -1:
            text += " Токен мог успеть сохраниться: состояние проверяется заново."
        return False, text

    def set_token(self, value: str) -> tuple:
        """Записать токен в хранилище BPMkit (кнопка «Задать…»): ``(ok, сообщение)``.

        Значение уходит ПЕРЕМЕННОЙ ОКРУЖЕНИЯ дочернего процесса (``--from-env``), не argv; замена
        существующего токена -- явное действие человека, поэтому ``--force``. Значение нигде не
        логируется и в сообщение не попадает."""
        ref = str(self.config.remote_token_ref or "").strip()
        if not ref or not _REF_RE.match(ref):
            return False, "Не задана ссылка на токен (remote_token_ref)."
        cli = self._cli_or_none()
        if not cli:
            return False, ("Не найден BPMkit.exe: укажите путь в Настройки → Основные → «CLI BPMkit» "
                           "или установите BPMkit.")
        ok, error = self._write_token(
            cli, ["--from-env", TOKEN_ENV_VAR, "--ref", ref, "--force"], {TOKEN_ENV_VAR: str(value)})
        return ok, "Токен сохранён в хранилище секретов BPMkit." if ok else error

    def generate_token(self, *, force: bool = False) -> tuple:
        """Создать токен командой CLI (``setup remote-token --generate``): ``(ok, сообщение)``.

        Значение не показывается (без ``--show``): его читают командой ``setup secrets get``.
        Существующий токен без ``force`` не перезаписывается -- ротация обрывает всех клиентов."""
        ref = str(self.config.remote_token_ref or "").strip()
        if not ref or not _REF_RE.match(ref):
            return False, "Не задана ссылка на токен (remote_token_ref)."
        cli = self._cli_or_none()
        if not cli:
            return False, ("Не найден BPMkit.exe: укажите путь в Настройки → Основные → «CLI BPMkit» "
                           "или установите BPMkit.")
        ok, error = self._write_token(
            cli, ["--generate", "--ref", ref] + (["--force"] if force else []), None)
        return ok, "Токен создан и сохранён в хранилище секретов BPMkit." if ok else error

    # --- состояние ---

    def _live_pid(self) -> Optional[int]:
        state = self._read_state()
        if state is None:
            return None
        pid = state["pid"]
        if self._alive(pid) and self._is_ours(pid, state):
            return pid
        # pid мёртв либо переиспользован ЧУЖИМ процессом: состояние устарело. Умер вскоре после
        # старта -- это отказ запуска: причину показываем, пока режим не запустят снова.
        if time.time() - float(state.get("started") or 0) < _EARLY_EXIT_S:
            tail = self._log_tail()
            _LAST_EXIT[str(self._state_file())] = (
                "Сервер удалённого режима завершился сразу после запуска."
                + (f" Журнал: {tail}" if tail else ""))
        self._clear_state()
        return None

    def _is_ours(self, pid: int, state: dict) -> bool:
        """Тот ли это процесс, что мы запускали. pid после перезагрузки/завершения может достаться
        постороннему -- остановка по одному ``is_alive`` убила бы чужое. «Наш», если на
        сохранённом адресе отвечает /healthz BPMkit либо имя образа -- BPMkit/python. Не удалось
        узнать образ -- считаем чужим (убить чужое хуже, чем показать «остановлен»).

        Ответ /healthz сам по себе не доказательство: на том же порту может отвечать сервер
        задачи «при входе», а pid из файла -- уже чужой. Поэтому время создания процесса должно
        совпасть с записью, а известный посторонний образ -- отказ."""
        created = process_create_time(pid)
        started = float(state.get("started") or 0)
        if created is not None and started and abs(created - started) > _CREATED_TOLERANCE_S:
            return False
        try:
            image = (self._image_of(pid) or "").lower()
        except Exception:  # noqa: BLE001
            image = ""
        if image:
            return any(marker in image for marker in _IMAGE_MARKERS)
        host = state.get("host") or self.config.remote_host
        port = state.get("port") or self.config.remote_port
        try:
            return self._probe(host, int(port)) is not None
        except Exception:  # noqa: BLE001
            return False

    def status(self) -> dict:
        """Снимок состояния для UI. Секретов нет: токен -- только факт наличия.

        ``state``: ``stopped`` | ``starting`` | ``running`` | ``unresponsive``
        (процесс жив, порт не отвечает ``/healthz``). ``origin`` -- кто поднял сервер:
        ``dispatcher`` | ``task`` | ``other``; ``note`` -- пояснение для строки состояния."""
        cfg = self.config
        pid = self._live_pid()
        origin, note, started = None, "", 0.0
        # Адрес -- тот, с которым процесс ЗАПУЩЕН (настройки могли поменяться после старта).
        host, port = str(cfg.remote_host).strip(), int(cfg.remote_port)
        if pid is not None:
            row = self._read_state() or {}
            host, port = str(row.get("host") or host), int(row.get("port") or port)
            started = float(row.get("started") or 0)
            origin = "dispatcher"
        else:
            server = self._outside_server()
            if server is not None:
                pid, host, port = server.pid, server.host, server.port
                started = server.processes[server.root].created
                origin = "task" if server.by_task else "other"
                note = self._outside_note(server)
            else:
                note = self._foreign_note()[1]
        health = self._probe(host, port) if pid is not None else None
        if pid is None:
            state = "stopped"
        elif health is not None:
            state = "running"
        else:
            state = ("starting" if started and time.time() - started < _STARTING_WINDOW_S
                     else "unresponsive")
        ref = str(cfg.remote_token_ref or "").strip()
        token_state = self.token_state()
        cli = self._cli_or_none()
        payload = {
            "state": state,
            "running": pid is not None,
            "healthy": health is not None,
            "pid": pid,
            "origin": origin,
            "note": note,
            "url": connection_url(replace(cfg, remote_host=host, remote_port=port)),
            "host": host,
            "port": port,
            "profile": str(cfg.remote_profile).strip(),
            "auth": (health or {}).get("auth"),
            "version": (health or {}).get("version"),
            "tools": (health or {}).get("tools"),
            "token_ref": ref,
            "token_present": token_state == TOKEN_PRESENT,
            "token_state": token_state,
            "token_hint": self._token_command(cli),
            "cli_found": bool(cli),
            "autostart": bool(cfg.remote_autostart),
            "log_path": str(self._log_file()),
        }
        if state in ("unresponsive", "stopped"):
            tail = self._log_tail()
            if tail:
                payload["log_tail"] = tail
        if state == "stopped" and _LAST_EXIT.get(str(self._state_file())):
            payload["last_error"] = _LAST_EXIT[str(self._state_file())]
        return payload

    def _token_command(self, cli: Optional[list]) -> str:
        """Готовая команда создания токена для терминала."""
        ref = str(self.config.remote_token_ref or "").strip()
        prefix = " ".join(f'"{p}"' if " " in p else p for p in cli) if cli else "BPMkit.exe"
        command = f"{prefix} setup remote-token --generate --show"
        if ref and ref != DEFAULT_REMOTE_TOKEN_REF:
            command += f" --ref {ref}"
        return command

    # --- управление ---

    def start(self) -> RemoteStartResult:
        """Запускает ``serve-http``. ``RemoteModeError`` -- с понятным текстом: настройки
        невалидны, нет токена/CLI, уже запущен, ОС отказала, процесс сразу завершился.
        Под общим замком: два одновременных POST не породят процесс-сироту."""
        with _CONTROL_LOCK:
            return self._start_locked()

    def _start_locked(self) -> RemoteStartResult:
        problems = validate_remote_config(self.config)
        if problems:
            raise RemoteModeError(" ".join(problems))
        if self._live_pid() is not None:
            raise RemoteModeError("Удалённый режим уже запущен.")
        server = self._outside_server()
        if server is not None:
            raise RemoteModeError(
                f"Сервер уже работает на {server.host}:{server.port} ({self._outside_note(server)}). "
                "Чтобы запустить его заново, сначала нажмите «Остановить».")
        # Порт может держать процесс, поднятый вне диспетчера (консоль, NSSM, планировщик).
        if self._probe(self.config.remote_host, int(self.config.remote_port)) is not None:
            raise RemoteModeError(
                f"По адресу {self.config.remote_host}:{self.config.remote_port} уже отвечает "
                "сервер BPMkit, запущенный не из диспетчера, -- остановите его или смените порт.")
        ref = str(self.config.remote_token_ref).strip()
        cli = self._cli_resolver()
        if not cli:
            raise RemoteModeError(
                "Не найден BPMkit.exe: укажите путь в Настройки → Основные → «CLI BPMkit» "
                "или установите BPMkit.")
        # Отказ -- только на точное «токена нет». Проверка не ответила -- запускаем: без токена
        # serve-http не поднимется и сам назовёт причину в журнале.
        if self.token_state(fresh=True, wait=_START_TOKEN_WAIT_S) == TOKEN_ABSENT:
            cmd = self._token_command(cli)
            raise RemoteModeError(
                f"Токен «{ref}» не найден в хранилище секретов BPMkit -- без него сервер не запустится. "
                f"Нажмите «Сгенерировать токен» либо выполните команду: {cmd}")
        argv = build_serve_argv(self.config, cli)
        log_path = self._log_file()
        try:
            pid = self._spawn(argv, Path.cwd(), log_path)
        except ProcessError as exc:
            raise RemoteModeError(f"Не удалось запустить удалённый режим: {exc}") from exc
        self._write_state(pid)
        _LAST_EXIT.pop(str(self._state_file()), None)

        healthy = False
        waited = 0.0
        while waited <= self._startup_wait:
            if self._probe(self.config.remote_host, int(self.config.remote_port)) is not None:
                healthy = True
                break
            if not self._alive(pid):
                break
            self._sleep(_STARTUP_POLL_S)
            waited += _STARTUP_POLL_S
        if not healthy and not self._alive(pid):
            self._clear_state()
            tail = self._log_tail()
            raise RemoteModeError(
                "Сервер удалённого режима сразу завершился." + (f" Журнал: {tail}" if tail else ""))
        return RemoteStartResult(pid=pid, log_path=str(log_path),
                                 url=connection_url(self.config), healthy=healthy)

    def stop(self, *, timeout: float = 10.0) -> bool:
        """Останавливает процесс (мягко, с эскалацией -- ``standkit.platform.stop``), в том числе
        поднятый задачей «при входе». Чужой сервер на порту -- ``RemoteModeError``, не остановка.
        ``True``, если на момент возврата процесса нет (в т.ч. его и не было)."""
        with _CONTROL_LOCK:
            return self._stop_locked(timeout)

    def _stop_locked(self, timeout: float) -> bool:
        pid = self._live_pid()
        if pid is None:
            self._clear_state()
            _LAST_EXIT.pop(str(self._state_file()), None)
            server = self._outside_server()
            if server is not None:
                return self._stop_outside(server, timeout)
            is_bpmkit, note = self._foreign_note()
            if is_bpmkit:
                raise RemoteModeError(note[0].upper() + note[1:] + ".")
            return True
        try:
            stopped = bool(self._stopper(pid, timeout=timeout))
        except ProcessError as exc:
            raise RemoteModeError(f"Не удалось остановить удалённый режим: {exc}") from exc
        if stopped or not self._alive(pid):
            self._clear_state()
            _LAST_EXIT.pop(str(self._state_file()), None)   # опрос мог застать остановку
        return stopped


def autostart(config: HubConfig, **kwargs) -> Optional[str]:
    """Старт вместе с диспетчером (``remote_autostart``). Возвращает текст отказа или ``None``.

    Не бросает: вызывается из фонового потока запуска хаба, отказ -- строка для журнала.
    Уже запущенный (в т.ч. прошлым экземпляром диспетчера) процесс не трогается."""
    if not config.remote_autostart:
        return None
    controller = RemoteModeController(config, **kwargs)
    try:
        if controller._live_pid() is not None or controller._outside_server() is not None:
            return None
        marker = controller._read_absent_marker()
        if marker is not None:
            # Токена нет с прошлого раза: холодный запуск CLI ради того же ответа не нужен.
            # Предупреждаем один раз; метку снимает «Задать/Сгенерировать токен» либо
            # ручной запуск удалённого режима, если токен появился.
            if marker.get("warned"):
                return None
            controller._mark_absence_warned()
            return ("токен удалённого режима не задан — автозапуск пропущен "
                    "(задайте токен в настройках удалённого режима)")
        controller.start()
    except RemoteModeError as exc:
        controller._mark_absence_warned()   # это и есть единственный WARNING
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - автозапуск не роняет диспетчер
        return f"{type(exc).__name__}: {exc}"
    return None
