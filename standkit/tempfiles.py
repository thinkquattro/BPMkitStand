# -*- coding: utf-8 -*-
"""Создание временного файла в заданном каталоге за конечное число попыток.

Почему не `tempfile.mkstemp` / `NamedTemporaryFile` с `dir=`: на Windows CPython принимает
`PermissionError` в существующем каталоге за «имя занято каталогом» и перебирает имена до
`os.TMP_MAX` — у UCRT это 2 147 483 647. В каталоге без права записи (Program Files при
установке «для всех пользователей», каталог с запрещающим ACL) вызов не возвращается часами
и держит ядро на 100 %. Здесь повтор — только при совпадении имени (`FileExistsError`), не
больше `EXCLUSIVE_ATTEMPTS` раз; любой другой отказ ОС выбрасывается сразу.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Tuple, Union

#: Сколько имён пробовать. Совпадение имени на `uuid4` практически невозможно; повтор —
#: страховка, а не перебор.
EXCLUSIVE_ATTEMPTS = 3

__all__ = ["EXCLUSIVE_ATTEMPTS", "create_exclusive"]


def create_exclusive(directory: Union[str, Path], *, prefix: str, suffix: str = "",
                     attempts: int = EXCLUSIVE_ATTEMPTS) -> Tuple[int, str]:
    """Создать новый файл `<directory>/<prefix><uuid4><suffix>` (O_CREAT|O_EXCL, права 0o600).

    Возвращает `(fd, path)` — как `tempfile.mkstemp`; закрыть и удалить файл — забота
    вызывающего. Отказ ОС (нет прав, нет каталога, только чтение) — исключение сразу;
    `attempts` совпадений имени подряд — `FileExistsError`.
    """
    flags = (os.O_RDWR | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0))
    base = os.path.abspath(str(directory))
    last: OSError = FileExistsError(17, "File exists", base)
    for _ in range(max(1, int(attempts))):
        name = os.path.join(base, f"{prefix}{uuid.uuid4().hex}{suffix}")
        try:
            return os.open(name, flags, 0o600), name
        except FileExistsError as exc:
            last = exc
    raise last
