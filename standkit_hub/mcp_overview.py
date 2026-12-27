"""Раздел настроек «MCP-сервер»: где работает MCP, к каким хостам он подключён.

Источники:

* живые процессы MCP -- маркеры процессов (``standkit_companion.mcp_runtime``, если пакет
  канала рядом; без него -- пустой список и пометка «нет данных»);
* хосты и их конфиги -- CLI BPMkit: ``setup detect-clients --snippets --remote-url <адрес>``.
  Пути и форматы конфигов знает только мастер установки, диспетчер их не дублирует. Старый
  CLI без поля ``bpmkit`` -- колонка «Подключён» пишет «неизвестно»;
* подключение по сети -- настройки удалённого режима диспетчера (``remote_mode``).

Ответ CLI кэшируется: запуск exe стоит секунды, а раздел перечитывается при каждом открытии.
Токен подключения по сети в ответ не попадает никогда: фрагменты конфига несут заглушку
``<токен>``, само значение отдаёт только отдельная кнопка (``reveal_token``).
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional
from urllib.parse import urlsplit, urlunsplit

from . import license_api
from .config import HubConfig
from .remote_mode import connection_url, default_cli_runner

__all__ = ["hosts", "processes", "overview", "restart", "reveal_token", "invalidate"]

#: Сколько живёт ответ detect-clients, секунд.
_HOSTS_TTL_S = 60.0
#: Таймаут запуска CLI для списка хостов (холодный старт под нагрузкой -- больше минуты).
_HOSTS_TIMEOUT_S = 120.0
#: Таймаут чтения токена (кнопка «Скопировать токен»).
_TOKEN_TIMEOUT_S = 120.0

#: Сколько ждём ответ ``/healthz`` сервера, к которому подключён хост, секунд.
_SERVER_TIMEOUT_S = 4.0
_HEALTH_MAX_BYTES = 256 * 1024

_CACHE: dict = {}
_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()


def invalidate() -> None:
    """Сбросить кэш списка хостов (кнопка «Обновить» раздела)."""
    with _LOCK:
        _CACHE.clear()


def _cli(config: HubConfig) -> Optional[list]:
    try:
        cli = license_api.find_cli(config.companion)
    except Exception:  # noqa: BLE001
        return None
    return list(cli) if cli else None


def _parse_json(text: str) -> Optional[dict]:
    text = (text or "").strip()
    if not text:
        return None
    start = text.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(text[start:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def hosts(config: HubConfig, *, runner: Optional[Callable] = None, force: bool = False) -> dict:
    """Список хостов от CLI BPMkit: ``{ok, clients: [...], error}``. Не бросает."""
    cli = _cli(config)
    if not cli:
        return {"ok": False, "clients": [],
                "error": "Не найден BPMkit.exe: укажите путь в Настройки, «Основные», «CLI BPMkit»."}
    url = connection_url(config)
    key = (tuple(cli), url)
    asked = time.monotonic()
    # Один процесс CLI за раз: второй запрос дожидается первого и берёт его ответ.
    with _RUN_LOCK:
        with _LOCK:
            hit = _CACHE.get(key)
        if hit and (hit[0] >= asked or (not force and time.monotonic() - hit[0] < _HOSTS_TTL_S)):
            return hit[1]
        return _hosts_from_cli(cli, url, key, runner or default_cli_runner)


def _hosts_from_cli(cli: list, url: str, key: tuple, run: Callable) -> dict:
    try:
        rc, out, err = run(list(cli) + ["setup", "detect-clients", "--snippets",
                                        "--remote-url", url], None, _HOSTS_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "clients": [], "error": f"CLI BPMkit не ответил: {exc}"}
    data = _parse_json(out)
    if rc != 0 and data is None:
        # Старый CLI не знает --snippets: список хостов без фрагментов.
        try:
            rc, out, err = run(list(cli) + ["setup", "detect-clients"], None, _HOSTS_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "clients": [], "error": f"CLI BPMkit не ответил: {exc}"}
        data = _parse_json(out)
    if not data or not isinstance(data.get("clients"), list):
        text = (err or out or "").strip().splitlines()
        return {"ok": False, "clients": [],
                "error": "CLI BPMkit не вернул список хостов" + (f": {text[-1]}" if text else ".")}
    clients = [_client_row(c) for c in data["clients"] if isinstance(c, dict)]
    _add_server_versions(clients)
    result = {"ok": True, "clients": clients, "error": None}
    with _LOCK:
        _CACHE[key] = (time.monotonic(), result)   # срок -- от конца, а не от начала запуска
    return result


def _health_url(mcp_url: str) -> str:
    """``https://хост/префикс/dev/mcp`` -> ``https://хост/префикс/healthz``; чужое -- ""."""
    try:
        parts = urlsplit(str(mcp_url or "").strip())
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    path = parts.path.rstrip("/")
    for tail in ("/dev/mcp", "/mcp"):
        if path.endswith(tail):
            netloc = parts.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parts.scheme, netloc, path[:-len(tail)] + "/healthz", "", ""))
    return ""


