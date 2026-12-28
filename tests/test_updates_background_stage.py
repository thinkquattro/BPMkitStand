# -*- coding: utf-8 -*-
"""Окно «Обновления»: проверка не держит кнопки, скачивание идёт в фоне и обязано
завершаться.

* «Проверить обновления» возвращает итог проверки сразу, подготовка найденной версии уходит
  в фоновый поток, ход виден в `status()["staging"]`, повторное «Скачать» не стартует второе;
* скачивание без сети кончается ошибкой с причиной не позже общего «пустого» бюджета;
* окно показывает ход по `status.staging`, а «Скачать» остаётся доступной после проверки.
"""
from __future__ import annotations

import threading
import time
import urllib.error
from pathlib import Path

import pytest

import standkit_companion.__main__ as cli_module
import standkit_companion.backend as backend_module
import standkit_companion.releases as releases_module
from standkit_companion.backend import BackendClient
from standkit_companion.errors import ChannelError
from standkit_hub import server as server_module
from tests.test_companion_runner import (
    Recorder, make_runner, patch_cycles, settings_all_on,
)

APP_JS = Path(server_module.__file__).parent / "web" / "app.js"


class _Gate:
    """Заглушка `releases.stage`: стоит, пока тест не откроет, и возвращает результат."""

    def __init__(self, log, error=None):
        self.log = log
        self.error = error
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.log.append("stage")
        self.started.set()
        assert self.release.wait(10.0)
        if self.error is not None:
            raise self.error
        return {"staged": True}


class TestBackgroundStage:
    def test_check_update_returns_before_download_and_status_shows_progress(
            self, tmp_path, monkeypatch):
        """проверка не ждёт скачивания; «Скачать» не стартует второе."""
        log: list = []
        gate = _Gate(log)
        patch_cycles(monkeypatch, log,
                     releases_check=Recorder("releases", log, result={
                         "available": True, "target": "0.310.0", "latest": "0.310.0"}),
                     releases_stage=gate)
        r = make_runner(tmp_path, settings_all_on())

        result = r.run_action("check_update")  # вернулась, хотя скачивание ещё стоит

        assert result["available"] is True and result["staged"] is None
        assert result["staging"]["running"] is True
        assert gate.started.wait(5.0)
        status = r.status()
        assert status["staging"]["running"] is True and status["staging"]["version"] == "0.310.0"
        assert status["actions"]["stage_update"] is True, "«Скачать» не гаснет на время скачивания"
        again = r.run_action("stage_update")
        assert again["reason"] == "staging_in_progress" and gate.calls == 1

        gate.release.set()
        done = r.wait_background_stage(10.0)
        assert done["running"] is False and done["error"] is None

    def test_background_stage_failure_is_reported_with_reason(self, tmp_path, monkeypatch):
        log: list = []
        boom = ChannelError("Сети нет", kind="offline")
        gate = _Gate(log, error=boom)
        gate.release.set()
        patch_cycles(monkeypatch, log,
                     releases_check=Recorder("releases", log, result={
                         "available": True, "target": "0.310.0", "latest": "0.310.0"}),
                     releases_stage=gate)
        r = make_runner(tmp_path, settings_all_on())

        r.run_action("check_update")
        done = r.wait_background_stage(10.0)

        assert done["running"] is False
        assert done["error"]["kind"] == "offline"
        assert r.status()["staging"]["error"]["kind"] == "offline"


_BUTTONS = ("check_update", "stage_update", "stage_installer", "sync_patterns", "stage_hub",
            "stage_skills", "apply_installer", "apply_update", "apply_hub", "rollback")


def _press(runner, action):
    out: dict = {}
    thread = threading.Thread(target=lambda: out.update(res=runner.run_action(action)),
                              daemon=True)
    thread.start()
    thread.join(3.0)
    assert not thread.is_alive(), f"{action} ждёт конца скачивания"
    return out["res"]


class TestScheduledDownload:
    @pytest.mark.parametrize("mode", ["notify", "auto"])
    def test_planned_download_is_visible_and_buttons_answer_at_once(
            self, tmp_path, monkeypatch, mode):
        """плановый цикл качает под замком прогонов: ход виден, кнопки не виснут."""
        log: list = []
        gate = _Gate(log)
        patch_cycles(monkeypatch, log,
                     releases_check=Recorder("releases", log, result={
                         "available": True, "target": "0.310.0", "latest": "0.310.0"}),
                     releases_stage=gate)
        if mode == "auto":  # `autoupdate` сперва берёт установщик -- на нём и стоим
            monkeypatch.setattr(releases_module, "stage_installer", gate)
        r = make_runner(tmp_path, settings_all_on(update_mode=mode))
        tick = threading.Thread(target=r.run_due, daemon=True)

        tick.start()
        assert gate.started.wait(5.0), "плановый прогон не дошёл до скачивания"

        status = r.status()["staging"]
        assert status["running"] is True and status["version"] == "0.310.0"
        for action in _BUTTONS:
            assert _press(r, action)["reason"] == "staging_in_progress", action
        assert gate.calls == 1

        gate.release.set()
        tick.join(10.0)
        assert not tick.is_alive()
        assert r.status()["staging"]["running"] is False


