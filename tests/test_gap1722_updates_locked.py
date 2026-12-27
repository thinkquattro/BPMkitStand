# -*- coding: utf-8 -*-
"""
окно «Обновления» при сохранённой, но не принимаемой лицензии
(истекла / отозвана / не принята) не уходит в свободный вид: найденные каналом
«доступна X» и причина блокировки видны, кнопки действий выключены. И edition не
превращается в free, пока CLI «не найден», а последняя удачная сводка лицензии есть.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from standkit_hub import license_api
from standkit_hub.config import CompanionSettings
from tests.test_gap604_updates_badge import _extract_function, _read_js
from tests.test_hub_license_api import INFO_OK

import standkit_hub.server as server_module

WEB_DIR = server_module.Path(server_module.__file__).parent / "web"
NODE = shutil.which("node")

CASES = {
    "expired": {"lic": {"edition": "companion", "status": "expired"}, "avail": True, "st": {"x": 1}},
    "revoked": {"lic": {"edition": "companion", "status": "revoked"}, "avail": True, "st": {"x": 1}},
    "valid": {"lic": {"edition": "companion", "status": "valid"}, "avail": True, "st": {"x": 1}},
    "no_status": {"lic": {"edition": "companion", "status": "expired"}, "avail": True, "st": None},
    "free": {"lic": {"edition": "free", "status": "unavailable"}, "avail": False, "st": None},
}


def test_locked_view_reason_and_conditions(tmp_path):
    """Заблокированный вид: причина по статусу, только при сводке канала."""
    if NODE is None:
        pytest.skip("node недоступен в этой среде")
    js = _read_js()
    script = "\n".join([
        'const LICENSE_CHANNEL_STATUSES = ["valid", "expiring"];',
        'const LICENSE_STATE_LABELS = {valid:["действует"], expired:["истекла"], revoked:["отозвана"]};',
        "let lastLicense = null, companionAvailable = true, lastCompanionStatus = null;",
        _extract_function(js, "updatesLockReason"),
        _extract_function(js, "updatesLocked"),
        f"const CASES = {json.dumps(CASES)}; const out = {{}};",
        "for (const [k, c] of Object.entries(CASES)) {",
        "  lastLicense = c.lic; companionAvailable = c.avail; lastCompanionStatus = c.st;",
        "  out[k] = { locked: updatesLocked(), reason: updatesLockReason() };",
        "}",
        "console.log(JSON.stringify(out));",
    ])
    path = tmp_path / "gap1722.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["expired"] == {"locked": True, "reason": "Лицензия истекла"}
    assert out["revoked"] == {"locked": True, "reason": "Лицензия отозвана"}
    assert out["valid"]["locked"] is False
    assert out["no_status"]["locked"] is False  # нечего показывать — прежний свободный вид
    assert out["free"]["locked"] is False


def test_locked_view_keeps_channels_and_disables_buttons():
    js = _read_js()
    view = _extract_function(js, "applyUpdatesEditionView")
    assert "const locked = !paid && updatesLocked()" in view
    assert "paidRows.hidden = !showChannels" in view
    assert "upd-locked-banner" in view
    assert "updatesLocked()" in _extract_function(js, "updateCompanionActions")
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="upd-locked-banner"' in html and 'id="upd-locked-reason"' in html


def test_saved_license_without_cli_stays_companion(monkeypatch, tmp_path):
    """CLI не найден, но была удачная сводка: edition=companion + stale, не free."""
    monkeypatch.setattr(license_api, "_resolve_cli", lambda settings: (None, None))
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])
    settings = CompanionSettings(mcp_cli="")
    assert license_api.license_info(settings)["edition"] == "free"
    license_api._remember_good(dict(INFO_OK, edition="companion"))
    snap = license_api.license_info(settings)
    assert snap["edition"] == "companion" and snap["status"] == "valid"
    assert snap["stale"] is True and snap["check_failed"] is True


def test_window_has_checking_view_until_license_is_known(tmp_path):
    """Сводка лицензии ещё не пришла -- третий вид: строки каналов без замка, кнопки ждут."""
    if NODE is None:
        pytest.skip("node недоступен в этой среде")
    js = _read_js()
    names = ("licensePending", "licenseUnknownText", "licenseChannelOk", "updatesLockReason", "updatesLocked",
             "applyUpdatesEditionView", "updateCompanionActions", "onUpdatesCheckClick")
    script = "\n".join([
        'const LICENSE_CHANNEL_STATUSES = ["valid", "expiring"];',
        'const LICENSE_STATE_LABELS = {expired:["истекла"]};',
        "let lastLicense = null, companionAvailable = true, companionBusy = false;",
        "let lastCompanionStatus = {actions: {check_update: true}}, lastSelfVersion = null;",
        "const els = {}, calls = [];",
        "const byId = (id) => els[id] || (els[id] = {hidden: false, textContent: ''});",
        "const btn = {id: 'updates-check-btn', dataset: {companionAction: 'check_update'}};",
        "const document = {querySelectorAll: () => [btn]};",
        "const updatesFooterText = () => 'footer', syncWhatsNewButtons = () => {},",
        "  renderUpdatesElevationWarning = () => {}, releasesBlock = () => ({}), hubBlock = () => ({}),",
        "  hubSelfUpdatePhase = () => '', actionUnavailableReason = () => '', updatesHubIsFrozen = () => true,",
        "  toast = (t) => calls.push(t), runCompanionAction = () => calls.push('check'),",
        "  runSelfVersionCheck = () => calls.push('pypi');",
        "const COMPANION_DISABLED_REASON = '';",
        *(_extract_function(js, n) for n in names),
        "const view = () => { calls.length = 0; applyUpdatesEditionView(); onUpdatesCheckClick(btn);",
        "  return [!byId('upd-paid-rows').hidden, !byId('upd-free-rows').hidden,",
        "    !byId('upd-locked-banner').hidden, !byId('upd-license-checking').hidden,",
        "    btn.disabled, calls.slice()]; };",
        "const out = {pending: view()};",
        "lastLicense = {edition: 'companion', status: 'valid'}; out.valid = view();",
        "lastLicense = {edition: 'companion', status: 'expired'}; out.expired = view().slice(0, 5);",
        "lastLicense = {edition: 'free', status: 'unavailable', check_failed: true}; out.failed = view();",
        "out.failedText = byId('upd-license-checking').textContent;",
        "lastLicense = {edition: 'free', status: 'unavailable'}; out.free = view().slice(0, 4);",
        "lastLicense = null; companionAvailable = false; out.noChannel = view().slice(0, 4);",
        "console.log(JSON.stringify(out));"])
    path = tmp_path / "pending.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["pending"][:5] == [True, False, False, True, True]
    assert len(out["pending"][5]) == 1 and "проверяется" in out["pending"][5][0]
    # CLI отказал, удачной сводки не было: не «нет лицензии», а «не удалось проверить»
    assert out["failed"][:5] == [True, False, False, True, True]
    assert "Не удалось проверить" in out["failed"][5][0] and "Не удалось проверить" in out["failedText"]
    assert out["valid"] == [True, False, False, False, False, ["check"]]
    assert out["expired"] == [True, False, True, False, True]
    assert out["free"] == [False, True, False, False]
    assert out["noChannel"] == [False, True, False, False]
    assert 'id="upd-license-checking"' in (WEB_DIR / "index.html").read_text(encoding="utf-8")
