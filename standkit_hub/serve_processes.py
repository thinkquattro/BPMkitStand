"""
Поиск сервера ``BPMkit.exe serve-http``, поднятого НЕ диспетчером: задачей Планировщика «при
входе в Windows» (``standkit_hub.logon_task``) либо командой с теми же настройками.

Свой pid-файл диспетчер пишет только для процессов, которые запустил сам. Сервер задачи виден
иначе: по таблице процессов и слушающих портов Windows. Всё читается вызовами WinAPI внутри
диспетчера (``ctypes``): опрос состояния не запускает ни одного процесса.

Когда процесс считается своим (все условия сразу, ``find_server``):

* командная строка -- ровно та, что построил диспетчер: по текущим настройкам либо записанная им
  в задачу (список ``commands``); лишний или другой аргумент -- уже чужой процесс;
* исполняемый файл -- тот же файл, что в этой команде, либо процесс -- прямой потомок такого
  процесса с той же командной строкой (загрузчик и потомок собранного exe, запуск из venv);
* владелец процесса -- тот же пользователь Windows, под которым работает диспетчер;
* порт из командной строки не занят посторонним процессом.

Не прочиталось хоть что-то -- процесс чужой. Перед остановкой ``still_same`` сверяет процесс ещё
раз, вместе со временем создания: pid мог достаться другому процессу.
"""

from __future__ import annotations

import ntpath
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Iterable, Optional

from standkit.platform import (
    current_user_sid, process_create_time, process_image_path, process_user_sid,
)

#: Процессы, от имени которых Планировщик запускает задачи (Windows 8+ / Windows 7).
_SCHEDULER_PARENTS = ("svchost.exe", "taskeng.exe", "taskhostw.exe")


@dataclass(frozen=True)
class ProcessInfo:
    """Что удалось прочитать о процессе; сравнивается целиком (``still_same``)."""

    exe: str
    argv: tuple
    created: float
    sid: str


@dataclass(frozen=True)
class ServeServer:
    """Найденный сервер: процессы одной группы (загрузчик и потомок)."""

    pid: int                # слушает порт; ещё не слушает -- последний потомок
    root: int               # верхний процесс группы: его и останавливают (вместе с деревом)
    processes: dict         # pid -> ProcessInfo
    host: str
    port: int
    listening: bool
    by_task: bool           # запустил Планировщик


def command_of(argv: Iterable) -> tuple:
    """``(исполняемый файл, строка аргументов)`` -- тот же вид, в каком команда лежит в задаче."""
    items = [str(a) for a in argv]
    return items[0], subprocess.list2cmdline(items[1:])


