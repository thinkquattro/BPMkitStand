"""Где работает MCP-сервер BPMkit: живые процессы по маркерам.

MCP пишет маркер СВОЕГО процесса: ``mcp_runtime.d/<pid>.json`` рядом с общим
``mcp_runtime.json`` (``%APPDATA%\\BPMkit`` на Windows, ``~/.bpmkit`` на прочих ОС). В нём версия,
pid, время старта и имя хоста из ``clientInfo`` (initialize). Старые сборки MCP пишут только
общий маркер: его процесс учитывается, если он жив и своего файла у него нет.

Учитываются только ЖИВЫЕ процессы. Маркер умершего процесса (хост закрыт, процесс убит) ничего
не говорит о том, что работает сейчас, и раньше держал плашку «перезапустите» вечно. Повторно
выданный pid отсекается сверкой времени создания процесса со временем старта из маркера.
Маркеры умерших процессов удаляются при чтении.

Модуль без сети и без тяжёлых зависимостей: его зовёт статус окна «Обновления» на каждом опросе.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from standkit.platform import is_alive, process_create_time, stop
from standkit.registry import bpmkit_config_dir

__all__ = [
    "RUNTIME_DIRNAME",
    "runtime_dir",
    "host_label",
    "host_client_id",
    "live_processes",
    "runtime_summary",
    "stop_processes",
]

#: Каталог маркеров процессов (контракт MCP: ``bpmkit/core.py::MCP_RUNTIME_DIR_NAME``).
RUNTIME_DIRNAME = "mcp_runtime.d"

#: Общий маркер прежнего формата (последний стартовавший процесс).
_LEGACY_MARKER = "mcp_runtime.json"

#: Допуск между временем создания процесса и временем старта в маркере, секунд: маркер пишется
#: через секунды после запуска процесса; процесс, созданный заметно ПОЗЖЕ записи маркера, --
#: чужой процесс с повторно выданным pid.
_PID_REUSE_SLACK_SEC = 120.0

#: Подстрока имени клиента (clientInfo.name, в нижнем регистре) -> (id хоста мастера установки,
#: подпись для человека). Порядок важен: частные имена раньше общих («claude-code» раньше
#: «claude»). id совпадают с ``known_clients`` мастера (``BPMkit/server/bpmkit/setup_cli.py``).
_HOSTS = (
    ("dsh-mcp", "dsh", "DeepSeek Harness"),
    ("claude-code", "claude_code", "Claude Code"),
    ("cursor", "cursor", "Cursor"),
    ("antigravity", "antigravity", "Antigravity"),
    ("codex", "codex", "Codex"),
    ("koda", "koda", "Koda"),
    ("cline", "cline", "Cline"),
    ("roo", "roo_code", "Roo Code"),
    ("continue", "continue_dev", "Continue"),
    ("kilo", "kilo_code", "Kilo Code"),
    ("gemini", "gemini_cli", "Gemini CLI"),
    ("qwen", "qwen_code", "Qwen Code"),
    ("gigacode", "gigacode", "GigaCode"),
    ("junie", "junie", "Junie"),
    ("jetbrains", "jetbrains_ai", "JetBrains AI"),
    ("sourcecraft", "sourcecraft", "SourceCraft"),
    ("opencode", "opencode", "OpenCode"),
    ("trae", "trae", "Trae"),
    ("zcode", "zcode", "ZCode"),
    ("kimi", "kimi_code", "Kimi Code"),
    ("visual studio code", "vscode", "VS Code"),
    ("vscode", "vscode", "VS Code"),
    ("local-agent-mode", "claude_desktop", "Claude Desktop"),
    ("cowork", "claude_desktop", "Claude Desktop"),
    ("claude", "claude_desktop", "Claude Desktop"),
)

#: Подпись процесса, хост которого не назвался (старый MCP или ещё не было tools/list).
UNKNOWN_HOST = "неизвестный хост"


def runtime_dir() -> Path:
    """Каталог маркеров процессов: рядом с общим маркером (см. ``releases._runtime_marker_path``)."""
    if sys.platform == "win32":
        return bpmkit_config_dir() / RUNTIME_DIRNAME
    return Path.home() / ".bpmkit" / RUNTIME_DIRNAME


def _match(client_name) -> Optional[tuple]:
    name = str(client_name or "").strip().lower()
    if not name:
        return None
    for needle, client_id, label in _HOSTS:
        if needle in name:
            return client_id, label
    return None


def host_label(client_name) -> str:
    """Подпись хоста для человека по clientInfo.name; пустое имя -- «неизвестный хост»."""
    hit = _match(client_name)
    if hit:
        return hit[1]
    text = str(client_name or "").strip()
    return text or UNKNOWN_HOST


def host_client_id(client_name) -> str:
    """id хоста мастера установки (claude_desktop, cursor, ...) либо ""."""
    hit = _match(client_name)
    return hit[0] if hit else ""


def _started_epoch(value) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _read(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version = str(data.get("version") or "").strip()
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return None
    if not version or pid <= 0:
        return None
    host = str(data.get("host") or "").strip()
    return {
        "pid": pid,
        "version": version,
        "started_at": str(data.get("started_at") or "").strip() or None,
        "host": host,
        "host_label": host_label(host),
        "host_id": host_client_id(host),
        "transport": str(data.get("transport") or "stdio"),
        "binary": str(data.get("binary") or ""),
    }


def _process_alive(entry: dict, alive: Callable, create_time: Callable) -> bool:
    """Жив ли процесс маркера и тот ли это процесс (не повторно выданный pid)."""
    try:
        if not alive(entry["pid"]):
            return False
    except Exception:  # noqa: BLE001 - «не знаю» = «не доказано»
        return False
    started = _started_epoch(entry.get("started_at"))
    try:
        created = create_time(entry["pid"])
    except Exception:  # noqa: BLE001
        created = None
    if started is not None and created is not None and created > started + _PID_REUSE_SLACK_SEC:
        return False
    return True


def live_processes(*, directory: Optional[Path] = None, prune: bool = True,
                   alive: Callable = is_alive,
                   create_time: Callable = process_create_time) -> list:
    """Живые процессы MCP по маркерам, от свежего старта к старому. Не бросает.

    ``prune`` -- удалить маркеры умерших процессов. ``alive``/``create_time`` -- подмена
    в тестах."""
    base = Path(directory) if directory is not None else runtime_dir()
    found: dict = {}
    try:
        files = sorted(base.glob("*.json")) if base.is_dir() else []
    except OSError:
        files = []
    for path in files:
        entry = _read(path)
        if entry is None:
            continue
        if _process_alive(entry, alive, create_time):
            found[entry["pid"]] = entry
        elif prune:
            try:
                path.unlink()
            except OSError:
                pass
    legacy = _read(base.parent / _LEGACY_MARKER)
    if legacy and legacy["pid"] not in found and _process_alive(legacy, alive, create_time):
        legacy["legacy"] = True
        found[legacy["pid"]] = legacy
    return sorted(found.values(), key=lambda e: e.get("started_at") or "", reverse=True)


def runtime_summary(processes: list, installed_version: Optional[str],
                    compare: Callable) -> dict:
    """Состояние MCP для окна «Обновления», чипа шапки и раздела «MCP-сервер».

    ``state``: ``not_running`` -- живых процессов нет (перезапуск не нужен: MCP поднимется
    новой версией при открытии хоста); ``stale`` -- хотя бы один процесс работает версией
    старее установленной; ``running`` -- все процессы актуальны (или установленная неизвестна).
    """
    hosts: list = []
    stale: list = []
    for item in processes:
        label = item.get("host_label") or UNKNOWN_HOST
        if label not in hosts:
            hosts.append(label)
        version = item.get("version") or ""
        if installed_version and version and compare(installed_version, version) > 0:
            stale.append({"host": label, "version": version, "pid": item.get("pid")})
    if not processes:
        state = "not_running"
    elif stale:
        state = "stale"
    else:
        state = "running"
    return {
        "state": state,
        "count": len(processes),
        "hosts": hosts,
        "stale": stale,
        "running_version": (stale[0]["version"] if stale
                            else (processes[0].get("version") if processes else None)),
        "running_started_at": (processes[-1].get("started_at") if processes else None),
    }


def stop_processes(processes: list, *, stopper: Callable = None) -> dict:
    """Завершить процессы MCP по живым маркерам (кнопка «Перезапустить MCP»).

    Хост поднимет MCP заново при следующем вызове инструмента; если не поднимает -- хост
    перезапускают. Дерево процессов не трогается: у MCP могут быть фоновые задачи. -> {stopped,
    failed}."""
    stopper = stopper or (lambda pid: stop(pid, timeout=5.0, tree=False))
    stopped, failed = [], []
    for item in processes:
        pid = item.get("pid")
        try:
            ok = bool(stopper(int(pid)))
        except Exception:  # noqa: BLE001 - один упрямый процесс не роняет остальные
            ok = False
        (stopped if ok else failed).append(pid)
    for pid in stopped:
        try:
            (runtime_dir() / f"{int(pid)}.json").unlink()
        except (OSError, TypeError, ValueError):
            pass
    return {"stopped": stopped, "failed": failed}
