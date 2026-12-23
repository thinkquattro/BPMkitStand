# -*- coding: utf-8 -*-
"""Помощник самообновления диспетчера (`--apply-self-update`).

Этот модуль исполняется ВТОРЫМ процессом: тем самым exe, который
`hub_channel.apply_self_update` скачал, проверил (подпись, `kind="hub"`,
PE-заголовок) и запустил с флагами `--apply-self-update --target <старый
exe> --wait-pid <pid старого процесса>` ДО того, как старый процесс успел
завершиться (порядок из `hub_channel.apply_self_update`: сначала спавн
помощника, потом — ответ HTTP и `request_self_shutdown` у ВЫЗЫВАЮЩЕГО
слоя, `standkit_hub.server`). Поэтому первый шаг помощника — ПОДОЖДАТЬ,
не полагаться на то, что `target` уже свободен.

Порядок, каждый шаг — явно перед следующим (тот же принцип
«бэкап → подмена», что у `standkit_companion.fsutil.replace_with_retry`,
которым эта подмена и сделана):

1. дождаться выхода `wait_pid` (`standkit.platform.is_alive`, опрос с
   таймаутом) — старый процесс всё ещё может держать `target` открытым на
   Windows (не-shareable загрузка `.exe`);
2. бэкап `target` → `target.old` (перезаписывает предыдущий бэкап — этот
   помощник не копит историю, в отличие от `releases.py`: диспетчер не
   откатывается автоматически, только установщиком/ручной заменой файла);
3. подмена `target` СОБОЙ (`sys.executable`) через `replace_with_retry`
   (ретраи на sharing violation — тот же приём, что у `releases.apply_staged`);
4. запуск `target` обычным образом (`Popen`, НЕ `spawn_hidden`: новый
   диспетчер обязан вести себя как обычный старт, включая открытие браузера,
   а не прятаться);
5. выход помощника — рекурсии тут нет: у запущенного `target` уже нет флага
   `--apply-self-update`.

Нет прав на запись в `target` (установка «для всех пользователей» —
`Program Files`) — попытка подмены даёт `PermissionError`/`OSError`, которую
`run_self_update_helper` превращает в диагностическое сообщение в лог и
код возврата 2 (elevation) либо 4 (файл занят другой программой — Windows
отвечает на это ТЕМ ЖЕ «отказано в доступе»), НЕ поднимает UAC молча (SECURITY.md — тихое
повышение прав запрещено; человек видит текст в карточке ошибки ДО запуска
помощника, см. `hub_channel.apply_self_update` про `ELEVATION_WINERROR`,
здесь — симметричный случай уже ПОСЛЕ запуска, когда сама Windows не
отказала процессу стартовать, но файл всё равно недоступен на запись).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

from standkit.platform import ProcessError, is_alive, spawn_hidden

_log = logging.getLogger("standkit_hub.self_update")

#: Сколько ждать выхода старого процесса (контракт серии: «таймаут 60 с»).
WAIT_EXIT_TIMEOUT_S = 60.0
#: Шаг опроса — как у остальных ожиданий пакета (poller/раннер): секунды, не
#: busy-loop, но и не минуты между проверками.
WAIT_EXIT_POLL_S = 0.5

#: Число попыток и пауза подмены файла — то же значение, что у
#: `standkit_companion.fsutil._REPLACE_ATTEMPTS`/`_REPLACE_PAUSE_S` (10 × 0.3с
#: ≈ 3с): загрузчик Windows отпускает файл почти сразу после выхода процесса,
#: длинных ожиданий здесь не нужно, а вот пары попыток может не хватить.
REPLACE_ATTEMPTS = 10
REPLACE_PAUSE_S = 0.3

#: Код возврата помощника, когда подмена не удалась из-за прав доступа —
#: отличается от прочих файловых ошибок (3), чтобы лог/диагностика не путали
#: «файл занят чужим процессом» и «нет прав записи вовсе».
RC_OK = 0
RC_WAIT_TIMEOUT = 1
RC_ELEVATION_REQUIRED = 2
RC_LOCAL_IO = 3
RC_FILE_BUSY = 4

#: Человекочитаемые причины исходов помощника: помощник возвращает
#: КОД, а окно «Обновления» и человек должны видеть ПРИЧИНУ с путём к журналу,
#: а не голый номер, который раньше уходил только в `hub_self_update.log`.
RC_REASONS = {
    RC_OK: "обновление диспетчера завершено успешно",
    RC_WAIT_TIMEOUT: "старый процесс диспетчера не завершился за отведённое время",
    RC_ELEVATION_REQUIRED: "нет прав администратора на запись в файл диспетчера",
    RC_LOCAL_IO: "не удалось подменить или запустить файл диспетчера",
    RC_FILE_BUSY: "файл диспетчера занят другой программой (например, антивирусом)",
}

#: Отказ в доступе, причину которого выяснить не удалось: называем обе, а не
#: выдаём догадку «нет прав» за факт.
REASON_DENIED_UNCLEAR = (
    "отказано в доступе к файлу диспетчера: нет прав администратора либо файл "
    "занят или защищён от записи"
)

_ERROR_ACCESS_DENIED = 5
#: ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION.
_BUSY_WINERRORS = (32, 33)


def _wait_for_exit(pid: int, *, timeout: float = WAIT_EXIT_TIMEOUT_S,
                   poll: float = WAIT_EXIT_POLL_S,
                   sleep=time.sleep, clock=time.monotonic) -> bool:
    """`True` — процесс `pid` завершился (или не был жив изначально) в пределах
    `timeout`; `False` — таймаут, процесс всё ещё жив.

    `pid <= 0` считается «уже вышел» — вызывающий (`main()`) передаёт валидный
    pid из `--wait-pid`, но функция обязана остаться безопасной и на мусоре."""
    if pid <= 0:
        return True
    deadline = clock() + max(0.0, timeout)
    while is_alive(pid):
        if clock() >= deadline:
            return False
        sleep(poll)
    return True


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = REPLACE_ATTEMPTS,
                        pause: float = REPLACE_PAUSE_S, sleep=time.sleep) -> None:
    """Копия `src` поверх `dst` с ретраями на `OSError` (тот же приём, что
    `standkit_companion.fsutil.replace_with_retry`, но копия, а не `os.replace`:
    `src` — это САМ РАБОТАЮЩИЙ помощник (`sys.executable`), переименовать
    собственный исполняемый файл, пока он выполняется, на Windows можно
    (файл не блокирует переименование ЧУЖИМИ читателями, но не должен
    оставаться источником операции над самим собой длиннее одной попытки),
    поэтому используется запись через временный файл РЯДОМ с `dst` и
    `os.replace` — атомарно и на одном томе."""
    tmp = dst.with_name(dst.name + ".newexe")
    last: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
            return
        except OSError as exc:
            last = exc
            try:
                tmp.unlink()
            except OSError:
                pass
            if attempt + 1 < attempts:
                sleep(pause)
    assert last is not None
    raise last


def _open_for_replace(path: Path) -> Optional[int]:
    """Код WinAPI попытки открыть `path` с правом DELETE (его и требует подмена):
    0 — открылся, `None` — не Windows или проверить не удалось. Файл не меняется.

    Права Windows проверяет РАНЬШЕ совместного доступа, поэтому 5 здесь — именно
    нехватка прав, а 32 — права есть, но файл держит другой процесс."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        # DELETE, share read|write|delete, OPEN_EXISTING
        handle = kernel32.CreateFileW(str(path), 0x00010000, 0x7, None, 3, 0, None)
        if handle is None or handle == wintypes.HANDLE(-1).value:
            return int(ctypes.get_last_error())
        kernel32.CloseHandle(handle)
        return 0
    except Exception:  # noqa: BLE001 - диагностика не имеет права ронять помощника
        return None


def _classify_denied(target_path: Path) -> tuple:
    """`(rc, причина)` для «отказано в доступе» при подмене `target_path`.

    `os.replace` поверх файла, который держит другой процесс, отвечает той же
    ошибкой 5, что и нехватка прав. Различаем пробой: папка доступна на запись,
    а сам файл либо открыт кем-то ещё (32), либо открывается (исполняемый образ
    запущен) — значит, занят."""
    unclear = (RC_ELEVATION_REQUIRED, REASON_DENIED_UNCLEAR)
    denied = (RC_ELEVATION_REQUIRED, RC_REASONS[RC_ELEVATION_REQUIRED])
    code = _open_for_replace(target_path)
    if code == _ERROR_ACCESS_DENIED:
        return denied
    if code not in (0,) + _BUSY_WINERRORS:
        return unclear
    probe = target_path.with_name(target_path.name + ".probe-%d" % os.getpid())
    try:
        probe.write_bytes(b"probe")
        probe.unlink()
    except OSError:
        return denied
    if not os.access(target_path, os.W_OK):  # атрибут «только чтение»
        return unclear
    return RC_FILE_BUSY, RC_REASONS[RC_FILE_BUSY]


def _relaunch_previous(target_path: Path) -> None:
    """Поднять прежнюю версию диспетчера после неудачной подмены (best-effort)."""
    if not target_path.is_file():
        return
    try:
        spawn_hidden([str(target_path)], cwd=target_path.parent,
                     log_path=target_path.parent / "self_update_launch.log")
        _log.info("самообновление диспетчера: подмена не удалась — запущена прежняя версия %s",
                  target_path)
    except ProcessError as exc:
        _log.error("самообновление диспетчера: прежнюю версию %s запустить не удалось: %s — "
                   "запустите диспетчер ярлыком", target_path, exc)


def write_self_update_outcome(result_file: Optional[str], rc: int,
                              reason: Optional[str] = None) -> None:
    """Записать исход помощника в `result_file` (JSON `{rc, reason, at}`).

    `reason` — уточнённая причина; `None` — штатный текст кода (`RC_REASONS`).

    Best-effort и только для диагностики: сбой записи не должен ни ронять
    помощника, ни менять код возврата — иначе человек, у которого
    самообновление не удалось, ещё и не узнает причину. `result_file is None`
    (старый вызывающий, тест без результата) — тихий no-op."""
    if not result_file:
        return
    payload = {
        "rc": int(rc),
        "reason": reason or RC_REASONS.get(int(rc), "неизвестный исход"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        Path(result_file).write_text(
            json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as exc:
        _log.warning("самообновление диспетчера: не удалось записать исход %s: %s",
                     result_file, exc)


def run_self_update_helper(*, target: str, wait_pid: int,
                           self_path: Optional[str] = None,
                           result_file: Optional[str] = None) -> int:
    """Точка входа помощника (`--apply-self-update --target ... --wait-pid ...`).

    `self_path` — переопределение источника подмены, только для тестов
    (штатно — `sys.executable`, реальный путь к ЭТОМУ запущенному exe).
    `result_file` — файл, куда помощник пишет исход `{rc, reason, at}`
   : его читает `standkit_companion.hub_channel.self_update_outcome`
    и отдаёт в `/api/companion/status`, чтобы окно «Обновления» узнало, ЧЕМ
    кончилось самообновление, а не висело «Диспетчер обновляется…» вечно."""
    def _finish(rc: int, reason: Optional[str] = None) -> int:
        write_self_update_outcome(result_file, rc, reason)
        return rc

    target_path = Path(target)
    src_path = Path(self_path) if self_path else Path(sys.executable)

    _log.info("самообновление диспетчера: помощник pid=%s ждёт выхода pid=%s, target=%s",
             os.getpid(), wait_pid, target_path)

    if not _wait_for_exit(wait_pid):
        _log.error("самообновление диспетчера: старый процесс pid=%s не завершился за %.0f с "
                   "— подмена не выполнена", wait_pid, WAIT_EXIT_TIMEOUT_S)
        return _finish(RC_WAIT_TIMEOUT)

    backup_path = target_path.with_suffix(target_path.suffix + ".old")
    try:
        if target_path.is_file():
            shutil.copy2(target_path, backup_path)
    except OSError as exc:
        # Бэкап — страховка, а не обязательное условие: если его не удалось
        # сделать (диск полон, права), подмена всё равно имеет смысл
        # попробовать — лог фиксирует потерю страховки, не останавливает шаг.
        _log.warning("самообновление диспетчера: бэкап %s не создан: %s", backup_path, exc)

    try:
        _replace_with_retry(src_path, target_path)
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        reason = None
        if winerror == _ERROR_ACCESS_DENIED:
            rc, reason = _classify_denied(target_path)
        elif winerror in _BUSY_WINERRORS:
            rc = RC_FILE_BUSY
        else:
            rc = RC_LOCAL_IO
        _log.error("самообновление диспетчера: не удалось подменить %s: %s (%s)",
                   target_path, reason or RC_REASONS[rc], exc)
        # Старый диспетчер уже вышел — без этого шага пользователь остался бы
        # вовсе без диспетчера. Поднимаем ПРЕЖНЮЮ версию (target не тронут:
        # подмена идёт через временный файл и os.replace).
        # Исход пишем ДО запуска: поднятый диспетчер сразу отдаёт его окну.
        _finish(rc, reason)
        _relaunch_previous(target_path)
        return rc

    _log.info("самообновление диспетчера: %s подменён, запускаю новую версию", target_path)
    launch_log = target_path.parent / "self_update_launch.log"
    try:
        # `spawn_hidden` — ЕДИНАЯ точка запуска процессов пакета (
        # см. `standkit.platform.spawn_hidden`): голый `subprocess.Popen` вне
        # `standkit/platform.py` запрещён и стережётся `tests/test_no_window.py`.
        # Обычный старт диспетчера — обязан обойтись без своего консольного
        # окна ровно так же, как и любой другой процесс пакета.
        spawn_hidden([str(target_path)], cwd=target_path.parent, log_path=launch_log)
    except ProcessError as exc:
        _log.error("самообновление диспетчера: подмена выполнена, но запуск %s не удался: "
                   "%s — запустите диспетчер вручную", target_path, exc)
        return _finish(RC_LOCAL_IO)

    _log.info("самообновление диспетчера: завершено успешно")
    return _finish(RC_OK)