class TestCliWaitsForDownload:
    def test_cli_check_update_waits_for_background_download(self, monkeypatch, capsys):
        """CLI-процесс не имеет права выйти раньше фонового скачивания."""
        calls: list = []

        class _Runner:
            def run_action(self, action):
                return {"available": True, "signed": True, "latest": "0.310.0",
                        "staging": {"running": True}}

            def wait_background_stage(self, timeout):
                calls.append(timeout)
                return {"running": False, "error": {"message": "Сети нет"}}

        monkeypatch.setattr(cli_module, "build_runner", lambda path: _Runner())
        monkeypatch.setattr(cli_module, "_config_path", lambda args: None)

        assert cli_module._cmd_check_update(None) == 0
        assert calls == [None]
        assert "Сети нет" in capsys.readouterr().out


class TestDownloadCeiling:
    def test_download_without_network_fails_with_reason_within_budget(
            self, tmp_path, monkeypatch):
        """оборванный поток и мёртвая сеть не держат «Скачиваем…» дольше бюджета."""
        clock = {"now": 0.0}
        monkeypatch.setattr(backend_module, "_monotonic", lambda: clock["now"])
        monkeypatch.setattr(backend_module, "_sleep",
                            lambda secs: clock.__setitem__("now", clock["now"] + secs))
        seen: list = []

        class _Dead:
            def open(self, req, timeout=None):
                seen.append(timeout)
                clock["now"] += float(timeout)  # каждая попытка ждёт весь свой таймаут
                raise urllib.error.URLError("нет сети")

        client = BackendClient("https://publisher.example", "ENV", timeout=5.0, opener=_Dead())
        with pytest.raises(ChannelError) as info:
            client.download("/v1/content/installer/latest", tmp_path / "a.part")

        assert info.value.kind == "offline" and str(info.value)
        assert clock["now"] <= backend_module.DOWNLOAD_DRY_BUDGET_S + 1.0
        assert seen[0] <= backend_module.DOWNLOAD_DRY_BUDGET_S

        # сеть пропала ПОСРЕДИ файла: простой сокета входит в те же 60 с от последнего байта
        clock["now"] = 0.0

        class _Half:
            status = 200
            headers = {"Content-Length": "10"}
            sent = False

            def read1(self, _n):
                if not self.sent:
                    self.sent = True
                    return b"abc"
                clock["now"] += backend_module.DOWNLOAD_IDLE_TIMEOUT_S
                raise OSError("timed out")

            def close(self):
                pass

        half = _Half()

        class _Opener:
            def open(self, req, timeout=None):
                return half  # данные были один раз, дальше -- тишина

        client = BackendClient("https://publisher.example", "ENV", timeout=5.0, opener=_Opener())
        with pytest.raises(ChannelError) as info:
            client.download("/v1/content/installer/latest", tmp_path / "b.part")
        assert info.value.kind == "offline" and str(info.value)
        assert clock["now"] <= backend_module.DOWNLOAD_DRY_BUDGET_S + 1.0


class TestWindowShowsStaging:
    def test_app_js_renders_staging_without_blocking_buttons(self):
        js = APP_JS.read_text(encoding="utf-8")
        assert "function renderStagingProgress(status)" in js
        assert "renderStagingProgress(status);" in js, "ход рисуется при каждом статусе"
        assert "status.staging" in js or "status && status.staging" in js
        assert "staging_in_progress" in js, "повторное «Скачать» получает понятный ответ"
        # прогресс опрашивается таймером, а не удерживает companionBusy
        block = js.split("function renderStagingProgress(status)")[1].split("/** Итог")[0]
        assert "companionBusy = true" not in block and "STAGING_POLL_MS" in block


