# -*- coding: utf-8 -*-
"""UX самообновления диспетчера: пять сцепленных исправлений окна «Обновления».

Они сцеплены по одним функциям окна «Обновления» и канала `kind=hub`:

- подсказка двухшагового «Скачать → Установить» видна, когда есть
  новая версия, но она ещё не скачана; диалог подтверждения рисуется ПОВЕРХ
  окна «Обновления» (z-index), а не под ним;
- после ``apply_hub`` любой исход даёт явный оверлей с кнопкой
  «Проверить», а не молчаливую ошибку в уже закрытом окне;
- у двух путей на ``elevation_required`` один текст совета
  («перезапустите с правами администратора / обновите установщиком»);
- в окне «Обновления» предупреждение про права администратора и
  кнопка «Перезапустить с правами администратора»;
- исход помощника самообновления пишется в состояние
  (``self_update_outcome``) и отдаётся в ``/api/companion/status``, а окно
  показывает причину с путём к журналу и гасит «Установить» по факту.

UI-тесты — статические (читают web/ и проверяют конкретные ветки через
``_extract_function``, как ``test_hub_elevation_ui.py``): браузер не
поднимается. Серверная часть — моками ``spawn_hidden``/``is_alive``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import standkit_hub.server as server_module
from standkit.platform import ProcessError
from standkit_companion import hub_channel
from standkit_companion.errors import ChannelError
from standkit_companion.state import CompanionState
from standkit_hub import self_update
from tests.test_companion_releases import FakeCtx
from tests.test_gap604_updates_badge import _extract_function, _read_js

WEB_DIR = server_module.Path(server_module.__file__).parent / "web"


def _read(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


# ======================================================================================
# Подсказка двух шагов и z-index диалога подтверждения
# ======================================================================================
def test_installer_note_two_step_hint_visible_when_new_but_not_staged():
    body = _extract_function(_read_js(), "renderHubRow")

    # При «новая версия есть, но ещё не скачана» подсказка двух шагов видна.
    assert "HUB_TWO_STEP_HINT" in body
    assert "installerNote.textContent = HUB_TWO_STEP_HINT" in body
    # Строка советует именно «Скачать → Установить».
    assert "«Скачать»" in body and "«Установить»" in body


def test_confirm_modal_overlay_z_index_above_updates_window():
    css = _read("style.css")

    # Диалог подтверждения (и оверлеи действий) — поверх окна «Обновления»
    # (у того .modal-overlay z-index 1000), не под ним.
    assert "#confirm-modal-overlay" in css
    assert "z-index: 1400" in css


# ======================================================================================
# После apply_hub любой исход даёт явный оверлей с кнопкой
# ======================================================================================
def test_apply_hub_error_shows_overlay_with_check_button_not_silent_error():
    body = _extract_function(_read_js(), "applyHubFlow")

    # Ошибка/обрыв ответа — оверлей с кнопкой «Проверить», а не запись в
    # errorEl уже закрытого окна.
    assert "showInstallOverlay(" in body
    assert '"Проверить"' in body
    assert "window.location.reload()" in body
    assert "closeUpdatesDialog()" in body


def test_wait_for_hub_restart_deadline_reads_reason_and_offers_check():
    body = _extract_function(_read_js(), "waitForHubRestart")

    assert "readHubSelfUpdateReason()" in body
    assert '"Проверить"' in body
    assert "window.location.reload()" in body

    reason_body = _extract_function(_read_js(), "readHubSelfUpdateReason")
    assert 'apiGet("/api/companion/status")' in reason_body
    assert "self_update_outcome" in reason_body


# ======================================================================================
# Единый текст совета elevation_required
# ======================================================================================
def test_ensure_target_writable_raises_unified_elevation_advice(tmp_path):
    # `target.parent` — файл, а не каталог: проба записи падает, поднимается
    # typed-отказ с ЕДИНЫМ советом.
    not_a_dir = tmp_path / "notadir"
    not_a_dir.write_text("x", encoding="utf-8")
    target = not_a_dir / "hub.exe"

    with pytest.raises(ChannelError) as excinfo:
        hub_channel._ensure_target_writable(target)

    assert excinfo.value.kind == "elevation_required"
    assert hub_channel.ELEVATION_ADVICE in str(excinfo.value)


def test_apply_self_update_elevation_uses_unified_advice(tmp_path, monkeypatch):
    state = CompanionState(tmp_path / "companion-state.json")
    src = tmp_path / "staged" / "bpmkit-hub-0.15.0.exe"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"MZ" + b"\x00" * 128)
    state.hub["staged"] = {
        "version": "0.15.0",
        "path": str(src),
        "filename": src.name,
        "sha256": "00" * 32,
        "sidecar": {"kind": "hub"},
    }
    binary = tmp_path / "hub" / "bpmkit-hub.exe"
    binary.parent.mkdir(parents=True, exist_ok=True)
    ctx = FakeCtx(workdir=str(tmp_path / "companion"), binary_path=str(binary))

    monkeypatch.setattr(hub_channel, "is_frozen_hub", lambda: True)
    monkeypatch.setattr(hub_channel.signature, "decode_pubkey", lambda raw: b"pk")
    monkeypatch.setattr(hub_channel.signature, "verify_artifact",
                        lambda *a, **k: {"key_id": "k"})
    monkeypatch.setattr(hub_channel.sys, "executable", str(binary))

    def _refuse(cmd, cwd, log_path, env=None):
        cause = OSError("The requested operation requires elevation")
        cause.winerror = hub_channel.ELEVATION_WINERROR
        raise ProcessError("не удалось запустить") from cause

    monkeypatch.setattr(hub_channel, "spawn_hidden", _refuse)

    with pytest.raises(ChannelError) as excinfo:
        hub_channel.apply_self_update(state, ctx)

    assert excinfo.value.kind == "elevation_required"
    assert hub_channel.ELEVATION_ADVICE in str(excinfo.value)


# ======================================================================================
# Предупреждение про права администратора + кнопка перезапуска
# ======================================================================================
def test_updates_window_has_elevation_warning_and_restart_button():
    html = _read("index.html")

    assert 'id="upd-elevation-warning"' in html
    assert 'id="upd-elevation-restart-btn"' in html
    assert "Для установки обновлений могут потребоваться права администратора." in html
    assert "Перезапустить с правами администратора" in html


def test_updates_elevation_restart_button_wired_to_elevated_restart():
    js = _read_js()
    setup = _extract_function(js, "setupUpdatesElevation")
    assert 'document.getElementById("upd-elevation-restart-btn")' in setup
    assert "restartElevatedFlow(updElevationBtn)" in setup

    render = _extract_function(js, "renderUpdatesElevationWarning")
    assert "data.elevated === false && data.can_restart" in render
    assert "banner.hidden = !(" in render


# ======================================================================================
# Исход помощника в состояние и в UI
# ======================================================================================
@pytest.mark.parametrize(
    "wait_alive,expected_rc",
    [(False, self_update.RC_OK), (True, self_update.RC_WAIT_TIMEOUT)],
)
def test_self_update_outcome_written_to_result_file(tmp_path, monkeypatch,
                                                    wait_alive, expected_rc):
    target = tmp_path / "bpmkit-hub.exe"
    target.write_bytes(b"OLD")
    helper_src = tmp_path / "new" / "hub.exe"
    helper_src.parent.mkdir(parents=True, exist_ok=True)
    helper_src.write_bytes(b"NEW")
    monkeypatch.setattr(self_update, "is_alive", lambda pid: wait_alive)
    if wait_alive:
        monkeypatch.setattr(self_update, "WAIT_EXIT_TIMEOUT_S", 0.05)
        monkeypatch.setattr(self_update, "WAIT_EXIT_POLL_S", 0.01)
    monkeypatch.setattr(self_update, "spawn_hidden", lambda *a, **k: 555)

    result_file = tmp_path / "hub_self_update_result.json"
    rc = self_update.run_self_update_helper(
        target=str(target), wait_pid=42, self_path=str(helper_src),
        result_file=str(result_file))

    assert rc == expected_rc
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data["rc"] == expected_rc
    assert data["reason"] == self_update.RC_REASONS[expected_rc]
    assert "at" in data


def test_hub_status_exposes_self_update_outcome(tmp_path):
    state = CompanionState(tmp_path / "companion-state.json")
    result_file = tmp_path / "hub_self_update_result.json"
    result_file.write_text(
        json.dumps({"rc": 2, "reason": "нет прав администратора",
                    "at": "2026-12-04T10:00:00Z"}),
        encoding="utf-8")
    state.hub["self_update_launched"] = {
        "pid": 1,
        "result": str(result_file),
        "log": str(tmp_path / "hub_self_update.log"),
    }

    status = hub_channel.hub_status(state)

    assert status["self_update_outcome"] == {
        "rc": 2, "reason": "нет прав администратора", "at": "2026-12-04T10:00:00Z"}

    # Без файла исхода — None (не «завис»).
    state.hub["self_update_launched"] = {"pid": 1, "result": str(tmp_path / "нет.json")}
    assert hub_channel.self_update_outcome(state) is None


def test_render_hub_row_and_actions_reflect_self_update_outcome():
    js = _read_js()

    hub = _extract_function(js, "renderHubRow")
    assert "self_update_outcome" in hub
    assert 'byId("upd-hub-selfupdate-fail")' in hub
    assert 'byId("upd-hub-selfupdate-fail-text")' in hub
    assert 'byId("upd-hub-installer-btn")' in hub
    # «Диспетчер обновляется…» прячется, когда исход известен и он — отказ.
    assert "selfUpdateFailed" in hub

    actions = _extract_function(js, "updateCompanionActions")
    assert "hubSelfUpdateFailed" in actions
    assert 'action === "apply_hub" && hubSelfUpdateFailed' in actions


def _stage_hub_record(state, tmp_path, version):
    exe = tmp_path / "BPMkit-hub.exe"
    exe.write_bytes(b"MZ")
    state.hub["staged"] = {"version": version, "path": str(exe), "sidecar": {}}
    return exe


def test_hub_status_drops_staged_not_newer_than_running(tmp_path, monkeypatch):
    """Подготовленная версия <= запущенной снимается, кнопка «Установить» не показывается."""
    monkeypatch.setattr(hub_channel, "_standkit_version", "0.12.32")
    state = CompanionState(tmp_path / "companion-state.json")
    exe = _stage_hub_record(state, tmp_path, "0.12.32")

    status = hub_channel.hub_status(state)

    assert status["staged"] is None and status["update_available"] is False
    assert state.hub["staged"] is None
    assert not exe.exists()

    exe = _stage_hub_record(state, tmp_path, "0.12.33")
    status = hub_channel.hub_status(state)
    assert status["staged"]["version"] == "0.12.33" and status["update_available"] is True


def test_apply_self_update_refuses_staged_not_newer(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_channel, "_standkit_version", "0.12.32")
    monkeypatch.setattr(hub_channel, "is_frozen_hub", lambda: True)
    state = CompanionState(tmp_path / "companion-state.json")
    _stage_hub_record(state, tmp_path, "0.12.31")

    with pytest.raises(ChannelError) as exc:
        hub_channel.apply_self_update(state, FakeCtx(workdir=str(tmp_path)))

    assert exc.value.kind == "nothing_staged"


# ======================================================================================
# Клиент 08.12.2026 (1.5.107 → 1.5.123 установщиком): одна «Установить» в строке MCP,
# после установки — без вечного «Диспетчер обновляется…» и без устаревших строк.
# ======================================================================================
def test_status_after_installer_install_tells_truth(tmp_path, monkeypatch):
    state = CompanionState(tmp_path / "companion-state.json")
    # канал успел скачать 1.5.123 для тихой подмены, а поставил её установщик
    state.releases["staged"] = {"version": "1.5.123", "path": str(tmp_path / "x.exe")}
    state.releases["known_latest"] = "1.5.123"
    state.releases["running_version"] = "1.5.107"
    rel = state.summary(disk_version="1.5.123")["releases"]
    assert rel["current_version"] == "1.5.123"
    assert rel["staged_version"] is None and rel["update_available"] is False
    # MCP-процесс прежний — просим перезапуск, а не «установить» ещё раз
    assert rel["restart_required"] is True

    # запись о запуске помощника самообновления на версию <= запущенной снимается
    monkeypatch.setattr(hub_channel, "_standkit_version", "0.12.38")
    state.hub["self_update_launched"] = {"pid": 7, "version": "0.12.33"}
    assert hub_channel.hub_status(state)["self_update_launched"] is None
    state.hub["self_update_launched"] = {"pid": 7, "version": "0.12.39"}
    assert hub_channel.hub_status(state)["self_update_launched"]["pid"] == 7


NODE_BIN = __import__("shutil").which("node")


@pytest.mark.skipif(NODE_BIN is None, reason="node недоступен в этой среде")
def test_updates_window_one_install_button_and_no_stale_lines_via_node(tmp_path):
    import subprocess
    js = _read_js()
    names = ("releasesBlock", "installerBlock", "parseVersion", "compareVersions",
             "isNewerVersion", "pendingInstaller", "formatMegabytes", "mcpUpdateView",
             "hubSelfUpdateWaiting", "describeAutoEvent", "describeAutoDecision")
    both = {"state": {"releases": {"known_latest": "1.5.123", "staged_version": "1.5.123",
                                   "current_version": "1.5.107", "update_available": True}},
            "actions": {"apply_update": True, "apply_installer": True},
            "installer": {"staged": {"version": "1.5.123"}}}
    script = "\n".join([*(_extract_function(js, n) for n in names),
        "const AUTO_REASON_TEXT = {ring: (v) => 'ring ' + v};",
        f"const both = {json.dumps(both)};",
        "const noInst = JSON.parse(JSON.stringify(both)); noInst.installer = {};",
        "console.log(JSON.stringify({",
        "  installBoth: mcpUpdateView(both).install,",
        "  installNoInstaller: mcpUpdateView(noInst).install,",
        "  waitSame: hubSelfUpdateWaiting({self_update_launched: {pid: 1, version: '0.12.38'}}, '0.12.38', false),",
        "  waitNewer: hubSelfUpdateWaiting({self_update_launched: {pid: 1, version: '0.12.39'}}, '0.12.38', false),",
        "  decisionStale: describeAutoDecision({reason: 'ring', version: '1.5.123'}, '1.5.123'),",
        "  decisionNew: describeAutoDecision({reason: 'ring', version: '1.5.124'}, '1.5.123'),",
        "  eventStale: describeAutoEvent({kind: 'applied', from: '1.5.52', to: '1.5.91'}, '1.5.123'),",
        "}));"])
    path = tmp_path / "one_install.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    # при готовом установщике тихая подмена не показывается — одна кнопка
    assert r["installBoth"] is False and r["installNoInstaller"] is True
    assert r["waitSame"] is False and r["waitNewer"] is True
    assert r["decisionStale"] == "" and r["decisionNew"] == "ring 1.5.124"
    assert r["eventStale"].startswith("Последняя автоматическая установка: версия 1.5.91")
    assert "сейчас установлена 1.5.123" in r["eventStale"]
