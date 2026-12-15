"""Где работает MCP и колонки таблицы стендов.

* живые процессы MCP по маркерам ``mcp_runtime.d/<pid>.json``: умерший и повторно выданный pid
  не в счёт, плашка «перезапустите» только при живом процессе старой версии;
* раздел «MCP-сервер»: список хостов от CLI BPMkit, токен по кнопке;
* стенд BPMkit Server (``transport=server``) не читается как локальный, удалённые без агента
  опрашиваются редко.
"""
from __future__ import annotations

import json
from pathlib import Path

from standkit import health
from standkit.models import ProbeState, Stand, Transport
from standkit.registry import Registry
from standkit_companion import mcp_runtime
from standkit_companion.state import CompanionState
from standkit_hub import client as client_module
from standkit_hub import mcp_overview
from standkit_hub.config import HubConfig


def _marker(directory: Path, pid: int, version: str, host: str = "",
            started: str = "2026-12-15T10:00:00Z") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, "version": version, "started_at": started,
                                "host": host, "transport": "stdio"}), encoding="utf-8")
    return path


def test_live_processes_keep_alive_drop_dead_and_reused_pids(tmp_path):
    rdir = tmp_path / "mcp_runtime.d"
    _marker(rdir, 101, "1.5.160", host="claude-ai")
    dead = _marker(rdir, 102, "1.5.150", host="cursor-vscode")
    _marker(rdir, 103, "1.5.150", host="claude-code")
    (tmp_path / "mcp_runtime.json").write_text(json.dumps(
        {"pid": 104, "version": "1.5.100", "started_at": "2026-12-15T09:00:00Z"}),
        encoding="utf-8")
    started = 1797328800.0  # 2026-12-15T10:00:00Z
    created = {101: started - 3, 103: started + 3600, 104: started - 3600 - 5}
    procs = mcp_runtime.live_processes(
        directory=rdir, alive=lambda pid: pid in created,
        create_time=lambda pid: created.get(pid))
    by_pid = {p["pid"]: p for p in procs}
    assert set(by_pid) == {101, 104}  # 102 умер, у 103 pid выдан другому процессу
    assert by_pid[101]["host_label"] == "Claude Desktop"
    assert by_pid[101]["host_id"] == "claude_desktop"
    assert by_pid[104]["host_label"] == mcp_runtime.UNKNOWN_HOST
    assert not dead.exists(), "маркер умершего процесса удаляется при чтении"


def test_restart_needed_only_for_live_process_of_old_version(tmp_path):
    state = CompanionState(tmp_path / "companion-state.json")
    rel = state.releases
    rel["current"] = {"version": "1.5.160", "applied_at": "2026-12-15T09:00:00Z"}
    rel["restart_required"] = True
    rel["running_version"] = "1.5.150"  # маркер умершего процесса прежней версии

    nobody = state.summary(mcp_processes=[])["releases"]
    assert nobody["restart_required"] is False
    assert nobody["mcp_runtime"]["state"] == "not_running"

    old = [{"pid": 7, "version": "1.5.150", "host_label": "Cursor", "host_id": "cursor"}]
    stale = state.summary(mcp_processes=old)["releases"]
    assert stale["restart_required"] is True
    assert stale["mcp_runtime"]["stale"] == [{"host": "Cursor", "version": "1.5.150", "pid": 7}]

    fresh = [{"pid": 8, "version": "1.5.160", "host_label": "Claude Desktop"}]
    ok = state.summary(mcp_processes=fresh)["releases"]
    assert (ok["restart_required"], ok["mcp_runtime"]["state"],
            ok["mcp_runtime"]["hosts"]) == (False, "running", ["Claude Desktop"])


def test_mcp_overview_hosts_from_cli_and_token_by_button(tmp_path):
    mcp_overview.invalidate()
    cfg = HubConfig(registry_path=str(tmp_path / "projects.json"))
    calls = []

    def runner(argv, env, timeout):
        calls.append(argv)
        if "detect-clients" in argv:
            return 0, json.dumps({"ok": True, "clients": [{
                "name": "cursor", "label": "Cursor", "found": True,
                "bpmkit": {"registered": True, "transport": "stdio", "url": ""},
                "snippets": {"stdio": "{\"mcpServers\": {}}",
                             "remote": "Authorization: Bearer <токен>"}}]}), ""
        return 0, "tok-value\n", ""

    import standkit_hub.license_api as license_api
    orig = license_api.find_cli
    license_api.find_cli = lambda settings: ["BPMkit.exe"]
    try:
        hosts = mcp_overview.hosts(cfg, runner=runner)
        assert mcp_overview.hosts(cfg, runner=runner) is hosts, "ответ CLI кэшируется"
        ok, token = mcp_overview.reveal_token(cfg, runner=runner)
    finally:
        license_api.find_cli = orig
        mcp_overview.invalidate()
    row = hosts["clients"][0]
    assert (row["id"], row["registered"], row["transport"]) == ("cursor", True, "stdio")
    assert "<токен>" in row["snippet_remote"]
    assert calls[0][-2:] == ["--remote-url", "http://127.0.0.1:8766/mcp"]
    assert (ok, token) == (True, "tok-value")
    assert calls[-1][-3:] == ["secrets", "get", cfg.remote_token_ref]


def test_server_stand_is_not_local_and_remote_probe_is_rare(tmp_path, monkeypatch):
    stand = Stand.from_dict("ast", {"transport": "server",
                                    "server_url": "https://srv.example/",
                                    "server_stand": "ast"})
    local = Stand.from_dict("loc", {})
    assert stand.transport == Transport.SERVER and stand.web_url() is None
    assert stand.server_url() == "https://srv.example"
    assert local.transport == Transport.LOCAL

    probes = []

    def fake_probe(url, **kw):
        probes.append(url)
        return health.HttpProbeResult(ok=True)
    monkeypatch.setattr(health, "http_probe", fake_probe)
    client_module.clear_remote_cache()
    registry = Registry(path=tmp_path / "projects.json", stands={"ast": stand})
    fed = client_module.FederatedClient(registry)
    first = fed.status_all()["ast"]
    second = fed.status_all()["ast"]
    assert probes == ["https://srv.example/healthz"], "второй опрос берёт кэш"
    assert (first.process, first.db, first.http) == (
        ProbeState.SKIPPED, ProbeState.SKIPPED, ProbeState.OK)
    assert second.details.get("checked_at")
    fed.probe_now("ast")
    assert len(probes) == 2, "кнопка «Обновить» проверяет мимо кэша"
    client_module.clear_remote_cache()
