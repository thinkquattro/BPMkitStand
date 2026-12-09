# -*- coding: utf-8 -*-
"""Окно «Обновления»: проверка не держит кнопки, скачивание идёт в фоне и обязано
завершаться (GAP-1263, GAP-1264, GAP-1444).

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
        """GAP-1263/1444: проверка не ждёт скачивания; «Скачать» не стартует второе."""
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


class TestDownloadCeiling:
    def test_download_without_network_fails_with_reason_within_budget(
            self, tmp_path, monkeypatch):
        """GAP-1264: оборванный поток и мёртвая сеть не держат «Скачиваем…» дольше бюджета."""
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
