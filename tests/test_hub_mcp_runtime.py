"""Где работает MCP и колонки таблицы стендов.

* живые процессы MCP по маркерам ``mcp_runtime.d/<pid>.json``: умерший и повторно выданный pid
  не в счёт, плашка «перезапустите» только при живом процессе старой версии;
* раздел «MCP-сервер»: список хостов от CLI BPMkit, токен по кнопке;
* стенд BPMkit Server (``transport=server``) не читается как локальный, удалённые без агента
  опрашиваются редко.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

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


_APP_JS = Path(mcp_overview.__file__).parent / "web" / "app.js"
NODE = shutil.which("node")


def _js_function(js: str, name: str) -> str:
    """Текст функции app.js по имени (пусто -- функции нет)."""
    match = re.search(rf"^  (?:async )?function {name}\(.*?^  }}\n", js, re.M | re.S)
    return match.group(0) if match else ""


def _run_pane(tmp_path, scenario: str) -> dict:
    """Настоящие функции раздела «MCP-сервер» и чипа из app.js в node с заглушками DOM и API."""
    if NODE is None:
        pytest.skip("node недоступен в этой среде")
    js = _APP_JS.read_text(encoding="utf-8")
    names = ("releasesBlock", "parseVersion", "compareVersions", "pluralRu", "inHosts",
             "mcpRuntimeView", "staleHosts", "licensePending", "licenseUnknownText", "mcpRuntimeFromProcesses", "currentMcpRuntime", "mcpChipModel",
             "renderMcpChip", "setMcpCard", "renderMcpPane", "refreshMcpOverview",
             "refreshMcpSection", "refreshCompanionStatus", "setupMcpPane", "selectSettingsPane")
    seq = re.findall(r"^  let (?:mcpDataSeq|companionStatusSeq|mcpOverviewSeq) = 0;$", js, re.M)
    stubs = """
const els = {};
const byId = (id) => els[id] || (els[id] = { textContent: "", className: "", hidden: false,
  title: "", listeners: {}, addEventListener(n, f) { this.listeners[n] = f; } });
const document = { querySelectorAll: () => [], querySelector: () => null };
let lastLicense = null, lastCompanionStatus = null, lastMcpOverview = null;
let mcpOverviewBusy = false;
const LICENSE_STATE_LABELS = {}, LICENSE_CHANNEL_STATUSES = [];
const renderMcpHosts = () => {}, refreshRemoteStatus = () => {}, describeApiError = String;
const server = { procs: [], hang: false };
const calls = [];
const statusBody = () => ({ state: { releases: { current_version: "1.5.207", mcp_runtime: {
  state: server.procs.length ? "running" : "not_running", count: server.procs.length,
  hosts: server.procs.map((p) => p.host_label), stale: [], processes: server.procs.slice(),
  running_version: server.procs.length ? server.procs[0].version : null } } } });
const apiSend = async () => { server.procs = []; server.hang = true; return { message: "" }; };
const setButtonBusy = () => {}, clearButtonBusy = () => {};
const apiGet = async (path) => { calls.push(path);
  // overview с истёкшим кэшем ждёт CLI: ответа нет
  if (server.hang && path.startsWith("/api/mcp/overview")) await new Promise(() => {});
  return path.startsWith("/api/mcp/overview")
    ? { processes: server.procs.slice(), processes_known: true } : statusBody(); };
// Как настоящий renderCompanionStatus: запоминает статус и перерисовывает чип и раздел.
function renderCompanionStatus(status, asked) {
  lastCompanionStatus = status;
  if (typeof companionStatusSeq !== "undefined") companionStatusSeq = asked || ++mcpDataSeq;
  renderMcpPane(); renderMcpChip();
}
const tick = () => new Promise((r) => setTimeout(r, 5));
const shown = () => ({ card: byId("mcp-running").textContent, chip: byId("mcp-chip-text").textContent });
const cursor = { pid: 7, version: "1.5.207", host_label: "Cursor", host_id: "cursor" };
"""
    script = "\n".join([stubs, *seq, *(_js_function(js, n) for n in names),
                        "(async () => {", scenario, "})();"])
    path = tmp_path / "pane.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_pane_and_chip_take_fresher_overview_than_polled_status(tmp_path):
    """Хост запущен после опроса статуса -- свежий overview главнее прошлого статуса."""
    real = _js_function(_APP_JS.read_text(encoding="utf-8"), "renderCompanionStatus")
    out = _run_pane(tmp_path, real.replace("renderCompanionStatus", "realRender", 1) + """
  await refreshCompanionStatus({ quiet: true });
  server.procs = [cursor];
  await refreshMcpOverview(false);
  const fresh = shown();
  server.procs = [];
  await refreshCompanionStatus({ quiet: true });
  const later = shown();
  const applied = lastCompanionStatus;
  try { realRender({ late: true }, 1); } catch (e) { /* дальше первых строк не идём */ }
  console.log(JSON.stringify({ fresh, later, keptNewer: lastCompanionStatus === applied }));
