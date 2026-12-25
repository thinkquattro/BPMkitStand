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
