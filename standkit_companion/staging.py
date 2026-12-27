# -*- coding: utf-8 -*-
"""Идущие скачивания канала: кто бы ни качал (фон после «Проверить», плановый цикл, режим
`auto`, кнопка «Скачать»), окно «Обновления» видит это в `status()["staging"]`, а действия
канала отвечают сразу, не дожидаясь замка прогонов.

Запись живёт на модуле, а не на раннере: хаб бывает и с планировщиком, и с одноразовым
раннером. Ключ — путь файла состояния.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable, Optional

from .errors import CompanionError

_ENTRIES: dict = {}
_GUARD = threading.Lock()


def snapshot(key) -> Optional[dict]:
    """Копия записи (`running`, `kind`, `version`, `started_at`, `finished_at`, `error`, `reason`)
    или `None`, если скачиваний не было с запуска процесса."""
    with _GUARD:
        entry = _ENTRIES.get(str(key))
        return dict(entry) if entry else None


def begin(key, kind: str, version: str, at: float) -> Optional[dict]:
    """Отметить начало скачивания. `None` — оно уже отмечено тем, кто начал раньше."""
    with _GUARD:
        current = _ENTRIES.get(str(key))
        if current and current.get("running"):
            return None
        entry = {"running": True, "kind": kind, "version": version,
                 "started_at": at, "finished_at": None, "error": None}
        _ENTRIES[str(key)] = entry
        return entry


def finish(key, entry: dict, at: float, *, discard: bool = False) -> None:
    with _GUARD:
        entry["finished_at"] = at
        entry["running"] = False
        if discard and _ENTRIES.get(str(key)) is entry:
            del _ENTRIES[str(key)]


@contextmanager
def tracking(key, kind: str, version: str, clock: Callable[[], float] = time.time):
    """Скачивание внутри блока видно в статусе. Отдаёт функцию «разобрать исход»
    (для шагов, которые не бросают, а возвращают словарь)."""
    entry = begin(key, kind, version, clock())
    outcome = {"discard": False}

    def settle(result) -> None:
        if entry is None or not isinstance(result, dict):
            return
        if result.get("error"):
            entry["error"] = result["error"]
        elif result.get("reason") in ("up_to_date", "installer_already_staged", "already_staged"):
            outcome["discard"] = True  # ничего не качали — «скачана» было бы неправдой

    try:
        yield settle
    except CompanionError as exc:
        if entry is not None:
            entry["error"] = exc.to_dict()
        raise
    except Exception as exc:
        if entry is not None:
            entry["error"] = {"kind": "unknown", "detail": f"{type(exc).__name__}: {exc}"}
        raise
    finally:
        if entry is not None:
            finish(key, entry, clock(), discard=outcome["discard"])
