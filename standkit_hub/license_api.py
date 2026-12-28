# -*- coding: utf-8 -*-
"""Лицензия BPMkit глазами диспетчера: тонкий прокси к CLI самого MCP.

Своей лицензионной логики здесь НЕТ и быть не может (тот же принцип, что у
`standkit_companion/context.py`): проверка конверта живёт в клиентском MCP и на
бэкенде издателя, а третья копия расходится с ними не «если», а «когда». Хаб умеет
ровно три вещи — спросить сводку, отдать новый ключ и снять активацию, — и каждая
из них выполняется ОДНИМ вызовом CLI::

    <mcp_cli> setup license-info --json
    <mcp_cli> setup license-store <файл-с-ключом> --json
    <mcp_cli> setup license-deactivate --json

Плюс две операции диагностики активации, тоже по одному вызову CLI::

    <mcp_cli> setup net-probe --json              # проба связи с сервером активации
    <mcp_cli> setup license-info --json --refresh # «Повторить активацию» сейчас

Проба сети — не мутация лицензии, но запускает процесс и ходит в сеть, поэтому
маршрут хаба авторизуется как мутация. Её rc=2 («связи нет») — штатный исход, а
не отказ CLI: результат отдаётся UI как есть (класс причины, текст для ИТ).

Почему модуль лежит в MIT-ядре хаба, а не в платном пакете канала. Экран лицензии
обязан работать И в свободной редакции — именно там он нужнее всего («ключ ввёл, а
что дальше?»). Поэтому `find_cli` здесь свой (тонкая обёртка), а не импортированный
из `standkit_companion.context`: пакета канала рядом может не быть вовсе. Сама логика
резолва — общий хелпер `standkit.cli_resolve`: явная настройка сильнее
переменной окружения `BPMKIT_CLI`, та сильнее автодетекта бинаря рядом с поставкой, а
если бинаря нигде нет — фолбэк на запуск из исходников (`server/main.py`) тем же
python, что у хаба. Общий хелпер, а не «дословное» повторение в двух модулях (так
было) — расхождение здесь означало бы «канал видит один MCP, экран
лицензии другой», а руками синхронизировать два места рано или поздно забудут.

ЗАПРЕТЫ, ради которых модуль существует отдельно:

* **ключ не передаётся в argv.** Командная строка процесса видна любому
  пользователю машины (`tasklist`, `ps`), поэтому текст ключа кладётся во
  временный файл с правами только владельца (0600) в пользовательском каталоге
  BPMkit и удаляется в `finally` — включая пути отказа и таймаута;
* **ключ не попадает ни в логи, ни в ответы, ни в текст ошибок.** Наружу уходят
  только stderr CLI (обрезанный) и коды возврата — тем же приёмом, что в
  `context._clip`;
* **кэш только для чтения.** Сводка живёт `CACHE_TTL_SEC` секунд (экран лицензии
  опрашивается вместе с прочими вкладками, а запуск процесса стоит десятки
  миллисекунд), и любая мутация — запись ключа, снятие активации — сбрасывает его
  немедленно: «ввёл ключ, а ничего не изменилось» здесь недопустимо.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from standkit.cli_resolve import (
    CLI_ENV_VAR,
    candidate_roots as _shared_candidate_roots,
    describe_search_targets,
    resolve_command_string,
    search_roots,
)
from standkit.platform import run_console_tree
from standkit.registry import bpmkit_config_dir

__all__ = [
    "EDITION_COMPANION",
    "EDITION_FREE",
    "CACHE_TTL_SEC",
    "STATUS_FILE_ENV",
    "STATUS_FILE_NAME",
    "status_file_path",
    "read_status_file",
    "LICENSE_INFO_TAIL",
    "LICENSE_STORE_TAIL",
    "LICENSE_DEACTIVATE_TAIL",
    "LicenseCliError",
    "find_cli",
    "license_info",
    "license_snapshot",
    "license_store_token",
    "license_store_file",
    "license_deactivate",
    "license_refresh",
    "activation_job",
    "start_background_activation",
    "net_probe",
    "last_net_probe",
    "NET_PROBE_TAIL",
    "LICENSE_REFRESH_TAIL",
    "invalidate_cache",
]

#: Редакции — те же значения, что у `standkit_hub.server.EDITION_*`. Дублируются,
#: чтобы модуль не импортировал веб-слой (симметрично config.py).
EDITION_COMPANION = "companion"
EDITION_FREE = "free"

#: Хвосты argv — контракт с чужим пакетом, поэтому константы, а не строки по месту.
LICENSE_INFO_TAIL = ("setup", "license-info", "--json")
LICENSE_STORE_TAIL = ("setup", "license-store")
#: Сохранить ключ без синхронной онлайн-активации (MCP новее 07.12.2026); активацию
#: хаб запускает сам фоном. Старый MCP отвечает отказом argparse — повтор без флага.
LICENSE_STORE_NO_ACTIVATE = "--no-activate"
LICENSE_DEACTIVATE_TAIL = ("setup", "license-deactivate", "--json")
#: проба связи с сервером активации (rc=0 — связь есть, rc=2 — нет).
NET_PROBE_TAIL = ("setup", "net-probe", "--json")
#: «Повторить активацию» — синхронная онлайн-сверка (license_online.sync_now:
#: сверка отзыва + heartbeat, который для неактивированной установки и есть
#: активация) и свежая сводка тем же JSON, что у license-info.
LICENSE_REFRESH_TAIL = ("setup", "license-info", "--json", "--refresh")

#: Сколько живёт сводка. Минута — компромисс между «не запускать процесс на каждый
#: тик UI» и «истёкшая лицензия замечается в пределах минуты».
CACHE_TTL_SEC = 60.0

# Файл статуса лицензии, который пишет сам MCP (`setup license-info`): хаб читает его
# БЕЗ запуска exe, пока не истёк `valid_until`; нет файла/битый/просрочен -- обычный
# путь через CLI. Имя переменной и файла -- контракт ядра (licensing.license_status_path).
STATUS_FILE_ENV = "BPMKIT_LICENSE_STATUS_FILE"
STATUS_FILE_NAME = "license_status.json"
STATUS_FILE_SCHEMA = 1

#: Ожидание ответа CLI. Как в context.py: с запасом на холодный старт `.exe` под
#: антивирусом. У записи ключа запас больше — она ещё и ходит в сеть к издателю
#: (best-effort активация).
_CLI_TIMEOUT_S = 60.0
_CLI_WRITE_TIMEOUT_S = 60.0
#: Проба сети: этапы по таймауту онлайн-активации MCP (15 с по умолчанию) плюс холодный
#: старт `.exe`.
_CLI_PROBE_TIMEOUT_S = 120.0
#: «Повторить активацию» / фоновая активация (`license-info --refresh`): сверка отзыва и
#: validate с повторами на сетевом отказе (MCP: таймаут операции 15 с, до 3 попыток с
#: паузами 2 и 5 с) плюс холодный старт `.exe` — до ~2,5 мин в худшем случае.
_CLI_REFRESH_TIMEOUT_S = 180.0

_DETAIL_LIMIT = 300
#: Сырая ошибка пробы показывается под «Подробности» — ей можно быть длиннее.
_PROBE_DETAIL_LIMIT = 1000

#: Признак «этот CLI не знает подкоманды/флага» в stderr argparse: старый MCP.
#: «one of the arguments» -- прежняя группа взаимоисключающих флагов не знает нового.
_ARGPARSE_UNKNOWN_MARKERS = ("invalid choice", "unrecognized arguments", "one of the arguments")

# Резолв CLI (имена бинаря, подпути, фолбэк на запуск из исходников, переменная
# окружения) — общий хелпер `standkit.cli_resolve`, тот же, что у
# standkit_companion/context.py (см. докстринг модуля выше).

_cache_lock = threading.Lock()
_cache: dict = {}


def _clip(text: str, limit: int = _DETAIL_LIMIT) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


class LicenseCliError(Exception):
    """Отказ CLI лицензии, уже приведённый к форме ответа хаба.

    `status` — HTTP-код, который обязан уйти наружу: 503, когда CLI рядом нет
    вовсе (чинится путём в настройках), и 400 на всё остальное (CLI ответил
    отказом — ключ не тот, файл не читается, бэкенд отказал).
    """

    def __init__(self, error: str, *, detail: str = "", status: int = 400,
                 transient: bool = False, unknown_argument: bool = False) -> None:
        super().__init__(error)
        self.error = error
        self.detail = _clip(detail)
        self.status = int(status)
        #: CLI не удалось ДОЖДАТЬСЯ (таймаут/сбой запуска, rc=-1), а не он ответил
        #: отказом: состояние лицензии неизвестно, и повторять запрос на каждый тик
        #: UI значит каждый раз ждать впустую.
        self.transient = bool(transient)
        #: argparse отверг подкоманду/флаг (MCP старше хаба). Ищется в ПОЛНОМ stderr:
        #: в `detail` он обрезан, а строка отказа стоит после длинного usage.
        self.unknown_argument = bool(unknown_argument)

    def to_dict(self) -> dict:
        out = {"ok": False, "error": self.error, "detail": self.detail}
        if self.transient:
            # исход неизвестен (CLI не дождались) -- UI перечитывает фактическое состояние
            out["transient"] = True
        return out


# ------------------------------------------------------------------------------------
# Поиск CLI
# ------------------------------------------------------------------------------------
def _candidate_roots(extra_roots: Optional[Sequence] = None) -> list:
    """Тонкая обёртка над `standkit.cli_resolve.candidate_roots` — имя остаётся
    стабильным для тестов, которые подменяют именно его
    (`monkeypatch.setattr(license_api, "_candidate_roots", ...)`)."""
    return _shared_candidate_roots(__file__, extra_roots=extra_roots)


def _resolve_cli(settings, *, extra_roots: Optional[Sequence] = None) -> tuple:
    """(argv, source) — единая точка резолва CLI для этого модуля: `find_cli` и
    вычисление `cli`/`cli_source` для `GET /api/license` читают ОДНУ и ту же
    функцию, а не повторяют ветки резолва по отдельности (расхождение здесь —
    ровно тот же риск, что и до выделения `standkit.cli_resolve`).

    `source` — `"settings"`, `"env"`, `"auto"` или `None` (CLI не найден).
    Порядок (сильнее — выше) — дословно тот же, что у
    `standkit_companion.context.find_cli`:

    1. Явная настройка `companion.mcp_cli`.
    2. Переменная окружения `BPMKIT_CLI` (тот же формат).
    3. Автодетект бинаря (`bpmkit.exe`/`bpmkit`) рядом с поставкой.
    4. Автодетект запуска из исходников (`server/main.py` тем же python, что у хаба),
       если бинарь не нашёлся нигде.
    """
    configured = str(getattr(settings, "mcp_cli", "") or "").strip()
    if configured:
        return resolve_command_string(configured), "settings"

    from_env = str(os.environ.get(CLI_ENV_VAR, "") or "").strip()
    if from_env:
        return resolve_command_string(from_env), "env"

    found = search_roots(_candidate_roots(extra_roots))
    if found:
        return found, "auto"
    return None, None


def find_cli(settings, *, extra_roots: Optional[Sequence] = None) -> Optional[list]:
    """argv-префикс запуска CLI BPMkit или `None`, если рядом его нет.

    `settings` — секция `companion` конфига хаба (нужно единственное поле
    `mcp_cli`): у экрана лицензии и у канала обновлений ОДИН путь к MCP, второго
    поля в настройках не заводим.

    Тонкая обёртка над `_resolve_cli` — источник (`settings`/`env`/`auto`) здесь
    не нужен, его использует только сводка лицензии (`license_info`).
    """
    argv, _source = _resolve_cli(settings, extra_roots=extra_roots)
    return argv


# ------------------------------------------------------------------------------------
# Запуск CLI
# ------------------------------------------------------------------------------------
def _default_run(argv: list, *, timeout: float = _CLI_TIMEOUT_S) -> tuple:
    """Запуск через `standkit.platform.run_console_tree` -- единая точка запуска консольных утилит плюс убийство дерева по таймауту.

    Любое исключение сводится к `rc=-1`: вызывающий разбирает один вид отказа, а не
    зоопарк исключений `subprocess`.
    """
    try:
        # по таймауту убиваем ВСЁ дерево CLI (иначе остаются процессы), stdin -- DEVNULL.
        proc = run_console_tree(list(argv), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - см. докстринг
        return -1, "", str(exc)
    rc = proc.returncode if proc.returncode is not None else -1
    return int(rc), proc.stdout or "", proc.stderr or ""


def _parse_json(stdout: str) -> Optional[dict]:
    """JSON из stdout CLI; `None`, если разобрать нечего.

    Терпим к ведущему/хвостовому шуму (баннер рантайма) — вырезаем участок от первой
    `{` до последней `}`. Сырой stdout в ошибки не попадает.
    """
    text = (stdout or "").strip()
    if not text:
        return None
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text and "}" in text else ""):
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _cli_or_raise(settings) -> list:
    cli = find_cli(settings)
    if not cli:
        raise LicenseCliError(
            "Рядом не найден CLI BPMkit — укажите путь к нему в «Настройки → "
            f"Основные», поле «CLI BPMkit», либо переменной окружения {CLI_ENV_VAR}",
            detail=describe_search_targets(_candidate_roots()),
            status=503,
        )
    return cli


def _run_json(settings, tail: Sequence[str], *, run: Optional[Callable] = None,
              timeout: float = _CLI_TIMEOUT_S, failure: str) -> dict:
    """Один вызов CLI, отдающий JSON. Отказ — типизированный `LicenseCliError`."""
    argv = _cli_or_raise(settings) + list(tail)
    # Точка инъекции для тестов: `run(argv) -> (rc, stdout, stderr)`. Таймаут —
    # забота реального запуска, подставному раннеру он не нужен и в его сигнатуру
    # не протекает.
    if run is not None:
        rc, stdout, stderr = run(argv)
    else:
        rc, stdout, stderr = _default_run(argv, timeout=timeout)
    payload = _parse_json(stdout)
    unknown = _has_unknown_marker(stderr)
    if payload is None:
        raise LicenseCliError(
            failure,
            detail=_clip(stderr) or f"код возврата {rc}, вывод не разобран как JSON",
            transient=(rc == -1),
            unknown_argument=unknown,
        )
    if not payload.get("ok", True):
        raise LicenseCliError(
            str(payload.get("error") or failure),
            detail=_clip(str(payload.get("detail") or "")) or _clip(stderr),
            unknown_argument=unknown or _has_unknown_marker(str(payload.get("detail") or "")),
        )
    if rc != 0:
        # CLI ответил валидным `ok: true`, но ненулевым кодом — доверяем коду:
        # молча считать такой исход успехом значило бы показать «ключ принят» там,
        # где он не принят.
        raise LicenseCliError(failure, detail=_clip(stderr) or f"код возврата {rc}",
                              unknown_argument=unknown)
    return payload


# ------------------------------------------------------------------------------------
# Сводка (GET /api/license)
# ------------------------------------------------------------------------------------
def _free_snapshot(detail: str, *, cli: Optional[list] = None,
                    cli_source: Optional[str] = None) -> dict:
    """Ответ, когда CLI рядом нет (или отказал): свободная редакция и честная причина.

    Это НЕ ошибка: диспетчер без MCP — штатная (и самая частая на новой машине)
    ситуация, экран лицензии обязан показать её текстом, а не пустотой.
    """
    return {"ok": True, "edition": EDITION_FREE, "status": "unavailable",
            "detail": _clip(detail), "cli": _cli_display(cli), "cli_source": cli_source}


def _cli_display(cli: Optional[list]) -> Optional[str]:
    """argv → команда одной строкой для UI (поле «Сейчас используется…»).

    `subprocess.list2cmdline`, а не `" ".join`: аргументы с пробелами (путь
    внутри `Program Files`, интерпретатор + скрипт) обязаны быть в кавычках,
    иначе строка выглядит как один путь, которого нет на диске.
    """
    if not cli:
        return None
    return subprocess.list2cmdline(list(cli))


#: Сколько помнится отказ «CLI не дождались»: столько же не ждём заново (экран
#: лицензии опрашивается из нескольких мест). Мутации сбрасывают его вместе со сводкой.
_FAIL_TTL_SEC = 30.0

#: Одна сводка за раз: два одновременных запроса не запускают два процесса CLI
#: (второй дожидается первого и берёт результат из кэша).
_info_lock = threading.Lock()

#: Последняя УДАЧНАЯ сводка (в памяти и на диске): при отказе CLI экран продолжает
#: показывать её с пометкой «не удалось проверить», а не «лицензия не активирована».
_LAST_GOOD_FILE = "license_last_ok.json"
_last_good: dict = {}


def _last_good_path() -> Path:
    return bpmkit_config_dir() / _LAST_GOOD_FILE


#: Ключ меняли, а новой сводки ещё нет: последняя удачная относится к прежнему ключу.
_good_suspect = False
#: Номер смены ключа: ответ CLI, начатого до неё, в кэш и на диск не попадает.
_generation = 0


def _remember_good(snapshot: dict) -> None:
    global _good_suspect
    _good_suspect = False
    keep = {k: v for k, v in snapshot.items() if k not in ("cli", "cli_source")}
    keep["checked_at"] = _now_iso_utc()
    with _cache_lock:
        _last_good.clear()
        _last_good.update(keep)
    try:
        path = _last_good_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - кэш — удобство, а не обязательство (в т.ч. нестандартный путь)
        pass


def _load_good() -> Optional[dict]:
    with _cache_lock:
        if _last_good:
            return dict(_last_good)
    try:
        data = json.loads(_last_good_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - нет файла/битый JSON/нестандартный путь
        return None
    if isinstance(data, dict) and data.get("status") in ("valid", "expiring", "expired",
                                                         "revoked", "invalid"):
        return data
    return None


def _forget_good() -> None:
    with _cache_lock:
        _last_good.clear()
    try:
        _last_good_path().unlink()
    except Exception:  # noqa: BLE001 - файла нет или путь недоступен
        pass


def _failed_snapshot(exc: "LicenseCliError", cli: Optional[list], source: Optional[str]) -> dict:
    """Ответ при отказе CLI. Состояние лицензии НЕИЗВЕСТНО — это не «не активирована».

    Была удачная сводка — отдаём её же с `check_failed`/`stale` и причиной (экран
    рисует прежнее состояние плюс жёлтую плашку). Не было — прежний «свободный» ответ
    со статусом `unavailable`, но тоже с `check_failed`, чтобы UI не писал
    «лицензия не активирована».
    """
    reason = exc.detail or exc.error
    good = None if _good_suspect else _load_good()
    if good is not None:
        snap = dict(good)
        snap.update({"ok": True, "edition": EDITION_COMPANION, "stale": True,
                     "check_failed": True, "check_error": _clip(reason),
                     "cli": _cli_display(cli), "cli_source": source})
        return snap
    snap = _free_snapshot(reason, cli=cli, cli_source=source)
    snap["check_failed"] = True
    snap["check_error"] = _clip(reason)
    if _good_suspect:
        # Страница помнит сводку прежнего ключа и при обычном отказе держит её на экране.
        snap["key_changed"] = True
    return snap


def status_file_path() -> Path:
    """Путь файла статуса лицензии: env `BPMKIT_LICENSE_STATUS_FILE`, иначе
    `license_status.json` в каталоге конфигурации BPMkit (тот же, что у ядра)."""
    override = (os.environ.get(STATUS_FILE_ENV) or "").strip()
    if override:
        return Path(override)
    return Path(bpmkit_config_dir()) / STATUS_FILE_NAME


def read_status_file(now: Optional[float] = None) -> Optional[dict]:
    """Сводка из файла статуса MCP или None (нет файла, битый JSON, чужая схема,
    срок `valid_until` истёк). Ничего не бросает: любой сбой = идти через CLI."""
    try:
        with open(status_file_path(), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict) or doc.get("schema") != STATUS_FILE_SCHEMA:
            return None
        summary = doc.get("summary")
        if not isinstance(summary, dict) or not summary:
            return None
        ts = time.time() if now is None else float(now)
        if float(doc.get("valid_until") or 0) < ts:
            return None
        return dict(summary)
    except Exception:
        return None


def license_info(settings, *, run: Optional[Callable] = None,
                 cache_ttl: float = CACHE_TTL_SEC) -> dict:
    """Сводка лицензии для `GET /api/license` (с кэшем на `cache_ttl` секунд).

    Конверт сюда не попадает: `setup license-info --json` отдаёт БЕЗОПАСНУЮ сводку
    (статус, лицензиат, тариф, хвост идентификатора, срок), а не сам ключ. Поля
    `cli`/`cli_source` вычисляются резолвом (без запуска CLI) — экрану настроек
    нужно показать «сейчас используется» и источник, не тратя на это лишний
    процесс сверх того, что уже понадобился бы для самой сводки.

    Отказ CLI не равен «лицензии нет»: при таймауте/сбое запуска отдаётся последняя
    удачная сводка с пометкой `check_failed` (см. `_failed_snapshot`); такой отказ
    помнится `_FAIL_TTL_SEC`, чтобы опросы не ждали CLI впустую заново.
    """
    cli, source = _resolve_cli(settings)
    if not cli:
        detail = describe_search_targets(_candidate_roots())
        if _good_suspect:
            # Ключ сменили, а exe на месте нет (идёт обновление): состояние неизвестно.
            return _failed_snapshot(LicenseCliError(detail), None, None)
        # лицензия уже сохранялась (есть последняя удачная сводка) — CLI «не
        # найден» не делает её «свободной редакцией»: отдаём её же как companion/stale.
        good = _load_good()
        if good is not None:
            snap = dict(good)
            snap.update({"ok": True, "edition": EDITION_COMPANION, "stale": True,
                         "check_failed": True, "check_error": _clip(detail),
                         "cli": None, "cli_source": None})
            return snap
        return _free_snapshot(detail)

    key = tuple(cli) + LICENSE_INFO_TAIL
    fail_key = ("fail",) + key
    cached = _cache_get(key)
    if cached is not None:
        return cached

    # Файл статуса от MCP: без запуска процесса (экран лицензии из кэша быстро).
    from_file = read_status_file()
    if from_file is not None:
        snapshot = _companion_snapshot(from_file, cli, source)
        snapshot["ok"] = True
        snapshot["from_status_file"] = True
        _cache_put(key, snapshot, cache_ttl)
        _remember_good(snapshot)
        return snapshot

    with _info_lock:
        cached = _cache_get(key)
        if cached is not None:
            return cached
        failed = _cache_get(fail_key)
        if failed is not None:
            return failed
        started = _generation
        try:
            payload = _run_json(settings, LICENSE_INFO_TAIL, run=run,
                                failure="CLI BPMkit не ответил на запрос сведений о лицензии")
        except LicenseCliError as exc:
            # Сводка обязана отвечать всегда: отказавший CLI — это «не удалось
            # проверить», а не 500 на экране лицензии. Отказ ответа CLI (rc!=-1) не
            # кэшируется — починка (правка пути, установка MCP) должна быть видна сразу;
            # «не дождались» помнится на `_FAIL_TTL_SEC`.
            snapshot = _failed_snapshot(exc, cli, source)
            if exc.transient and started == _generation:
                _cache_put(fail_key, snapshot, _FAIL_TTL_SEC)
            return snapshot

        snapshot = _companion_snapshot(payload, cli, source)
        if started == _generation:
            _cache_put(key, snapshot, cache_ttl)
            _remember_good(snapshot)
        return snapshot


#: Сколько `GET /api/license` ждёт CLI, прежде чем ответить «проверяется»: быстрый CLI
#: успевает, холодный `.exe` (десятки секунд) экран не держит.
SNAPSHOT_WAIT_S = 1.0
#: Сколько готовый итог фоновой проверки ждёт следующего опроса страницы.
_CHECK_RESULT_TTL_SEC = 60.0

_checks_lock = threading.Lock()
_checks: dict = {}


class _BackgroundCheck:
    """Одна проверка лицензии в фоновом потоке; итог отдаётся первому же опросу."""

    def __init__(self, settings, run: Optional[Callable]) -> None:
        self.snapshot: Optional[dict] = None
        self.finished_at: Optional[float] = None
        self._settings, self._run = settings, run
        self.thread = threading.Thread(target=self._work, name="license-info", daemon=True)
        self.thread.start()

    def _work(self) -> None:
        try:
            self.snapshot = license_info(self._settings, run=self._run)
        except Exception as exc:  # noqa: BLE001 - поток не вправе умереть молча
            self.snapshot = dict(_free_snapshot(f"{type(exc).__name__}: {exc}"), check_failed=True)
        finally:
            self.finished_at = time.monotonic()

    def outdated(self) -> bool:
        return (self.finished_at is not None
                and time.monotonic() - self.finished_at > _CHECK_RESULT_TTL_SEC)


def license_snapshot(settings, *, run: Optional[Callable] = None,
                     wait: float = SNAPSHOT_WAIT_S) -> dict:
    """Сводка для экрана лицензии БЕЗ ожидания холодного CLI (`GET /api/license`).

    Есть свежий кэш, файл статуса MCP или быстрый CLI — обычный ответ `license_info`.
    Иначе CLI работает в фоне, а сразу отдаётся последняя удачная сводка с `checking`
    (`checked_at` — когда она получена); её нет — `status: "checking"`: состояние ещё
    неизвестно, это не «лицензии нет». Страница опрашивает снова и забирает итог,
    в том числе отказ. После смены ключа прежняя сводка не показывается: до первой новой --
    `status: "checking"` с `key_changed`, а отказ проверки -- `unavailable` с `key_changed`.
    """
    cli, source = _resolve_cli(settings)
    good = None if _good_suspect else _load_good()
    if not cli:
        return license_info(settings, run=run)
    key = tuple(cli) + LICENSE_INFO_TAIL
    hot = _cache_get(key) or _cache_get(("fail",) + key)
    if hot is not None:
        with _checks_lock:
            if key in _checks and _checks[key].finished_at is not None:
                del _checks[key]
        return hot
    if read_status_file() is not None:
        return license_info(settings, run=run)
    with _checks_lock:
        check = _checks.get(key)
        if check is None or check.outdated():
            check = _checks[key] = _BackgroundCheck(settings, run)
    check.thread.join(wait)
    if check.finished_at is not None:
        with _checks_lock:
            if _checks.get(key) is check:
                del _checks[key]
        return dict(check.snapshot or {})
    snap = dict(good) if good is not None else {"status": "checking"}
    snap.update({"ok": True, "edition": EDITION_COMPANION, "checking": True,
                 "cli": _cli_display(cli), "cli_source": source})
    if good is not None:
        snap["stale"] = True
    elif _good_suspect:
        snap["key_changed"] = True
    return snap


def _companion_snapshot(payload: dict, cli: list, source: Optional[str]) -> dict:
    snapshot = dict(payload)
    snapshot["edition"] = EDITION_COMPANION
    snapshot["cli"] = _cli_display(cli)
    snapshot["cli_source"] = source
    return snapshot


def is_unknown_command(rc: int, stderr: str) -> bool:
    """CLI отверг подкоманду/флаг (argparse, rc=2) — значит, MCP старше хаба."""
    if rc != 2:
        return False
    return _has_unknown_marker(stderr)


def _has_unknown_marker(text: str) -> bool:
    text = (text or "").lower()
    return any(marker in text for marker in _ARGPARSE_UNKNOWN_MARKERS)


# ------------------------------------------------------------------------------------
# «Повторить активацию» (POST /api/license/refresh)
# ------------------------------------------------------------------------------------
def license_refresh(settings, *, run: Optional[Callable] = None,
                    cache_ttl: float = CACHE_TTL_SEC) -> dict:
    """Немедленная онлайн-сверка мимо часового интервала фонового контура MCP.

    CLI делает синхронный `license_online.sync_now()` (сверка отзыва + heartbeat;
    успешный heartbeat — факт активации, неудачный — учтённая попытка с классом
    причины) и печатает свежую сводку той же формы, что `license-info --json`.
    Ответ кладётся в кэш вместо прежнего снимка: следующий `GET /api/license`
    обязан показать ровно то, что только что увидел человек.

    Старый MCP без флага `--refresh` — понятный отказ «обновите BPMkit», а не
    сырой текст argparse.
    """
    cli, source = _resolve_cli(settings)
    if not cli:
        _cli_or_raise(settings)  # бросает 503 с подсказкой, где задать путь
    try:
        payload = _run_json(settings, LICENSE_REFRESH_TAIL, run=run,
                            timeout=_CLI_REFRESH_TIMEOUT_S,
                            failure="CLI BPMkit не выполнил повторную активацию")
    except LicenseCliError as exc:
        if exc.unknown_argument:
            raise LicenseCliError(
                "Эта версия BPMkit не умеет повторять активацию по запросу — обновите "
                "BPMkit. Фоновые попытки активации продолжаются раз в час.",
                detail=exc.detail) from None
        raise
    invalidate_cache()
    snapshot = _companion_snapshot(payload, cli, source)
    snapshot.pop("ok", None)
    snapshot["ok"] = True
    _cache_put(tuple(cli) + LICENSE_INFO_TAIL, snapshot, cache_ttl)
    _remember_good(snapshot)
    return snapshot


# ------------------------------------------------------------------------------------
# Проба связи с сервером активации (POST /api/license/net-probe)
# ------------------------------------------------------------------------------------
_probe_lock = threading.Lock()
_last_probe: dict = {}


def _now_iso_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def net_probe(settings, *, run: Optional[Callable] = None) -> dict:
    """Проба связи с сервером активации: `setup net-probe --json`.

    Возвращает dict пробы как его отдал CLI (`ok`, `stage`, `cause`, `message_ru`,
    `it_text_ru`, `detail`, `proxy`, `host`, `port`, `elapsed_ms`, …) плюс
    `checked_at` (ISO UTC). `ok` — итог пробы: rc=2 при валидном JSON — это «связи
    нет», штатный исход, а НЕ `LicenseCliError`. Ключ лицензии в пробу не уходит
    (CLI его не читает). Последний результат запоминается процессом хаба
    (`last_net_probe`) — баннер «не может подтвердить лицензию» показывает его и
    после перезагрузки вкладки.
    """
    argv = _cli_or_raise(settings) + list(NET_PROBE_TAIL)
    if run is not None:
        rc, stdout, stderr = run(argv)
    else:
        rc, stdout, stderr = _default_run(argv, timeout=_CLI_PROBE_TIMEOUT_S)
    payload = _parse_json(stdout)
    if payload is None:
        if is_unknown_command(rc, stderr):
            raise LicenseCliError(
                "Эта версия BPMkit не умеет проверять связь с сервером активации — "
                "обновите BPMkit", detail=_clip(stderr))
        raise LicenseCliError(
            "CLI BPMkit не выполнил проверку связи с сервером активации",
            detail=_clip(stderr) or f"код возврата {rc}, вывод не разобран как JSON")
    result = dict(payload)
    result["ok"] = bool(payload.get("ok")) and rc == 0
    result["detail"] = _clip(str(payload.get("detail") or ""), _PROBE_DETAIL_LIMIT)
    result["checked_at"] = _now_iso_utc()
    with _probe_lock:
        _last_probe.clear()
        _last_probe.update(result)
    return result


def last_net_probe() -> Optional[dict]:
    """Последний результат пробы в этом процессе хаба (копия) или `None`."""
    with _probe_lock:
        return dict(_last_probe) if _last_probe else None


# ------------------------------------------------------------------------------------
# Запись ключа (PUT /api/license, POST /api/license/file)
# ------------------------------------------------------------------------------------
def _write_key_file(token: str) -> Path:
    """Кладёт текст ключа во временный файл с правами ТОЛЬКО владельца.

    Каталог — пользовательский `bpmkit_config_dir()`, а не общий `%TEMP%`/`/tmp`:
    во втором соседний пользователь машины успел бы прочитать файл между созданием и
    выставлением прав. Файл открывается сразу с режимом 0600 (`os.open` + `O_EXCL`),
    а не `chmod` после записи.
    """
    directory = bpmkit_config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"license-input-{os.getpid()}-{int(time.time() * 1000)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(token)
    return path


def _store_from_path(settings, path: Path, *, run: Optional[Callable] = None) -> dict:
    """`license-store <файл> --json --no-activate`: ключ сохраняется БЕЗ ожидания сети.

    Раньше запись ключа ждала синхронную онлайн-активацию внутри CLI (холодный старт
    `.exe` + сетевой вызов к серверу активации): при фильтрации трафика до сервера
    кнопка «Активировать» висела десятки секунд и упиралась в таймаут хаба, хотя ключ
    уже был сохранён. Теперь сохранение — отдельно, активация — фоном
    (`start_background_activation`). MCP старше флага `--no-activate` отвечает отказом
    argparse — тогда один повтор прежним вызовом (активация синхронно, как раньше).
    """
    argv_tail = list(LICENSE_STORE_TAIL) + [str(path), "--json"]
    try:
        return _run_json(settings, argv_tail[:-1] + [LICENSE_STORE_NO_ACTIVATE, "--json"],
                         run=run,
                         timeout=_CLI_WRITE_TIMEOUT_S,
                         failure="CLI BPMkit не принял лицензионный ключ")
    except LicenseCliError as exc:
        if not exc.unknown_argument:
            raise
    return _run_json(settings, argv_tail, run=run, timeout=_CLI_WRITE_TIMEOUT_S,
                     failure="CLI BPMkit не принял лицензионный ключ")


def license_store_token(settings, token: str, *, run: Optional[Callable] = None,
                        background: bool = True) -> dict:
    """Записать ключ, полученный текстом (`PUT /api/license`).

    Ключ уходит в CLI ФАЙЛОМ, а не аргументом: командная строка чужого процесса
    видна всей машине. Файл удаляется в `finally` при любом исходе.

    Замена ключа поверх действующего — штатный путь (удалять прежний не нужно):
    CLI проверяет НОВЫЙ ключ до записи, невалидный прежний не трогает; поле
    `replaced` ответа говорит, сохранена ли активация (продление той же лицензии).
    Свежая сводка из ответа CLI (`summary`) сразу кладётся в кэш — второй холодный
    запуск CLI ради показа результата не нужен. Если CLI сохранил ключ без активации
    (`online_activation.skipped`), активация запускается фоном (`background=True`).
    """
    text = (token or "").strip()
    if not text:
        raise LicenseCliError("Пустой лицензионный ключ",
                              detail="поле 'token' обязано содержать текст ключа")
    path = _write_key_file(text)
    try:
        payload = _store_from_path(settings, path, run=run)
    except LicenseCliError as exc:
        # Отказ (особенно таймаут CLI) не значит «ключ не записан»: сводка прежнего ключа
        # из кэша здесь была бы ложью — следующее чтение обязано спросить CLI заново.
        invalidate_cache(key_changed=exc.transient)
        raise
    finally:
        _unlink_quietly(path)
    invalidate_cache(key_changed=True)
    reset_net_probe()
    summary = payload.get("summary")
    if isinstance(summary, dict):
        cli, source = _resolve_cli(settings)
        if cli:
            snapshot = _companion_snapshot(summary, cli, source)
            snapshot["ok"] = True
            _cache_put(tuple(cli) + LICENSE_INFO_TAIL, snapshot, CACHE_TTL_SEC)
            _remember_good(snapshot)
    online = payload.get("online_activation")
    if background and isinstance(online, dict) and online.get("skipped"):
        start_background_activation(settings, run=run, rerun_if_running=True)
    else:
        with _activation_lock:
            if _activation_job.get("state") != "running":
                _activation_job.clear()  # итог попытки относится к прежнему ключу
    return payload


# ------------------------------------------------------------------------------------
# Фоновая активация после записи ключа
# ------------------------------------------------------------------------------------
_activation_lock = threading.Lock()
_activation_job: dict = {}


def activation_job() -> Optional[dict]:
    """Состояние фоновой активации этого процесса хаба (копия) или `None`.

    `state`: `running` | `done` | `failed`; `started_at`/`finished_at` (ISO UTC);
    `ok` — сервер подтвердил установку В ЭТОЙ попытке (`_server_confirmed`); `error` —
    отказ CLI или истёкшее ожидание сервера (причина сетевого отказа — в полях
    `activation_*` самой сводки).
    """
    with _activation_lock:
        return dict(_activation_job) if _activation_job else None


def _server_confirmed(snapshot: dict) -> bool:
    """Подтвердил ли сервер активацию в попытке, которая дала эту сводку.

    Одного `activation_state == "active"` мало: при продлении активация перенесена с
    прежнего ключа, и состояние «активна» стоит ещё до обращения к серверу. Ответ
    сервера — `refresh_ok`; MCP без этого поля — учёт неудачных попыток.
    """
    if snapshot.get("activation_state") != "active":
        return False
    if "refresh_ok" in snapshot:
        return snapshot["refresh_ok"] is True
    return not snapshot.get("activation_attempts_failed")


def start_background_activation(settings, *, run: Optional[Callable] = None,
                                rerun_if_running: bool = False) -> bool:
    """Запустить `license-info --json --refresh` в фоновом потоке хаба.

    Хаб — долгоживущий процесс, поэтому поток доживает до ответа сервера (в отличие
    от потока внутри короткого CLI). Один запуск за раз: повторный вызов, пока
    первый идёт, новый поток не запускает и возвращает False. С
    `rerun_if_running=True` (записан НОВЫЙ ключ) идущая попытка помечается
    «повторить после текущей»: её ответ относится к прежнему ключу, и без повтора
    новый ключ остался бы без активации до часового цикла MCP. Итог — свежая сводка
    в кэше (`license_refresh`) и запись в `activation_job()`.
    """
    with _activation_lock:
        if _activation_job.get("state") == "running":
            if rerun_if_running:
                _activation_job["rerun"] = True
            return False
        _activation_job.clear()
        _activation_job.update({"state": "running", "started_at": _now_iso_utc()})

    def _worker():
        while True:
            result = {"state": "failed", "ok": False, "error": ""}
            try:
                snapshot = license_refresh(settings, run=run)
                result = {"state": "done", "ok": _server_confirmed(snapshot),
                          "error": ("Сервер активации не ответил за отведённое время"
                                    if snapshot.get("refresh_timeout") else "")}
            except LicenseCliError as exc:
                result["error"] = ": ".join(x for x in (exc.error, exc.detail) if x)
            except Exception as exc:  # noqa: BLE001 — поток не вправе умереть молча
                result["error"] = f"{type(exc).__name__}: {exc}"
            with _activation_lock:
                if _activation_job.pop("rerun", False):
                    continue  # ключ сменили во время попытки — ещё одна, уже для нового
                result["finished_at"] = _now_iso_utc()
                _activation_job.update(result)
                return

    thread = threading.Thread(target=_worker, name="license-activation", daemon=True)
    thread.start()
    return True


def license_store_file(settings, path: str, *, run: Optional[Callable] = None) -> dict:
    """Записать ключ из файла, выбранного человеком (`POST /api/license/file`).

    Файл читается ХАБОМ и передаётся CLI своей временной копией: путь, пришедший из
    браузера, к CLI напрямую не уезжает, а ключ не гоняется через страницу вовсе.
    """
    raw = (path or "").strip()
    if not raw:
        raise LicenseCliError("Не указан путь к файлу ключа",
                              detail="поле 'path' обязано быть непустой строкой")
    source = Path(raw)
    try:
        text = source.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise LicenseCliError(f"Файл ключа не прочитан: {source.name}",
                              detail=f"{type(exc).__name__}: {exc}") from None
    return license_store_token(settings, text, run=run)


# ------------------------------------------------------------------------------------
# Снятие активации (DELETE /api/license)
# ------------------------------------------------------------------------------------
def license_deactivate(settings, *, run: Optional[Callable] = None) -> dict:
    """Снять активацию у издателя и удалить ключ локально (`DELETE /api/license`).

    Отсутствие сети — не отказ: CLI выполняет локальное удаление и честно сообщает
    `remote: "unreachable"`. Разбор этих полей — дело UI, хаб их не трактует.
    """
    payload = _run_json(settings, LICENSE_DEACTIVATE_TAIL, run=run,
                        timeout=_CLI_WRITE_TIMEOUT_S,
                        failure="CLI BPMkit не выполнил снятие активации")
    invalidate_cache(key_changed=True)
    _forget_good()
    return payload


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        # Не смогли удалить (антивирус держит, файл уже унесли) — это не повод
        # уронить операцию, ради которой файл создавался.
        pass


# ------------------------------------------------------------------------------------
# Кэш
# ------------------------------------------------------------------------------------
def invalidate_cache(*, key_changed: bool = False) -> None:
    """Сбросить кэш сводки. `key_changed` — ключ записан, снят или исход записи неизвестен:
    прежняя удачная сводка больше не показывается. Зовётся после КАЖДОЙ мутации лицензии. Файл статуса MCP тоже
    удаляется: иначе до конца его срока годности показался бы статус прежнего ключа."""
    global _good_suspect, _generation
    with _cache_lock:
        _cache.clear()
        _generation += 1
    if key_changed:
        _good_suspect = True
    with _checks_lock:
        _checks.clear()
    _unlink_quietly(status_file_path())


def reset_net_probe() -> None:
    """Забыть последний результат пробы (тесты; смена ключа)."""
    with _probe_lock:
        _last_probe.clear()


def _cache_get(key) -> Optional[dict]:
    with _cache_lock:
        entry = _cache.get(key)
        if not entry:
            return None
        expires_at, payload = entry
        if expires_at <= time.monotonic():
            _cache.pop(key, None)
            return None
        return dict(payload)


def _cache_put(key, payload: dict, ttl: float) -> None:
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        ttl = 0.0
    if ttl <= 0:
        return
    with _cache_lock:
        _cache[key] = (time.monotonic() + ttl, dict(payload))