class TestManualDownloadInBackground:
    @pytest.mark.parametrize("action", ["stage_update", "stage_installer"])
    def test_manual_download_answers_at_once_and_reports_outcome(
            self, tmp_path, monkeypatch, action):
        """«Скачать», «Докачать», «Скачать установщик» не ждут файла внутри запроса."""
        log: list = []
        gate = _Gate(log)
        patch_cycles(monkeypatch, log)
        monkeypatch.setattr(releases_module, action.replace("_update", ""), gate)
        r = make_runner(tmp_path, settings_all_on())
        r._state.releases["known_latest"] = "0.310.0"

        reply = r.run_action(action, background=True)
        assert reply["reason"] == "staging_started" and reply["staging"]["version"] == "0.310.0"
        assert gate.started.wait(5.0) and r.status()["staging"]["running"] is True
        assert r.run_action(action, background=True)["reason"] == "staging_in_progress"
        gate.release.set()
        done = r.wait_background_stage(10.0)
        assert done["running"] is False and done["error"] is None and gate.calls == 1

        gate.error = ChannelError("Сети нет", kind="offline")
        r.run_action(action, background=True)
        assert r.wait_background_stage(10.0)["error"]["kind"] == "offline"


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_offline_note_rechecks_and_clears_itself(tmp_path):
    """Нет связи -> повтор каждые 20 с; связь вернулась -> надпись снята, итог показан."""
    import json
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    js = APP_JS.read_text(encoding="utf-8")
    names = ("isOfflineError", "scheduleOfflineRecheck", "stopOfflineRecheck", "offlineRecheck",
             "checkUpdateOutcomeText")
    script = "\n".join([
        "const OFFLINE_RECHECK_MS = 20000; let offlineRecheckTimer = null, offlineNoteShown = false;",
        "let open = true, companionBusy = false, stagingSeenRunning = false, replies = [], timers = [];",
        "const setTimeout = (f, ms) => { timers.push([f, ms]); return timers.length; };",
        "const clearTimeout = () => { timers = []; };",
        "const els = {}; const byId = (id) => els[id] || (els[id] = {textContent: ''});",
        "const updatesDialogIsOpen = () => open, licenseChannelOk = () => true, isNetworkError = () => false;",
        "const setNote = (n, t) => { n.textContent = t; }, describeApiError = (e) => e.message;",
        "const COMPANION_ACTION_PATHS = {check_update: '/check'}; const rendered = [];",
        "const renderCompanionStatus = (s) => rendered.push(s), refreshPatternsStats = () => {};",
        "const apiSend = async () => { const r = replies.shift(); if (r instanceof Error) throw r; return r; };",
        "const offline = () => Object.assign(new Error('Бэкенд недоступен'), {data: {kind: 'offline'}});",
        *(_extract_function(js, n) for n in names),
        "const fire = async () => { const [f, ms] = timers.shift(); await f(); return ms; };",
        "(async () => { const out = {};",
        "  byId('updates-error').textContent = 'Бэкенд недоступен'; scheduleOfflineRecheck(); scheduleOfflineRecheck();",
        "  out.one = timers.length; replies = [offline(), {result: {available: false}, status: {s: 1}}];",
        "  out.ms = await fire(); out.still = [byId('updates-error').textContent, timers.length];",
        "  await fire(); out.back = [byId('updates-error').textContent, byId('updates-check-status').textContent,",
        "    timers.length, rendered.length];",
        "  byId('updates-error').textContent = 'Бэкенд недоступен'; scheduleOfflineRecheck(); open = false;",
        "  await fire(); out.closed = [byId('updates-error').textContent, timers.length];",
        "  console.log(JSON.stringify(out)); })();"])
    path = tmp_path / "offline.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["one"] == 1 and out["ms"] <= 30000
    assert out["still"] == ["Бэкенд недоступен", 1]
    assert out["back"] == ["", "Установлена актуальная версия", 0, 1]
    assert out["closed"] == ["", 0]


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_status_line_agrees_with_mcp_row(tmp_path):
    """Строка MCP говорит «скачана» -- верхняя строка из того же ответа не пишет «скачиваем»,
    даже если запись о скачивании ещё `running` или уже пропала из ответа."""
    import json
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    js = APP_JS.read_text(encoding="utf-8")
    names = ("releasesBlock", "installerBlock", "parseVersion", "compareVersions",
             "isNewerVersion", "pendingInstaller", "formatMegabytes", "mcpUpdateView",
             "stagingErrorText", "renderStagingProgress")
    script = "\n".join([
        "const STAGING_POLL_MS = 3000; let stagingPollTimer = null, stagingSeenRunning = false;",
        "let companionBusy = false, polls = 0;",
        "const setTimeout = () => { polls++; return 1; }, updatesDialogIsOpen = () => false;",
        "const line = {textContent: ''}; const byId = () => line;",
        *(_extract_function(js, n) for n in names),
        "const releases = {known_latest: '2.0.0', current_version: '1.0.0', update_available: true,",
        "  requires_installer: true};",
        "const running = {running: true, kind: 'installer', version: '2.0.0'};",
        "const show = (staging, staged) => { renderStagingProgress({state: {releases}, staging,",
        "  installer: {staged: staged ? {version: '2.0.0'} : null}}); return line.textContent; };",
        "const out = [show(running, false), show(running, true), polls > 0];",
        "stagingPollTimer = null; out.push(show({...running, running: false}, true));",
        "show(running, false); out.push(show(null, true));",
        "show(running, false); out.push(show(null, false));",
        "out.push(show({running: true, kind: 'hub', version: '3.0.0'}, true));",
        "console.log(JSON.stringify(out));"])
    path = tmp_path / "status_line.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    loading = "Доступна версия 2.0.0 — скачиваем…"
    ready = "Версия 2.0.0 скачана и проверена"
    assert json.loads(proc.stdout) == [
        loading, ready, True, ready, ready, "",
        "Доступна версия диспетчера 3.0.0 — скачиваем…"]
