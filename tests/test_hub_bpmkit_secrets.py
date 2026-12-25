"""
Секреты стендов через BPMkit (``standkit_hub.bpmkit_secrets``): диспетчер из установщика пишет
пароль командой CLI, значение -- только в окружении дочернего процесса, ссылка -- та же, что у
агента. Настоящий CLI и настоящее хранилище не участвуют: команду выполняет двойник.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

import standkit.secrets as secrets_module
import standkit_hub.bpmkit_secrets as bs
import standkit_hub.remote_mode as rm
from standkit.registry import Registry
from standkit_hub import self_version
from tests.test_hub_stand_probe import PG_PASSWORD, _Listener, _by_id, _make_instance, _post, hub  # noqa: F401
from tests.test_hub_server import _request

CLI = ["C:/BPMkit/server/BPMkit.exe"]
NS = bs.REF_PREFIX


class _FakeCli:
    """``BPMkit.exe setup secrets ...`` с хранилищем в памяти."""

    def __init__(self):
        self.store, self.calls = {}, []

    def __call__(self, argv, env=None, timeout=None):
        assert argv[:3] == CLI + ["setup", "secrets"], argv
        self.calls.append(list(argv))
        args = argv[3:]
        ref = args[1]
        if args[0] == "set":
            self.store[ref] = env[args[args.index("--from-env") + 1]]
        elif args[0] == "delete":
            self.store.pop(ref, None)
        elif args[0] == "migrate":
            target = args[args.index("--to") + 1]
            if target in self.store:
                return 1, json.dumps({"ok": False, "exists": True, "error": "секрет уже задан"}), ""
            if ref not in self.store:
                return 1, json.dumps({"ok": False, "error": f"Секрет '{ref}' не найден"}), ""
            self.store[target] = self.store[ref]
        elif args[0] == "has":
            found = ref in self.store
            return (0 if found else 1), json.dumps({"ok": True, "exists": found}), ""
        return 0, json.dumps({"ok": True}), ""


@pytest.fixture
def cli(monkeypatch):
    """exe-диспетчер: keyring в сборке нет, рядом лежит BPMkit.exe."""
    fake = _FakeCli()
    rm.invalidate_token_cache()
    monkeypatch.setattr(self_version, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(secrets_module, "_HAS_KEYRING", False)
    monkeypatch.setattr(bs, "resolve_cli", lambda config: CLI)
    monkeypatch.setattr(rm, "default_cli_runner", fake)
    yield fake
    rm.invalidate_token_cache()


def _secret(hub, method, ref, **body):
    path = "/api/secret/" + ref.replace(":", "%3A")
    return _request(hub[0], path, token=hub[1], method=method, origin=hub[0], body=body or None)


def test_exe_hub_stores_stand_secrets_in_bpmkit(hub, cli):
    root = _make_instance(hub[3] / "inst")
    status, body, _ = _post(hub, "/api/stand/register", {
        "name": "x1", "stand_dir": str(root), "db_user": "postgres", "db_password_from_config": True})
    assert (status, body) == (200, {"ok": True, "name": "x1", "secret_saved": True})
    assert Registry.load(hub[2]).get("x1").secret_ref_db == NS + "x1:db"
    assert cli.store == {NS + "x1:db": PG_PASSWORD}

    # «Задать…» и удаление; наличие спрашивается у того же хранилища
    ref = NS + "x1:admin"
    assert _secret(hub, "POST", ref, value="adm-secret")[0] == 200
    assert cli.store[ref] == "adm-secret"
    assert _secret(hub, "GET", ref)[1]["state"] == "present"
    assert _secret(hub, "DELETE", ref)[0] == 200 and ref not in cli.store
    status, body, _ = _request(hub[0], "/api/stand/x1/config", token=hub[1])
    assert body["has_db_secret"] is True and body["legacy_secrets"] is False
    assert _request(hub[0], "/api/version", token=hub[1])[1]["secret_ref_prefix"] == NS

    # значение -- ни в argv, ни в реестре
    leaked = json.dumps(cli.calls) + Path(hub[2]).read_text(encoding="utf-8")
    assert PG_PASSWORD not in leaked and "adm-secret" not in leaked

    # проверка соединения честно говорит, что пароль у BPMkit
    pg = _Listener()
    try:
        _s, body, _ = _post(hub, "/api/stands/test-connection", {
            "db_host": "127.0.0.1", "db_port": pg.port, "db_user": "u", "secret_ref_db": NS + "x1:db"})
    finally:
        pg.close()
    assert "хранилище BPMkit" in _by_id(body, "db.login")["message"]


def test_exe_hub_errors_name_the_command_and_never_pip(hub, cli, monkeypatch):
    root = _make_instance(hub[3] / "inst")
    form = {"name": "x2", "stand_dir": str(root), "db_user": "u", "db_password_from_config": True}
    # старый BPMkit: argparse не знает команды
    monkeypatch.setattr(rm, "default_cli_runner", lambda argv, env=None, timeout=None: (2, "", "usage: ..."))
    status, body, _ = _post(hub, "/api/stand/register", form)
    assert status == 400 and "обновите BPMkit" in body["error"]
    monkeypatch.setattr(bs, "resolve_cli", lambda config: None)
    status, body, _ = _post(hub, "/api/stand/register", form)
    assert status == 400 and "не найден BPMkit.exe" in body["error"]
    assert "setup secrets set " + NS + "x2:db" in body["error"]
    assert "pip" not in body["error"] and PG_PASSWORD not in body["error"]
    assert "x2" not in Registry.load(hub[2])
    # токен агента standkit BPMkit не хранит: ему -- своя подсказка, тоже без pip
    assert _post(hub, "/api/stand/register", {
        "name": "ag", "transport": "agent", "stand_dir": "/opt/ag", "agent_url": "https://h:8765",
        "agent_secret_ref": "standkit:ag:agent-token"})[0] == 200
    status, body, _ = _secret(hub, "POST", "standkit:ag:agent-token", value="t")
    assert status == 400 and "STANDKIT_SECRET__STANDKIT_AG_AGENT_TOKEN" in body["error"]
    assert "pip" not in body["error"]


def test_legacy_refs_move_to_bpmkit_and_resolver_needs_real_exe(hub, cli, monkeypatch, tmp_path):
    cli.store.update({"standkit:x3:db": "old-db", "standkit:x3:admin": "old-adm",
                      NS + "x3:admin": "agent-adm"})
    assert _post(hub, "/api/stand/register", {
        "name": "x3", "stand_dir": str(tmp_path), "secret_ref_db": "standkit:x3:db",
        "secret_ref_admin": "standkit:x3:admin"})[0] == 200
    assert _request(hub[0], "/api/stand/x3/config", token=hub[1])[1]["legacy_secrets"] is True
    status, body, _ = _post(hub, "/api/stand/x3/migrate-secrets", {})
    assert status == 200 and body["already_set"] == [NS + "x3:admin"]
    stand = Registry.load(hub[2]).get("x3")
    assert (stand.secret_ref_db, stand.secret_ref_admin) == (NS + "x3:db", NS + "x3:admin")
    assert cli.store[NS + "x3:db"] == "old-db" and cli.store[NS + "x3:admin"] == "agent-adm"

    # pip-версия переходит на BPMkit только при собранном BPMkit.exe, исходники не считаются
    monkeypatch.undo()
    config = types.SimpleNamespace(companion=None)
    monkeypatch.setattr(self_version, "is_frozen", lambda: False)
    monkeypatch.setattr(bs.license_api, "find_cli", lambda settings: ["python", "server/main.py"])
    monkeypatch.setattr(bs.installed_exe, "install_dirs", lambda: [str(tmp_path)])
    assert bs.resolve_cli(config) is None and bs.SecretBridge(config).active is False
    exe = tmp_path / "server" / "BPMkit.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    assert bs.resolve_cli(config) == [str(exe)]