def _same_file(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if ntpath.normcase(ntpath.normpath(left)) == ntpath.normcase(ntpath.normpath(right)):
        return True
    try:
        return os.path.samefile(left, right)    # короткое имя 8.3, ссылка
    except OSError:
        return False


def _option(argv: tuple, name: str) -> str:
    try:
        return argv[argv.index(name) + 1]
    except (ValueError, IndexError):
        return ""


def port_owners(table, port: int) -> list:
    """pid'ы, слушающие ``port``."""
    return sorted({pid for p, pid in (table.listeners() or []) if p == int(port)})


def find_server(table, commands: Iterable, prefer_port: int) -> Optional[ServeServer]:
    """Свой сервер ``serve-http`` или ``None``. ``commands`` -- пары ``command_of``.

    Нашлось несколько -- сначала слушающий ``prefer_port`` (порт из настроек), затем любой
    слушающий, затем ещё не открывший порт."""
    commands = [c for c in commands if c and c[0]]
    own_sid = table.own_sid()
    if not commands or not own_sid:
        return None
    by_args: dict = {}
    for exe, args in commands:
        by_args.setdefault(args, []).append(exe)
    names = {ntpath.basename(exe).lower() for exe, _args in commands}
    rows = table.rows()

    same_line: dict = {}
    for pid, (_ppid, name) in rows.items():
        if name.lower() not in names:
            continue
        info = table.describe(pid)
        if info is None or info.sid != own_sid or len(info.argv) < 2:
            continue
        if command_of(info.argv)[1] in by_args:
            same_line[pid] = info

    def parent_of(pid: int) -> Optional[int]:
        """Родитель с той же командной строкой. pid родителя мог достаться другому процессу --
        настоящий родитель создан не позже потомка."""
        ppid = rows[pid][0]
        parent = same_line.get(ppid)
        if ppid == pid or parent is None or parent.argv[1:] != same_line[pid].argv[1:]:
            return None
        return ppid if parent.created <= same_line[pid].created else None

    groups: dict = {}
    for pid, info in same_line.items():
        chain = [pid]
        while True:
            ppid = parent_of(chain[-1])
            if ppid is None or ppid in chain:
                break
            chain.append(ppid)
        exes = by_args[command_of(info.argv)[1]]
        # верхний процесс, чей файл -- тот самый; всё ниже него в цепочке -- его потомки
        proven = [p for p in chain if any(_same_file(same_line[p].exe, exe) for exe in exes)]
        if proven:
            groups.setdefault(proven[-1], {})[pid] = info

    listeners = table.listeners()
    if listeners is None:
        return None
    found = []
    for root, processes in groups.items():
        argv = same_line[root].argv
        try:
            port = int(_option(argv, "--port"))
        except ValueError:
            continue
        owners = {pid for p, pid in listeners if p == port}
        listening = sorted(owners & set(processes))
        if owners and not listening:
            continue        # порт держит посторонний: этот экземпляр сервером не станет
        latest = max(processes, key=lambda p: (processes[p].created, p))
        parent = rows.get(rows[root][0])
        found.append(ServeServer(
            pid=listening[0] if listening else latest, root=root, processes=dict(processes),
            host=_option(argv, "--host"), port=port, listening=bool(listening),
            by_task=bool(parent) and parent[1].lower() in _SCHEDULER_PARENTS))
    found.sort(key=lambda s: (not (s.listening and s.port == int(prefer_port)),
                              not s.listening, s.root))
    return found[0] if found else None


def still_same(table, server: ServeServer, pid: int) -> bool:
    """``pid`` -- тот же процесс, что при поиске (файл, командная строка, время, владелец)."""
    return pid in server.processes and table.describe(pid) == server.processes[pid]


# --- Windows ---


class WindowsProcessTable:
    """Процессы и слушающие порты Windows через WinAPI, без запуска утилит."""

    def own_sid(self) -> Optional[str]:
        return current_user_sid()

    def rows(self) -> dict:
        """``pid -> (pid родителя, имя образа)`` по всем процессам (Toolhelp)."""
        import ctypes
        from ctypes import wintypes

        class _Entry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        for name in ("Process32FirstW", "Process32NextW"):
            func = getattr(kernel32, name)
            func.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
            func.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)     # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            return {}
        rows: dict = {}
        try:
            entry = _Entry()
            entry.dwSize = ctypes.sizeof(_Entry)
            more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                rows[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
                more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        return rows

    def listeners(self) -> Optional[list]:
        """``[(порт, pid)]`` всех слушающих TCP-сокетов; ``None`` -- прочитать не удалось."""
        import ctypes
        from ctypes import wintypes

        iphlpapi = ctypes.WinDLL("iphlpapi")
        func = iphlpapi.GetExtendedTcpTable
        func.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                         wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
        func.restype = wintypes.DWORD
        result: list = []
        # (семейство, размер строки, смещение порта, смещение pid): MIB_TCPROW_OWNER_PID и
        # MIB_TCP6ROW_OWNER_PID; класс таблицы 3 -- TCP_TABLE_OWNER_PID_LISTENER
        for family, row_size, port_at, pid_at in ((2, 24, 8, 20), (23, 56, 20, 52)):
            size = wintypes.DWORD(0)
            for _attempt in range(5):       # таблица могла вырасти между вызовами
                buf = ctypes.create_string_buffer(max(int(size.value), 4))
                rc = func(buf, ctypes.byref(size), False, family, 3, 0)
                if rc != 122:               # ERROR_INSUFFICIENT_BUFFER
                    break
            if rc != 0:
                if family == 2:
                    return None
                continue                    # IPv6 на машине выключен
            raw = buf.raw
            for i in range(int.from_bytes(raw[:4], "little")):
                row = raw[4 + i * row_size:4 + (i + 1) * row_size]
                result.append((int.from_bytes(row[port_at:port_at + 2], "big"),
                               int.from_bytes(row[pid_at:pid_at + 4], "little")))
        return result

    def describe(self, pid: int) -> Optional[ProcessInfo]:
        """Сведения о процессе; ``None``, если хоть одно не прочиталось."""
        created = process_create_time(pid)
        exe = process_image_path(pid)
        sid = process_user_sid(pid)
        argv = self._argv(pid)
        if created is None or not exe or not sid or not argv:
            return None
        return ProcessInfo(exe=exe, argv=argv, created=created, sid=sid)

    @staticmethod
    def _argv(pid: int) -> tuple:
        """Аргументы процесса: ``NtQueryInformationProcess(ProcessCommandLineInformation)`` --
        Windows 8.1+, достаточно ``PROCESS_QUERY_LIMITED_INFORMATION``."""
        import ctypes
        from ctypes import wintypes

        class _UnicodeString(ctypes.Structure):
            _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                        ("Buffer", ctypes.c_void_p)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG)]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        shell32 = ctypes.WinDLL("shell32")
        shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)

        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ()
        try:
            needed = wintypes.ULONG(0)
            ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(needed))
            if not needed.value:
                return ()
            buf = ctypes.create_string_buffer(needed.value)
            if ntdll.NtQueryInformationProcess(handle, 60, buf, needed, ctypes.byref(needed)) != 0:
                return ()
            text = _UnicodeString.from_buffer(buf)
            if not text.Buffer or not text.Length:
                return ()
            line = ctypes.wstring_at(text.Buffer, text.Length // 2)
        finally:
            kernel32.CloseHandle(handle)
        count = ctypes.c_int(0)
        items = shell32.CommandLineToArgvW(line, ctypes.byref(count))
        if not items:
            return ()
        try:
            return tuple(items[i] for i in range(count.value))
        finally:
            kernel32.LocalFree(items)


def system_table():
    """Таблица процессов этой машины; вне Windows ``None`` (задачи Планировщика там нет)."""
    return WindowsProcessTable() if sys.platform == "win32" else None


__all__ = ["ProcessInfo", "ServeServer", "WindowsProcessTable", "command_of", "find_server",
           "port_owners", "still_same", "system_table"]
