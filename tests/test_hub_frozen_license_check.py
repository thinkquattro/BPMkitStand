# -*- coding: utf-8 -*-
"""
Кнопка «Проверить обновления» у exe-диспетчера (frozen) с истёкшей/
отозванной лицензией уходила в PyPI-ветку (`runSelfVersionCheck`), хотя сервер
для exe PyPI не спрашивает вовсе (self-version возвращает mode=frozen без сети) —
человек жал «Проверить», а получал молчаливую пустую проверку. Исправление:
exe без действующей лицензии получает честное «канал издателя недоступен без
действующей лицензии; обновите установщиком», а не бесполезную PyPI-проверку.

Маршрут кнопки вынесен в `onUpdatesCheckClick`, признак frozen читается из ОБОИХ
видов окна (`updatesHubIsFrozen`): платный — канал (hub.frozen / hub.mode === "exe"),
свободный — self-version (mode === "frozen").

Два слоя, как в test_gap783_frozen_hub_no_pip.py:
  - статический — логика кнопки в app.js не падает в PyPI для exe;
  - поведенческий (если есть ``node``) — РЕАЛЬНЫЕ функции, вырезанные из app.js,
    на моках: платная редакция → канал издателя, exe без лицензии → честное
    сообщение (без PyPI), pip без лицензии → self-version.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

import standkit_hub.server as server_module
from tests.test_gap604_updates_badge import _extract_function, _read_js

WEB_DIR = server_module.Path(server_module.__file__).parent / "web"
NODE = shutil.which("node")

FUNCS = ("hubBlock", "hubIsFrozen", "updatesHubIsFrozen", "onUpdatesCheckClick")

FROZEN_NO_LICENSE_MSG = (
    "Канал издателя недоступен без действующей лицензии — обновите BPMkit установщиком"
)


def test_frozen_no_license_check_button_does_not_go_pypi():
    """Exe-диспетчер без действующей лицензии не должен падать в PyPI."""
    body = _extract_function(_read_js(), "onUpdatesCheckClick")
    assert FROZEN_NO_LICENSE_MSG in body
    assert "updatesHubIsFrozen()" in body
    # self-version (PyPI) вызывается только ПОСЛЕ проверки frozen, а не раньше.
    assert body.index("updatesHubIsFrozen") < body.index("runSelfVersionCheck")


CASES = {
    "paid_ok": {"companion": True, "lic": True,
                "status": {"hub": {"frozen": True, "mode": "exe"}}, "self": {"mode": "frozen"}},
    "frozen_expired": {"companion": True, "lic": False,
                       "status": {"hub": {"frozen": True, "mode": "exe"}}, "self": {"mode": "frozen"}},
    # старый канал без поля frozen — признак по mode="exe"
    "frozen_expired_old_channel": {"companion": True, "lic": False,
                                   "status": {"hub": {"mode": "exe"}}, "self": {"mode": "frozen"}},
    "pip_expired": {"companion": True, "lic": False,
                    "status": {"hub": {"mode": "pip"}}, "self": {"mode": "pip"}},
    "free_frozen": {"companion": False, "lic": False,
                    "status": None, "self": {"mode": "frozen"}},
    "free_pip": {"companion": False, "lic": False,
                 "status": None, "self": {"mode": "pip"}},
}


def _run_node(tmp_path) -> dict:
    js = _read_js()
    parts = [_extract_function(js, name) for name in FUNCS]
    script = "\n".join(
        [
            "let companionAvailable = true;",
            "let lastCompanionStatus = null;",
            "let lastSelfVersion = null;",
            "let LIC_OK = true;",
            "let lastAction = null;",
            "let calls = { companion: 0, self: 0, toast: [] };",
            "function licenseChannelOk() { return LIC_OK; }",
            "function licenseUnknownText() { return ''; }",
            "function runCompanionAction(action, btn) { calls.companion += 1; lastAction = action; }",
            "function runSelfVersionCheck(btn) { calls.self += 1; }",
            "function toast(msg) { calls.toast.push(msg); }",
            *parts,
            f"const CASES = {json.dumps(CASES)};",
            "const out = {};",
            "for (const [k, c] of Object.entries(CASES)) {",
            "  companionAvailable = c.companion;",
            "  LIC_OK = c.lic;",
            "  lastCompanionStatus = c.status;",
            "  lastSelfVersion = c.self;",
            "  calls = { companion: 0, self: 0, toast: [] };",
            "  lastAction = null;",
            "  onUpdatesCheckClick(null);",
            "  out[k] = { companion: calls.companion, self: calls.self, toast: calls.toast, action: lastAction };",
            "}",
            "console.log(JSON.stringify(out));",
        ]
    )
    path = tmp_path / "gap1777_check_button.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    if NODE is None:
        pytest.skip("node недоступен в этой среде")
    return _run_node(tmp_path_factory.mktemp("gap1777"))


def test_check_button_routes_by_edition_and_frozen(rendered):
    """Маршрут кнопки по редакции + frozen, без fallback в PyPI для exe."""
    # платная редакция с действующей лицензией — канал издателя
    assert rendered["paid_ok"]["action"] == "check_update"
    assert rendered["paid_ok"]["self"] == 0
    assert rendered["paid_ok"]["toast"] == []
    # exe без лицензии (истёкшая/отозванная) — честное сообщение, НЕ PyPI
    for case in ("frozen_expired", "frozen_expired_old_channel"):
        assert rendered[case]["self"] == 0, case
        assert rendered[case]["companion"] == 0, case
        assert rendered[case]["toast"] == [FROZEN_NO_LICENSE_MSG], case
    # свободная редакция, exe — тоже честное сообщение, не PyPI
    assert rendered["free_frozen"]["self"] == 0
    assert rendered["free_frozen"]["toast"] == [FROZEN_NO_LICENSE_MSG]
    # pip (и платная с истёкшей, и свободная) — self-version/PyPI, без тоста
    assert rendered["pip_expired"]["self"] == 1
    assert rendered["pip_expired"]["toast"] == []
    assert rendered["free_pip"]["self"] == 1
    assert rendered["free_pip"]["toast"] == []
