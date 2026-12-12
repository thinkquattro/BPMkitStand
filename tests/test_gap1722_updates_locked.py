# -*- coding: utf-8 -*-
"""
GAP-1722: окно «Обновления» при сохранённой, но не принимаемой лицензии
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
