# -*- coding: utf-8 -*-
"""Память о последних плановых тиках канала — чтобы перезапуск хаба не делал их заново.

Зачем. Сроки циклов (`runner._CycleRuntime`) живут в памяти процесса, поэтому после
каждого старта хаба ВСЕ циклы считались наступившими (разброс первого тика — до минуты),
а тик начинается с лицензионного контекста, то есть с ХОЛОДНОГО запуска CLI BPMkit
(`setup companion-context --json`: загрузчик onefile + python, ~15 с на госте приёмки).
Диспетчер стартует при каждом входе в систему и после каждого самообновления — и каждый
раз платил за тик, который состоялся пять минут назад.

Что запоминается. Только факт тика: момент (unix-время), исход (`ok`/`skipped`/`error`),
класс отказа и отпечаток окружения. Лицензионного конверта, ответа CLI и вообще
контекста здесь нет и быть не может — контекст на диск не попадает никогда
(см. `context.py`); при наступившем сроке он по-прежнему спрашивается у CLI заново.

Когда старт НЕ откладывает тик (как раньше, «сразу после старта»):

* записи нет, файл битый, чужая схема — первый старт или сбой диска;
* сменился отпечаток: путь, размер или mtime файла CLI (установлена другая версия
  BPMkit), версия диспетчера/канала, настройки канала (адрес бэкенда, путь к CLI,
  включённые циклы, режим обновлений);
* прошлый тик кончился отказом КОНТЕКСТА (`no_license`, `context_unavailable`,
  `context_starting`) — ключ или поставка могли появиться вне диспетчера, — или
  не-retriable отказом (блокировка живёт только в памяти сессии, перезапуск — штатная
  новая попытка), или ошибкой без класса;
* срок истёк, либо запись «из будущего» (часы перевели назад) или с нечисловым
  моментом (NaN/inf) — не верим ей.

Retriable-отказ бэкенда (`offline`, `http_error`, …) откладывается так же, как успех:
работающий хаб после такого отказа тоже ждёт полный интервал, и перезапуск не должен
превращаться в способ долбить недоступный бэкенд.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Iterable, Optional

from standkit.tempfiles import create_exclusive

__all__ = [
    "FILE_NAME",
    "CONTEXT_KINDS",
    "fingerprint",
    "load",
    "record",
    "remaining",
]

#: Имя файла рядом с `companion-state.json`.
FILE_NAME = "companion-ticks.json"
SCHEMA = 1

#: Отказы лицензионного контекста: после них старт тик НЕ откладывает.
CONTEXT_KINDS = frozenset({"no_license", "context_unavailable", "context_starting"})

#: Насколько запись может быть «из будущего» (секунды), прежде чем ей перестанут верить.
_CLOCK_SKEW_SEC = 300.0

_DEFERRABLE_STATUSES = frozenset({"ok", "skipped"})


def _file_identity(item: str) -> Optional[list]:
    try:
        st = os.stat(item)
    except (OSError, ValueError, TypeError):
        return None
    if not os.path.isfile(item):
        return None
    return [os.path.abspath(item), int(st.st_size), int(st.st_mtime_ns)]


def fingerprint(cli: Optional[Iterable], settings_key: str, *, versions: Iterable = ()) -> str:
    """Отпечаток окружения тика: argv CLI, тождество его файлов (путь, размер, mtime_ns),
    версии диспетчера/канала, ключ настроек. Запуска процесса нет — только `stat`."""
    argv = [str(item) for item in (cli or [])]
    files = [ident for ident in (_file_identity(item) for item in argv) if ident]
    payload = {
        "cli": argv,
        "files": files,
        "versions": [str(v) for v in versions],
        "settings": str(settings_key or ""),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load(path) -> dict:
    """`{cycle: entry}` или `{}` (нет файла, битый JSON, чужая схема). Не бросает."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return {}
    cycles = doc.get("cycles")
    return dict(cycles) if isinstance(cycles, dict) else {}


def record(path, cycle: str, *, at: float, outcome: dict, fingerprint_value: str) -> None:
    """Записать исход планового тика цикла. Best-effort: сбой диска не бросается.

    Пишется атомарно (временный файл рядом + `os.replace`); прочие циклы сохраняются.
    """
    status = str((outcome or {}).get("status") or "")
    if status not in ("ok", "skipped", "error"):
        return
    error = (outcome or {}).get("error") or {}
    entry = {
        "at": float(at),
        "status": status,
        "kind": str(error.get("kind") or "") if isinstance(error, dict) else "",
        "retriable": bool(error.get("retriable")) if isinstance(error, dict) else False,
        "fingerprint": str(fingerprint_value or ""),
    }
    target = Path(path)
    try:
        cycles = load(target)
        cycles[str(cycle)] = entry
        target.parent.mkdir(parents=True, exist_ok=True)
        # Не tempfile.mkstemp: в каталоге без права записи на Windows он не возвращается
        # (повтор до os.TMP_MAX) — см. standkit.tempfiles.
        fd, tmp = create_exclusive(target.parent, prefix=".companion-ticks.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"schema": SCHEMA, "cycles": cycles}, fh, ensure_ascii=False)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001 - память о тике не вправе ронять тик
        return


def _deferrable(entry: dict) -> bool:
    status = str(entry.get("status") or "")
    if status in _DEFERRABLE_STATUSES:
        return True
    if status != "error":
        return False
    kind = str(entry.get("kind") or "")
    return bool(kind) and kind not in CONTEXT_KINDS and bool(entry.get("retriable"))


def remaining(entry, fingerprint_value: str, interval: float, now: float) -> Optional[float]:
    """Сколько секунд осталось до срока цикла по записи прошлого тика, или `None` —
    «тикать сразу после старта, как раньше» (см. докстринг модуля)."""
    if not isinstance(entry, dict):
        return None
    if str(entry.get("fingerprint") or "") != str(fingerprint_value or ""):
        return None
    if not _deferrable(entry):
        return None
    try:
        at = float(entry.get("at"))
        interval = float(interval)
        now = float(now)
    except (TypeError, ValueError):
        return None
    # NaN/inf (битый или подделанный файл: `json` честно читает `NaN`) -- не верим:
    # сравнения с NaN ложны, и цикл без этой проверки не наступил бы НИКОГДА.
    if not all(math.isfinite(value) for value in (at, interval, now)):
        return None
    if at > now + _CLOCK_SKEW_SEC:
        return None
    left = at + interval - now
    if left <= 0:
        return None
    return min(left, interval)