""")
    assert out["fresh"] == {"card": "1.5.207", "chip": "MCP 1.5.207 · работает в 1 хосте"}
    # более поздний статус канала в свою очередь главнее прежнего overview
    assert out["later"] == {"card": "не запущен", "chip": "MCP 1.5.207 · не запущен"}
    assert out["keptNewer"], "поздно пришедший старый ответ статуса не затирает новый"


def test_opening_section_and_refresh_button_ask_processes_anew(tmp_path):
    """Открытие раздела и «Обновить» спрашивают процессы заново, а не ждут опроса."""
    out = _run_pane(tmp_path, """
  await refreshCompanionStatus({ quiet: true });
  server.procs = [cursor];
  selectSettingsPane("mcp"); await tick();
  const opened = shown();
  setupMcpPane(); server.procs = []; calls.length = 0;
  byId("mcp-hosts-refresh-btn").listeners.click(); await tick();
  const after = shown(), asked = calls.slice().sort();
  server.procs = [cursor]; await refreshCompanionStatus({ quiet: true });
  byId("mcp-restart-btn").listeners.click(); await tick();
  console.log(JSON.stringify({ opened, after, calls: asked, restarted: shown() }));
""")
    assert out["opened"]["card"] == "1.5.207"
    assert out["after"]["chip"] == "MCP 1.5.207 · не запущен"
    assert out["calls"] == ["/api/companion/status", "/api/mcp/overview?force=1"]
    # после «Перезапустить MCP» завершённый процесс не висит, пока overview ждёт CLI
    assert out["restarted"]["card"] == "не запущен"


def test_pane_groups_processes_and_folds_other_hosts(tmp_path):
    """Два процесса старой версии -- одна фраза и одна строка; ненайденные хосты свёрнуты."""
    js = _APP_JS.read_text(encoding="utf-8")
    real = "".join(_js_function(js, n) for n in ("renderMcpHosts", "hostNowCell",
                                                 "hostConnectedCell", "hostBlockTarget"))
    out = _run_pane(tmp_path, real.replace("renderMcpHosts(", "realHosts(", 1) + """
  const escapeHtml = String, escapeAttr = String; let mcpOtherHostsOpen = false;
  els["mcp-hosts-tbody"] = { innerHTML: "", querySelectorAll: () => [] };
  const old = (pid) => ({ pid, version: "1.5.162", host_label: "Claude Desktop", host_id: "claude_desktop" });
  const procs = [old(1), old(2)];
  const rt = mcpRuntimeFromProcesses(procs, "1.5.163");
  const host = (id, label, more) => Object.assign({ id, label, found: false, registered: false,
    transport: "", url: "", snippet_stdio: "x" }, more);
  lastMcpOverview = { hosts: { clients: [host("claude_desktop", "Claude Desktop", { found: true, registered: true }),
    host("dsh", "DeepSeek Harness", { found: true, registered: true, transport: "remote",
      url: "https://srv.example/dev/mcp", server: { ok: true, version: "1.5.160" } }),
    host("cursor", "Cursor", { registered: true, transport: "remote",
      url: "https://off.example/dev/mcp", server: { ok: false, version: "" } }),
    host("koda", "Koda"), host("trae", "Trae")] } };
  realHosts(procs, "1.5.163"); const folded = els["mcp-hosts-tbody"].innerHTML;
  mcpOtherHostsOpen = true; realHosts(procs, "1.5.163");
  console.log(JSON.stringify({ line: mcpRuntimeView({ mcp_runtime: rt, current_version: "1.5.163" }).line,
    folded, open: els["mcp-hosts-tbody"].innerHTML }));
""")
    assert out["line"] == ("Claude Desktop: работает 1.5.162 (2 процесса), установлена 1.5.163 "
                           "— перезапустите хост")
    folded = out["folded"]
    assert folded.count("работает 1.5.162") == 1 and "(2 процесса, старая)" in folded
    assert "да, BPMkit Server srv.example" in folded and "сервер 1.5.160" in folded
    assert "сервер не отвечает" in folded
    assert "Другие хосты (2)" in folded and "Koda" not in folded
    assert "Блок для Koda" in out["open"] and "Блок для Trae" in out["open"]


def test_overview_asks_remote_server_version_without_token(monkeypatch):
    """Версия хоста, подключённого к BPMkit Server, -- из /healthz самого сервера."""
    asked = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _limit):
            return b'{"status": "ok", "version": "1.5.160"}'

    def fake_open(url, timeout=None):
        asked.append(url)
        if "off.example" in url:
            raise OSError("нет связи")
        return _Resp()

    monkeypatch.setattr(mcp_overview.urllib.request, "urlopen", fake_open)
    rows = [{"registered": True, "transport": "remote", "url": url} for url in (
        "https://srv.example/bpm/dev/mcp", "https://off.example/dev/mcp", "file:///etc/mcp")]
    mcp_overview._add_server_versions(rows)
    assert rows[0]["server"] == {"ok": True, "version": "1.5.160"}
    assert rows[1]["server"] == {"ok": False, "version": ""} and "server" not in rows[2]
    assert sorted(asked) == ["https://off.example/healthz", "https://srv.example/bpm/healthz"]