def server_version(mcp_url: str) -> dict:
    """Отвечает ли сервер, к которому подключён хост: ``{ok, version}``. Без токена."""
    url = _health_url(mcp_url)
    if not url:
        return {"ok": False, "version": ""}
    try:
        with urllib.request.urlopen(url, timeout=_SERVER_TIMEOUT_S) as resp:
            data = json.loads(resp.read(_HEALTH_MAX_BYTES).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - нет связи, TLS, не JSON: сервер не ответил
        return {"ok": False, "version": ""}
    version = data.get("version") if isinstance(data, dict) else ""
    return {"ok": True, "version": str(version or "")[:64]}


def _add_server_versions(clients: list) -> None:
    """``server`` у хостов, подключённых по сети: версия из ответа сервера, а не из маркера
    процесса -- локального процесса MCP у них нет."""
    rows = [c for c in clients if c["registered"] is True and c["transport"] == "remote"
            and _health_url(c["url"])]
    urls = sorted({c["url"] for c in rows})
    if not urls:
        return
    with ThreadPoolExecutor(max_workers=min(8, len(urls))) as pool:
        answers = dict(zip(urls, pool.map(server_version, urls)))
    for row in rows:
        row["server"] = answers[row["url"]]


def _client_row(item: dict) -> dict:
    state = item.get("bpmkit") if isinstance(item.get("bpmkit"), dict) else None
    snippets = item.get("snippets") if isinstance(item.get("snippets"), dict) else {}
    return {
        "id": str(item.get("name") or ""),
        "label": str(item.get("label") or item.get("name") or ""),
        "found": bool(item.get("found")),
        "config": str(item.get("config") or ""),
        "writable": bool(item.get("writable")),
        "ui_only": bool(item.get("ui_only")),
        "note": str(item.get("note") or ""),
        # None -- неизвестно (старый CLI или конфиг правится только в интерфейсе приложения).
        "registered": state.get("registered") if state else None,
        "transport": (state or {}).get("transport") or "",
        "url": (state or {}).get("url") or "",
        "snippet_stdio": str(snippets.get("stdio") or ""),
        "snippet_remote": str(snippets.get("remote") or ""),
    }


def processes() -> Optional[list]:
    """Живые процессы MCP либо None (пакета канала рядом нет -- считать нечем)."""
    try:
        from standkit_companion import mcp_runtime
    except Exception:  # noqa: BLE001
        return None
    try:
        return mcp_runtime.live_processes()
    except Exception:  # noqa: BLE001
        return []


def overview(config: HubConfig, *, force: bool = False, runner: Optional[Callable] = None,
             remote_status: Optional[dict] = None) -> dict:
    """Ответ ``GET /api/mcp/overview``."""
    procs = processes()
    return {
        "processes": procs if procs is not None else [],
        "processes_known": procs is not None,
        "hosts": hosts(config, runner=runner, force=force),
        "remote": {
            "url": connection_url(config),
            "running": bool((remote_status or {}).get("running")),
            "token_present": (remote_status or {}).get("token_present"),
            "token_state": (remote_status or {}).get("token_state"),
            "token_ref": str(config.remote_token_ref or ""),
        },
    }


def restart() -> dict:
    """Завершить процессы MCP по живым маркерам (``POST /api/mcp/restart``)."""
    try:
        from standkit_companion import mcp_runtime
    except Exception:  # noqa: BLE001
        return {"ok": False, "stopped": [], "failed": [],
                "message": "Процессы MCP не видны: нет модуля канала обновлений."}
    procs = mcp_runtime.live_processes()
    if not procs:
        return {"ok": True, "stopped": [], "failed": [],
                "message": "MCP не запущен: перезапускать нечего. Он запустится, когда вы "
                           "откроете ИИ-хост с BPMkit."}
    result = mcp_runtime.stop_processes(procs)
    failed = result["failed"]
    message = (f"Завершено процессов MCP: {len(result['stopped'])}. Хост поднимет MCP при "
               "следующем вызове; если не поднимает, перезапустите хост.")
    if failed:
        message += f" Не удалось завершить: {', '.join(str(p) for p in failed)}."
    return {"ok": not failed, **result, "message": message}


def reveal_token(config: HubConfig, *, runner: Optional[Callable] = None) -> tuple:
    """Значение токена подключения по сети для буфера обмена: ``(ok, значение|сообщение)``.

    Значение читает CLI BPMkit (``setup secrets get <ref>``) -- то хранилище, из которого его
    берёт serve-http. Не логируется."""
    ref = str(config.remote_token_ref or "").strip()
    if not ref:
        return False, "Не задана ссылка на токен (remote_token_ref)."
    cli = _cli(config)
    if not cli:
        return False, "Не найден BPMkit.exe: укажите путь в Настройки, «Основные», «CLI BPMkit»."
    run = runner or default_cli_runner
    try:
        rc, out, _err = run(list(cli) + ["setup", "secrets", "get", ref], None, _TOKEN_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        return False, f"CLI BPMkit не ответил: {exc}"
    lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if rc == -1:
        return False, f"Токен прочитать не удалось: {(_err or '').strip() or 'CLI BPMkit не ответил'}"
    if rc != 0 or not lines:
        return False, ("Токен подключения по сети не задан: создайте его в подразделе "
                       "«Подключение по сети».")
    return True, lines[-1]
