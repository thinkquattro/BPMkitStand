"""
Режим данных стенда: что из данных стенда уходит в ответы инструментов BPMkit, а значит — во
внешнюю языковую модель. Раздел «Данные и телеметрия» диспетчера.

Режим и помеченные поля — поля ``data_mode`` и ``data_mask_columns`` записи стенда в общем с
BPMkit реестре ``projects.json``. Менять их может только человек: инструмента смены режима у
модели нет, поэтому диспетчер пишет реестр сам, а не через канал модели. BPMkit читает запись
на каждом вызове — новый режим действует со следующего вызова, перезапуск не нужен.

Значения и синонимы совпадают с ``bpmkit/data_mode.py`` (``MODES``, ``ALIASES``); незнакомое
значение в реестре BPMkit трактует как ``structure`` — так же показывает и диспетчер.

Запись — чтение-изменение-запись под тем же lock-файлом ``<реестр>.lock``, что у BPMkit:
меняются только два поля одной записи, остальной файл остаётся как был.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

MODES = ("full", "masked", "structure")
ALIASES = {"meta": "structure", "metadata_only": "structure", "none": "structure",
           "mask": "masked", "masking": "masked"}
LABELS = {
    "full": "Полный — данные как есть",
    "masked": "С маскированием — помеченные поля скрыты",
    "structure": "Только структура — строки данных не выдаются",
}
FIELD = "data_mode"
MASK_FIELD = "data_mask_columns"

#: Сколько шаблонов и какой длины принимаем (поле — список имён колонок, не текст).
MAX_COLUMNS = 200
_COLUMN_RE = re.compile(r"^[\w.*?]{1,128}$")

LOCK_TIMEOUT_SEC = 10.0
_LOCK_POLL_SEC = 0.02
_REPLACE_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)


class DataModeError(Exception):
    """Отказ с HTTP-кодом для маршрута и текстом для человека."""

    def __init__(self, error: str, *, status: int = 400) -> None:
        super().__init__(error)
        self.error = error
        self.status = status


def normalize_mode(raw: Any) -> str:
    """Режим из ``MODES``; пусто — ``""``; незнакомое — ``DataModeError``."""
    text = str(raw or "").strip().lower()
    text = ALIASES.get(text, text)
    if text and text not in MODES:
        raise DataModeError(f"режим данных: допустимы {', '.join(MODES)}")
    return text


def normalize_columns(raw: Any) -> "list[str]":
    """Список шаблонов имён колонок из списка либо текста (перевод строки, запятая, пробел)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = re.split(r"[\s,;]+", raw)
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise DataModeError("помеченные поля: нужен список имён колонок")
    out: list[str] = []
    for item in (value.strip() for value in raw):
        if not item or item in out:
            continue
        if not _COLUMN_RE.match(item) or not item.strip("*?."):
            raise DataModeError(
                f"помеченное поле «{item[:60]}» не похоже на имя колонки: буквы, цифры, «_», "
                "точка и шаблоны * ? (например Email, *Phone*, Contact.MobilePhone)")
        out.append(item)
    if len(out) > MAX_COLUMNS:
        raise DataModeError(f"помеченных полей больше {MAX_COLUMNS}")
    return out


def _records(data: dict) -> dict:
    records = data.get("projects")
    if records is None:
        records = data.get("stands")
    return records if isinstance(records, dict) else {}


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise DataModeError(f"реестр стендов не читается: {exc}", status=500) from exc
    if not isinstance(data, dict):
        raise DataModeError("реестр стендов не читается: в файле не объект", status=500)
    return data


def _entry(name: str, record: dict) -> dict:
    on_server = str(record.get("transport") or "").strip().lower() == "server"
    raw = record.get(FIELD)
    try:
        mode, broken = normalize_mode(raw), False
    except DataModeError:
        mode, broken = "structure", True
    try:
        columns = normalize_columns(record.get(MASK_FIELD))
    except DataModeError:
        value = record.get(MASK_FIELD)
        columns = [str(item) for item in value] if isinstance(value, list) else [str(value)]
    return {"name": name, "mode": mode or "full", "is_default": not mode, "broken": broken,
            "mask_columns": columns, "on_server": on_server}


def data_mode_info(registry_path: "str | Path") -> dict:
    """Сводка для ``GET /api/data-mode``: режимы с подписями и режим каждого стенда."""
    data = _read(Path(registry_path))
    stands = [_entry(name, rec) for name, rec in _records(data).items() if isinstance(rec, dict)]
    return {"ok": True, "default": data.get("default") or "",
            "modes": [{"value": mode, "label": LABELS[mode]} for mode in MODES],
            "stands": stands}


@contextlib.contextmanager
def _registry_lock(path: Path) -> Iterator[None]:
    """Lock-файл BPMkit (``<реестр>.lock``). Не достался — отказ: писать вслепую поверх чужой
    правки нельзя, а человек повторит нажатие."""
    lock_path = f"{path}.lock"
    deadline = time.monotonic() + LOCK_TIMEOUT_SEC
    while True:
        try:
            os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            pass
        except PermissionError:
            # Windows: lock-файл в этот момент удаляет прежний держатель.
            if not os.path.exists(lock_path) and time.monotonic() >= deadline:
                raise DataModeError(f"нет прав на запись рядом с реестром: {path}", status=500)
        except OSError as exc:
            raise DataModeError(f"реестр не заблокирован для записи: {exc}", status=500) from exc
        if time.monotonic() >= deadline:
            raise DataModeError(
                f"реестр стендов занят другой программой, повторите; если не помогает, удалите "
                f"файл {lock_path}", status=409)
        time.sleep(_LOCK_POLL_SEC + random.uniform(0, _LOCK_POLL_SEC))
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.remove(lock_path)


def _write(path: Path, data: dict) -> None:
    """Атомарная замена файла; прежняя целая версия остаётся в ``<реестр>.bak``."""
    tmp = Path(f"{path}.tmp{os.getpid()}-{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            shutil.copyfile(path, f"{path}.bak")
        for delay in (*_REPLACE_DELAYS, None):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise DataModeError(f"реестр стендов не записан: {exc}", status=500) from exc


def data_mode_set(registry_path: "str | Path", name: Any, mode: Any,
                  mask_columns: Optional[Any] = None) -> dict:
    """Записать режим (и помеченные поля, если переданы) в запись стенда. -> свежая сводка."""
    value = normalize_mode(mode)
    if not value:
        raise DataModeError(f"режим данных не задан: {', '.join(MODES)}")
    columns = None if mask_columns is None else normalize_columns(mask_columns)
    stand = str(name or "").strip()
    path = Path(registry_path)
    with _registry_lock(path):
        data = _read(path)
        record = _records(data).get(stand)
        if not isinstance(record, dict):
            raise DataModeError(f"стенда «{stand}» нет в реестре", status=404)
        if str(record.get("transport") or "").strip().lower() == "server":
            raise DataModeError(
                "режим данных этого стенда задаёт администратор BPMkit Server в панели сервера "
                "(карточка стенда, «Режим данных»)", status=409)
        record[FIELD] = value
        if columns is not None:
            record[MASK_FIELD] = columns
        _write(path, data)
    return data_mode_info(path)
