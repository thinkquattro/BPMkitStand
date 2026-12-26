# -*- coding: utf-8 -*-
"""Тесты автоматического обновления MCP: `standkit_companion.autoupdate`.

Что закреплено (без сети: функции канала подменяются, время передаётся явно):

* политика `decide` — чистая функция: режим, обновление, плохая версия, пауза издателя,
  установка «для всех пользователей», неизвестная раскатка, кольцо `stable`, неподтверждённая
  прошлая установка — каждая ветка своим исходом;
* исполнитель `execute`: установщик целевой версии с `swap_busy=True`, иначе путь «только
  exe»; пауза — без скачивания; кольцо — со скачиванием заранее; ошибки сети/занятости —
  `waiting`, не исключение; запись «поставлено автоматически» — до запуска установщика и
  откатывается, если запуск не удался; второй процесс автообновления — `waiting`;
* автооткат `maybe_rollback` по маркеру `mcp_startup.json`: две неудачные попытки старта,
  пауза после последней, `bpmkit.exe` → `.bad`, `.old` (или копия) → `bpmkit.exe`, версия —
  в `bad_versions`, событие `rolled_back`; без лицензионного контекста;
* `reconcile_pending`: рабочий старт подтверждает установку; установщик отработал, а
  поставка осталась прежней — неудача считается, ожидание снимается.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from standkit_companion import autoupdate, releases, signature
from standkit_companion.errors import ChannelError
from standkit_companion.state import CompanionState
from standkit_hub.config import CompanionSettings
from tests.test_companion_installer_channel import _installer_meta, _installer_sidecar
from tests.test_companion_releases import FakeClient, FakeCtx, _blob, _client, _sidecar
from tests.test_companion_signature import OTHER_SEED

NOW = "2026-10-20T12:00:00Z"


# --------------------------------------------------------------------------------------
# Политика
# --------------------------------------------------------------------------------------
def _decide(**overrides):
    values = dict(update_mode="auto", available=True, version="1.3.20", bad_versions=(),
                  rollout={"paused": False, "published_at": None, "stable_after": None},
                  ring="stable", now=NOW, install_writable=True, pending_restart=False,
                  channel_enabled=True, install_failures=0)
    values.update(overrides)
    result = autoupdate.decide(**values)
    return result["decision"], result["reason"], result["stage"], result["apply"]


@pytest.mark.parametrize("overrides,expected", [
    ({}, ("applied", "policy_ok", True, True)),
    ({"channel_enabled": False}, ("skipped", "channel_disabled", False, False)),
    ({"update_mode": "off"}, ("skipped", "mode_off", False, False)),
    ({"available": False}, ("skipped", "no_update", False, False)),
    ({"bad_versions": ["1.3.20.0"]}, ("skipped", "bad_version", False, False)),
    ({"rollout": {"paused": True}}, ("skipped", "paused", False, False)),
    ({"update_mode": "notify"}, ("skipped", "mode_notify", True, False)),
    ({"install_writable": False}, ("skipped", "machine_scope", True, False)),
    ({"install_failures": autoupdate.INSTALL_FAILURES_LIMIT},
     ("skipped", "install_failed", False, False)),
    ({"rollout": None}, ("waiting", "rollout_unknown", True, False)),
    ({"rollout": {"stable_after": "2026-10-21T00:00:00Z"}}, ("waiting", "ring", True, False)),
    ({"rollout": {"stable_after": "2026-10-19T00:00:00Z"}},
     ("applied", "policy_ok", True, True)),
    ({"rollout": {"stable_after": "2026-10-21T00:00:00Z"}, "ring": "early"},
     ("applied", "policy_ok", True, True)),
    ({"rollout": {"stable_after": "не дата"}}, ("applied", "policy_ok", True, True)),
    ({"pending_restart": True}, ("staged", "pending_restart", True, False)),
])
def test_decide_table(overrides, expected):
    assert _decide(**overrides) == expected


def test_decide_pause_wins_over_notify_and_ring():
    """Пауза — не только «не ставить», но и «не скачивать»: в любом режиме и кольце."""
    assert _decide(update_mode="notify", rollout={"paused": True})[:3] == (
        "skipped", "paused", False)
    assert _decide(rollout={"paused": True, "stable_after": "2026-10-21T00:00:00Z"})[2] is False


def test_rollout_for_other_version_is_unknown():
    rel = {"rollout": {"paused": False}, "rollout_version": "1.3.19"}

    assert autoupdate.rollout_for(rel, "1.3.20") is None
    assert autoupdate.rollout_for(rel, "1.3.19") == {"paused": False}
    assert autoupdate.rollout_for({"rollout": None}, "1.3.20") is None


def test_install_dir_writable(tmp_path):
    binary = tmp_path / "server" / "bpmkit.exe"
    binary.parent.mkdir()

    assert autoupdate.install_dir_writable(binary) is True
    assert list(binary.parent.iterdir()) == [], "проба не оставляет файлов"
    assert autoupdate.install_dir_writable(tmp_path / "нет" / "bpmkit.exe") is False
    assert autoupdate.install_dir_writable("") is False


@pytest.mark.parametrize("error", [PermissionError, FileExistsError])
def test_install_dir_writable_denied_is_bounded(tmp_path, monkeypatch, error):
    """Каталог без права записи (установка «для всех» в Program Files) — конечное число
    попыток и «нет», без `tempfile.mkstemp`: тот на Windows принимает отказ в доступе за
    занятое имя и перебирает до `os.TMP_MAX` (2^31 у UCRT) — фоновая проверка обновлений
    грузила ядро на 100 %."""
    binary = tmp_path / "server" / "bpmkit.exe"
    binary.parent.mkdir()
    calls = []

    def denied(path, flags, mode=0o777):
        calls.append(path)
        raise error(13, "Access is denied", path)

    def no_mkstemp(*args, **kwargs):
        raise AssertionError("проба записи не должна звать tempfile.mkstemp")

    monkeypatch.setattr(autoupdate.os, "open", denied)
    monkeypatch.setattr("tempfile.mkstemp", no_mkstemp)

    assert autoupdate.install_dir_writable(binary) is False
    expected = 1 if error is PermissionError else autoupdate.WRITE_PROBE_ATTEMPTS
    assert len(calls) == expected
    assert list(binary.parent.iterdir()) == []


# --------------------------------------------------------------------------------------
# Исполнитель
# --------------------------------------------------------------------------------------
class _Session:
    def __init__(self, client, ctx) -> None:
        self.client = client
        self.ctx = ctx


class _Calls:
    def __init__(self) -> None:
        self.log: list = []


@pytest.fixture()
def env(tmp_path, monkeypatch):
    install = tmp_path / "BPMkit"
    binary = install / "server" / "bpmkit.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"MZ stary 1.3.19")
    (install / "manifest.json").write_text(json.dumps({"version": "1.3.19"}),
                                           encoding="utf-8")
    state = CompanionState(tmp_path / "companion-state.json")
    state.releases["rollout"] = {"paused": False, "published_at": None, "stable_after": None}
    state.releases["rollout_version"] = "1.3.20"
    ctx = FakeCtx(workdir=str(tmp_path / "companion"), binary_path=str(binary))
    marker = tmp_path / "mcp_startup.json"
    monkeypatch.setattr(autoupdate, "startup_marker_path", lambda: marker)
    # Маркер работающего процесса — машины прогона (живой BPMkit) — тестам не виден.
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: None)
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: False)
    monkeypatch.setattr(releases.mcp_mutex, "pinned_server_running", lambda: False)
    # Копия бинаря в кэше версий (вне каталога установки), из которой исполняется
    # перенесённый сервер, — по образцу самопереноса поставки.
    cache = tmp_path / "LocalAppData" / "BPMkit" / "run" / "1.3.19-0a1b2c3d" / "bpmkit.exe"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"MZ stary 1.3.19 (kopiya)")
    _CACHE["copy"] = str(cache)
    return state, ctx, binary, marker


#: Путь копии в кэше версий текущего теста (кладёт фикстура `env`).
_CACHE: dict = {}

#: Настоящее чтение маркера процесса (фикстура `env` его глушит).
_REAL_READ_RUNTIME_MARKER = releases.read_runtime_marker


def _settings(**overrides) -> CompanionSettings:
    values = {"enabled": True, "update_mode": "auto", "update_ring": "early"}
    values.update(overrides)
    return CompanionSettings(**values)


def _check(version="1.3.20", current="1.3.19", **extra) -> dict:
    out = {"available": True, "latest": version, "current": current, "target": version,
           "requires_installer": False}
    out.update(extra)
    return out


def _stub_channel(monkeypatch, calls, *, installer=True, apply_error=None):
    """Подменить подготовку/установку: журнал вызовов, установщик есть или нет."""
    def stage_installer(client, state, ctx, version="latest"):
        calls.log.append(("stage_installer", version))
        if not installer:
            raise ChannelError("нет", kind="installer_not_available")
        record = {"version": version, "filename": f"bpmkit-setup-{version}.exe",
                  "path": "x", "sha256": "0" * 64}
        state.releases["installer_staged"] = dict(record)
        return record

    def stage(client, state, ctx, version="latest", **kw):
        calls.log.append(("stage", version))
        return {"version": version, "filename": f"bpmkit-{version}.exe", "path": "y"}

    def apply_installer(state, ctx, *, target=None, swap_busy=False):
        calls.log.append(("apply_installer", target, swap_busy,
                          dict(state.releases.get("auto") or {})))
        if apply_error is not None:
            raise apply_error
        return {"launched": True, "pid": 77, "log": "setup.log"}

    def apply_staged(state, ctx, *, target=None, swap_busy=False):
        calls.log.append(("apply_staged", swap_busy))
        if apply_error is not None:
            raise apply_error
        return {"applied": True, "backup": "b.exe", "old_path": "o", "restart_required": True}

    monkeypatch.setattr(releases, "stage_installer", stage_installer)
    monkeypatch.setattr(releases, "stage", stage)
    monkeypatch.setattr(releases, "apply_installer", apply_installer)
    monkeypatch.setattr(releases, "apply_staged", apply_staged)


def _run(state, ctx, *, check=None, settings=None, trigger="schedule"):
    return autoupdate.execute(state, _Session(object(), ctx), settings or _settings(),
                              trigger=trigger, now=NOW, check=check or _check())


def test_execute_applies_installer_and_records_before_launch(env, monkeypatch):
    state, ctx, binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["ok"], payload["decision"]) == (True, "applied")
    assert (payload["version"], payload["current"]) == ("1.3.20", "1.3.19")
    assert payload["artifact"]["kind"] == "installer"
    name, target, swap_busy, auto_at_launch = calls.log[-1]
    assert (name, target, swap_busy) == ("apply_installer", "1.3.20", False), (
        "сервер не запущен — /SWAPBUSY не нужен")
    assert auto_at_launch["applied_version"] == "1.3.20", (
        "запись «поставлено автоматически» обязана лечь ДО запуска установщика")
    auto = state.releases["auto"]
    assert auto["binary"] == str(binary) and auto["via"] == "installer"
    assert auto["previous_version"] == "1.3.19" and auto["trigger"] == "schedule"
    assert Path(auto["backup"]).read_bytes() == b"MZ stary 1.3.19", "запасная точка отката"
    # установщик работает в фоне: его запуск — ещё не установка (applied пишет сверка).
    assert state.releases["last_auto_event"]["kind"] == "install_started"
    assert auto["verified_at"] is None
    assert auto["previous_sha256"] == _sha(b"MZ stary 1.3.19")
    assert state.releases["last_auto_decision"]["decision"] == "applied"


def test_execute_falls_back_to_exe_path(env, monkeypatch):
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls, installer=False)

    payload = _run(state, ctx)

    assert payload["decision"] == "applied"
    assert payload["artifact"]["kind"] == "exe"
    assert ("apply_staged", False) in calls.log
    assert state.releases["auto"]["via"] == "exe"
    assert state.releases["auto"]["backup"] == "b.exe"


def test_execute_requires_installer_without_installer_is_skipped(env, monkeypatch):
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls, installer=False)

    payload = _run(state, ctx, check=_check(requires_installer=True))

    assert (payload["decision"], payload["reason"]) == ("skipped", "requires_installer")
    assert not [c for c in calls.log if c[0] in ("stage", "apply_staged", "apply_installer")]


def test_execute_paused_does_not_even_download(env, monkeypatch):
    state, ctx, _binary, _marker = env
    state.releases["rollout"] = {"paused": True}
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("skipped", "paused")
    assert calls.log == []


def test_execute_ring_waits_but_prepares_in_advance(env, monkeypatch):
    state, ctx, _binary, _marker = env
    state.releases["rollout"] = {"paused": False, "stable_after": "2026-10-22T12:00:00Z"}
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx, settings=_settings(update_ring="stable"))

    assert (payload["decision"], payload["reason"]) == ("waiting", "ring")
    assert [c[0] for c in calls.log] == ["stage_installer"]
    assert payload["artifact"]["kind"] == "installer"
    assert state.releases.get("auto") is None


def test_execute_machine_scope_behaves_like_notify(env, monkeypatch):
    state, ctx, _binary, _marker = env
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda binary: False)
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("skipped", "machine_scope")
    assert [c[0] for c in calls.log] == ["stage_installer"], "подготовка — как в notify"


def test_execute_notify_prepares_without_installing(env, monkeypatch):
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    def no_probe(binary):
        raise AssertionError("в notify каталог установки на запись не проверяется")

    monkeypatch.setattr(autoupdate, "install_dir_writable", no_probe)

    payload = _run(state, ctx, settings=_settings(update_mode="notify"))

    assert (payload["decision"], payload["reason"]) == ("skipped", "mode_notify")
    assert [c[0] for c in calls.log] == ["stage_installer"]


def test_execute_reuses_already_staged_installer(env, monkeypatch):
    state, ctx, _binary, _marker = env
    staged = Path(ctx.workdir) / "bpmkit-setup-1.3.20.exe"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"MZ")
    state.releases["installer_staged"] = {"version": "1.3.20", "path": str(staged),
                                          "filename": staged.name}
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert payload["artifact"]["reused"] is True
    assert [c[0] for c in calls.log] == ["apply_installer"], "второй раз не качаем"


def test_execute_pending_restart_stages_but_does_not_install_on_top(env, monkeypatch):
    state, ctx, _binary, _marker = env
    state.releases["auto"] = {"applied_version": "1.3.19", "confirmed_at": None,
                              "via": "exe", "binary": ctx.binary_path}
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("staged", "pending_restart")
    assert [c[0] for c in calls.log] == ["stage_installer"]


def test_execute_waits_while_installer_is_running(env, monkeypatch):
    state, ctx, _binary, _marker = env
    monkeypatch.setattr(releases, "installer_status",
                        lambda st, **k: {"staged": None, "launched": {"running": True}})
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("waiting", "installer_running")
    assert not [c for c in calls.log if c[0] == "apply_installer"]


def test_execute_second_process_waits_on_machine_lock(env, monkeypatch):
    state, ctx, _binary, _marker = env
    lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("{}", encoding="utf-8")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("waiting", "busy_other_process")
    assert calls.log == []
    assert lock.exists(), "чужой замок не снимается"


def test_execute_stale_lock_is_taken_over(env, monkeypatch):
    state, ctx, _binary, _marker = env
    lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("{}", encoding="utf-8")
    old = time.time() - autoupdate.LOCK_STALE_SEC - 10
    os.utime(lock, (old, old))
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert payload["decision"] == "applied"
    assert not lock.exists(), "свой замок снимается после установки"


@pytest.mark.parametrize("error,expected", [
    (ChannelError("занят", kind="mcp_running"), ("waiting", "busy")),
    (ChannelError("нет сети", kind="offline"), ("waiting", "offline")),
    (ChannelError("UAC", kind="elevation_required"), ("skipped", "machine_scope")),
    (RuntimeError("неожиданное"), ("waiting", "unknown")),
])
def test_execute_apply_failure_is_payload_and_reverts_record(env, monkeypatch, error, expected):
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls, apply_error=error)

    payload = _run(state, ctx)

    assert payload["ok"] is False
    assert (payload["decision"], payload["reason"]) == expected
    assert state.releases.get("auto") is None, "незапущенная установка не ждёт подтверждения"
    assert state.releases.get("last_auto_event") is None


def test_execute_stage_network_error_is_waiting(env, monkeypatch):
    state, ctx, _binary, _marker = env

    def offline(*a, **k):
        raise ChannelError("обрыв", kind="offline")

    monkeypatch.setattr(releases, "stage_installer", offline)

    payload = _run(state, ctx)

    assert (payload["ok"], payload["decision"], payload["reason"]) == (False, "waiting", "offline")


def test_execute_end_to_end_with_real_installer_channel(env, monkeypatch):
    """Настоящие `stage_installer`/`apply_installer` поверх подставного бэкенда: подпись
    проверяется, установщик запускается тихо (сервер не запущен — без /SWAPBUSY)."""
    state, ctx, _binary, _marker = env
    blob = _blob("1.3.20")
    filename = "bpmkit-setup-1.3.20.exe"
    client = FakeClient(_installer_meta("1.3.20", blob, filename=filename), blob,
                        sidecar=_installer_sidecar(filename, blob))
    launched = {}

    class _FakeProcess:
        pid = 4545

    def _fake_popen(args, **kwargs):
        launched["args"] = list(args)
        return _FakeProcess()

    monkeypatch.setattr("subprocess.Popen", _fake_popen)

    payload = autoupdate.execute(state, _Session(client, ctx), _settings(), trigger="logon",
                                 now=NOW, check=_check())

    assert payload["decision"] == "applied", payload
    assert launched["args"][0].endswith(filename)
    assert releases.SWAPBUSY_FLAG not in launched["args"], "сервер не запущен — без ключа"
    assert "/VERYSILENT" in launched["args"]


def _damage(path) -> None:
    """Испортить один байт, не меняя размера и PE-заголовка."""
    data = bytearray(Path(path).read_bytes())
    data[-1] ^= 0xFF
    Path(path).write_bytes(bytes(data))


@pytest.mark.parametrize("damage", ["byte", "no_pe_header", "outside_staging"])
def test_execute_damaged_staged_installer_is_dropped_and_downloaded_again(env, monkeypatch,
                                                                          damage):
    """Испорченный на диске установщик не запускается, файл и запись снимаются,
    следующий проход скачивает его заново и ставит. Файл вне папки подготовленных
    не удаляется — снимается только запись."""
    state, ctx, _binary, _marker = env
    blob = _blob("1.3.20")
    filename = "bpmkit-setup-1.3.20.exe"
    client = FakeClient(_installer_meta("1.3.20", blob, filename=filename), blob,
                        sidecar=_installer_sidecar(filename, blob))
    launched = []

    class _FakeProcess:
        pid = 4545

    monkeypatch.setattr("subprocess.Popen",
                        lambda args, **kw: launched.append(list(args)) or _FakeProcess())

    def run(mode="auto"):
        return autoupdate.execute(state, _Session(client, ctx), _settings(update_mode=mode),
                                  now=NOW, check=_check())

    staged = Path(run("notify")["artifact"]["path"])
    damaged = staged
    record = state.releases["installer_staged"]
    if damage == "outside_staging":
        damaged = Path(ctx.workdir) / "staging" / ".." / filename
        damaged.write_bytes(blob)
        record["path"] = str(damaged)
    if damage == "no_pe_header":
        # сумма и подпись сходятся с записью, а исполняемого заголовка нет
        headless = b"XX" + blob[2:]
        damaged.write_bytes(headless)
        record["sidecar"] = _installer_sidecar(filename, headless)
        record["sha256"] = record["sidecar"]["sha256"]
    else:
        _damage(damaged)
    state.save()
    downloads = len(client.file_calls)

    payload = run()

    reason = "artifact_type_mismatch" if damage == "no_pe_header" else "integrity_mismatch"
    assert (payload["ok"], payload["reason"]) == (False, reason)
    assert launched == []
    assert damaged.exists() == (damage == "outside_staging")
    assert CompanionState.load(state.path).releases.get("installer_staged") is None
    assert len(client.file_calls) == downloads

    assert run()["decision"] == "applied"
    assert len(client.file_calls) == downloads + 1
    assert launched and staged.read_bytes() == blob


def test_apply_staged_damaged_file_is_dropped_and_downloaded_again(env):
    """Тот же ремонт на пути «только exe» (`apply_staged`)."""
    state, ctx, binary, _marker = env
    client, blob, _meta = _client("1.3.20")
    staged = Path(releases.stage(client, state, ctx)["path"])
    _damage(staged)

    with pytest.raises(ChannelError) as excinfo:
        releases.apply_staged(state, ctx)

    assert excinfo.value.kind == "integrity_mismatch"
    assert not staged.exists()
    assert CompanionState.load(state.path).releases.get("staged") is None
    downloads = len(client.file_calls)
    releases.stage(client, state, ctx)
    assert len(client.file_calls) == downloads + 1
    assert releases.apply_staged(state, ctx)["applied"] is True
    assert binary.read_bytes() == blob


@pytest.mark.parametrize("refusal", ["artifact_signature_invalid", "busy_file"])
@pytest.mark.parametrize("kind", ["installer", "exe"])
def test_apply_refusal_without_damage_keeps_staged_file(env, monkeypatch, kind, refusal):
    """Отказ подписи и файл, занятый другим процессом, повторным скачиванием не
    лечатся — файл и запись остаются, следующий проход берёт их же."""
    state, ctx, _binary, _marker = env
    if kind == "installer":
        blob = _blob("1.3.20")
        filename = "bpmkit-setup-1.3.20.exe"
        client = FakeClient(_installer_meta("1.3.20", blob, filename=filename), blob,
                            sidecar=_installer_sidecar(filename, blob))
        staged = releases.stage_installer(client, state, ctx, "1.3.20")
        slot, apply, make_sidecar = "installer_staged", releases.apply_installer, _installer_sidecar
    else:
        def no_installer(*a, **k):
            raise ChannelError("нет", kind="installer_not_available")

        monkeypatch.setattr(releases, "stage_installer", no_installer)
        client, blob, _meta = _client("1.3.20")
        staged = releases.stage(client, state, ctx)
        slot, apply, make_sidecar = "staged", releases.apply_staged, _sidecar
    downloads = len(client.file_calls)
    if refusal == "busy_file":
        def locked(path):
            raise PermissionError(13, "занят другим процессом", str(path))

        monkeypatch.setattr(signature, "sha256_file", locked)
        expected = "integrity_mismatch"
    else:
        state.releases[slot]["sidecar"] = make_sidecar(staged["filename"], blob,
                                                       seed=OTHER_SEED)
        expected = refusal

    with pytest.raises(ChannelError) as excinfo:
        apply(state, ctx)

    assert excinfo.value.kind == expected
    assert Path(staged["path"]).read_bytes() == blob
    assert state.releases[slot]["path"] == staged["path"]
    assert autoupdate._stage_artifact(client, state, ctx, _check(), "1.3.20")["reused"]
    assert len(client.file_calls) == downloads


def test_precheck_without_network():
    assert autoupdate.precheck(_settings(enabled=False))["reason"] == "channel_disabled"
    assert autoupdate.precheck(_settings(update_mode="off"))["reason"] == "mode_off"
    assert autoupdate.precheck(_settings()) is None


# --------------------------------------------------------------------------------------
# Автооткат и подтверждение
# --------------------------------------------------------------------------------------
def _pending(state, binary, *, via="installer", backup=None, swap_busy=False):
    state.releases["auto"] = {"applied_version": "1.3.20", "previous_version": "1.3.19",
                              "binary": str(binary), "backup": backup, "via": via,
                              "applied_at": "2026-10-20T11:00:00Z", "swap_busy": swap_busy,
                              "confirmed_at": None}


def _unconfirmed(result) -> bool:
    """Исход сверки без подтверждения рабочим стартом: ничего не произошло либо поставка
    только сверена с диском (`installed`)."""
    return result is None or result.get("kind") == "installed"


def _marker(path, *, version="1.3.20", attempts=2, ok=False,
            first="2026-10-20T11:50:00Z", last="2026-10-20T11:55:00Z", ok_at=None):
    if ok and ok_at is None:
        ok_at = last
    path.write_text(json.dumps({"version": version, "attempts": attempts, "ok": ok,
                                "first_attempt_at": first,
                                "last_attempt_at": last, "ok_at": ok_at}), encoding="utf-8")


def _broken_install(binary):
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    old.write_bytes(binary.read_bytes())
    binary.write_bytes(b"MZ slomannyj 1.3.20")
    manifest = binary.parent.parent / "manifest.json"
    manifest.write_text(json.dumps({"version": "1.3.20"}), encoding="utf-8")
    return old


def test_rollback_after_two_failed_starts(env):
    state, _ctx, binary, marker = env
    old = _broken_install(binary)
    sidecar = binary.with_name(binary.name + ".sha256")
    sidecar.write_text("0" * 64 + "  bpmkit.exe\n", encoding="utf-8")
    _pending(state, binary, swap_busy=True)  # `.old` — от ЭТОЙ установки (/SWAPBUSY)
    _marker(marker)

    payload = autoupdate.maybe_rollback(state, now=NOW, trigger="logon")

    assert payload["decision"] == "rolled_back"
    assert binary.read_bytes() == b"MZ stary 1.3.19"
    bad = binary.with_name(binary.name + releases.BAD_SUFFIX)
    assert bad.read_bytes() == b"MZ slomannyj 1.3.20"
    assert not old.exists()
    rel = state.releases
    assert rel["bad_versions"] == ["1.3.20"]
    event = rel["last_auto_event"]
    assert (event["kind"], event["from"], event["to"]) == ("rolled_back", "1.3.20", "1.3.19")
    assert rel["current"]["version"] == "1.3.19"
    assert rel["restart_required"] is True
    assert rel["auto"] is None
    manifest = json.loads((binary.parent.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.3.19", "версия поставки — вслед за бинарём"
    assert not sidecar.read_text(encoding="utf-8").startswith("0" * 64), "эталон sha пересчитан"
    # Плохая версия больше не ставится автоматически.
    assert _decide(bad_versions=rel["bad_versions"])[:2] == ("skipped", "bad_version")


@pytest.mark.parametrize("marker_kwargs", [
    {"attempts": 1},
    {"ok": True},
    {"version": "1.3.19"},
    {"last": "2026-10-20T11:59:30Z"},
])
def test_rollback_not_yet(env, marker_kwargs):
    state, _ctx, binary, marker = env
    _broken_install(binary)
    _pending(state, binary)
    _marker(marker, **marker_kwargs)

    assert autoupdate.maybe_rollback(state, now=NOW) is None
    assert binary.read_bytes() == b"MZ slomannyj 1.3.20"


def test_rollback_from_backup_copy_when_no_old(env):
    state, _ctx, binary, marker = env
    backup = binary.parent.parent / "backup-1.3.19.exe"
    backup.write_bytes(b"MZ stary 1.3.19")
    binary.write_bytes(b"MZ slomannyj 1.3.20")
    _pending(state, binary, backup=str(backup))
    _marker(marker)

    payload = autoupdate.maybe_rollback(state, now=NOW)

    assert payload["decision"] == "rolled_back"
    assert binary.read_bytes() == b"MZ stary 1.3.19"
    assert backup.is_file(), "копия не расходуется"


def test_rollback_without_source_marks_bad_and_says_so(env):
    state, _ctx, binary, marker = env
    binary.write_bytes(b"MZ slomannyj 1.3.20")
    _pending(state, binary)
    _marker(marker)

    payload = autoupdate.maybe_rollback(state, now=NOW)

    assert (payload["decision"], payload["reason"]) == ("skipped", "rollback_unavailable")
    assert state.releases["bad_versions"] == ["1.3.20"]
    assert state.releases["last_auto_event"]["kind"] == "rollback_failed"
    assert binary.read_bytes() == b"MZ slomannyj 1.3.20"


def test_reconcile_confirms_working_start(env):
    state, _ctx, binary, marker = env
    _pending(state, binary)
    _marker(marker, attempts=1, ok=True)

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "confirmed"
    assert autoupdate.pending_record(state) is None
    assert autoupdate.maybe_rollback(state, now=NOW) is None


def test_reconcile_counts_failed_installer_run(env, monkeypatch):
    state, _ctx, binary, _marker_path = env
    _pending(state, binary)
    state.releases["installer_launched"] = {"pid": 0, "log": "setup.log",
                                            "launched_at": "2026-10-20T11:00:00Z"}

    result = autoupdate.reconcile_pending(state, now=NOW)

    assert result["kind"] == "install_failed"
    assert state.releases["auto"] is None
    assert state.releases["auto_failures"] == {"1.3.20": 1}
    assert state.releases["last_auto_event"]["kind"] == "install_failed"


def test_reconcile_keeps_waiting_when_installer_did_its_job(env):
    """Поставка на диске уже новая, рабочего старта ещё не было — сверка поставки один раз
    (`installed`), дальше ждём перезапуска хоста."""
    state, _ctx, binary, _marker_path = env
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    _pending(state, binary)

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "installed"
    assert autoupdate.reconcile_pending(state, now=NOW) is None
    assert autoupdate.pending_record(state) is not None


def test_reconcile_confirms_by_runtime_marker_when_server_has_no_startup_marker(env, monkeypatch):
    """Сервер без `mcp_startup.json` (версия до маркера) — подтверждение по маркеру
    работающего процесса, иначе автоматика встала бы на первой же версии навсегда."""
    state, _ctx, binary, _marker_path = env
    _pending(state, binary)
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: {
        "version": "1.3.20", "started_at": "2026-10-20T11:30:00Z", "pid": 1,
        "frozen": True, "binary": str(binary)})

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "confirmed"
    assert state.releases["auto"]["confirmed_via"] == "runtime"


def test_reconcile_ignores_runtime_marker_started_before_install(env, monkeypatch):
    state, _ctx, binary, _marker_path = env
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    _pending(state, binary)
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: {
        "version": "1.3.20", "started_at": "2026-10-20T10:30:00Z", "pid": 1,
        "frozen": True, "binary": str(binary)})

    # поставка сверена (`installed`), но рабочий старт не подтверждён
    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "installed"
    assert autoupdate.pending_record(state) is not None



# --------------------------------------------------------------------------------------
# Окно простоя: при работающем сервере — ждать; подмена — только при самопереносе
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("overrides,expected", [
    ({"server_running": True}, ("waiting", "mcp_running", True, False)),
    ({"server_running": True, "self_relocate": True}, ("applied", "policy_ok", True, True)),
    ({"server_running": False, "self_relocate": False}, ("applied", "policy_ok", True, True)),
    ({"server_running": True, "pending_restart": True}, ("staged", "pending_restart", True, False)),
])
def test_decide_idle_window(overrides, expected):
    """Работающий MCP-сервер: живой процесс после подмены своего exe ломается (ленивые
    импорты PyInstaller читают новый файл) — подмена только при самопереносе."""
    assert _decide(**overrides) == expected


def _relocating_install(binary, *, features=("self_relocate",), where="root"):
    manifest = (binary.parent.parent if where == "root" else binary.parent) / "manifest.json"
    manifest.write_text(json.dumps({"version": "1.3.19", "features": list(features)}),
                        encoding="utf-8")


_UNSET = object()


def _runtime(monkeypatch, *, relocated, pid=None, binary="", version="1.3.19",
             started_at="2026-10-20T09:00:00Z", relocated_binary=_UNSET):
    """Маркер работающего процесса: по умолчанию — ЖИВОЙ процесс (этот); перенесённый —
    из копии в кэше версий (`relocated_binary`), `binary` — установленный exe."""
    copy = (_CACHE.get("copy", "") if relocated else "") if relocated_binary is _UNSET \
        else relocated_binary
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: {
        "version": version, "started_at": started_at,
        "pid": os.getpid() if pid is None else pid, "frozen": True,
        "binary": binary, "relocated": relocated,
        "relocated_from": binary if relocated else "", "relocated_binary": copy})


@pytest.mark.parametrize("where", ["root", "server"])
def test_self_relocate_needs_feature_and_runtime_flag(env, monkeypatch, where):
    _state, _ctx, binary, _marker = env
    _relocating_install(binary, where=where)
    _runtime(monkeypatch, relocated=True)
    assert autoupdate.self_relocate_active(binary) is True

    _runtime(monkeypatch, relocated=False)
    assert autoupdate.self_relocate_active(binary) is False, "процесс не перенесён"

    _relocating_install(binary, features=("other",), where=where)
    _runtime(monkeypatch, relocated=True)
    assert autoupdate.self_relocate_active(binary) is False, "поставка не умеет самоперенос"


def test_self_relocate_without_manifest_or_marker_is_false(env, monkeypatch):
    _state, _ctx, binary, _marker = env  # manifest.json фикстуры — без features
    _runtime(monkeypatch, relocated=True)
    assert autoupdate.self_relocate_active(binary) is False
    _relocating_install(binary)
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: None)
    assert autoupdate.self_relocate_active(binary) is False


def test_execute_waits_while_server_runs_and_does_not_swap(env, monkeypatch):
    state, ctx, _binary, _marker = env
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("waiting", "mcp_running")
    assert [c[0] for c in calls.log] == ["stage_installer"], "скачать заранее — можно"
    assert state.releases.get("auto") is None


def test_execute_swaps_only_with_self_relocation(env, monkeypatch):
    state, ctx, binary, _marker = env
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    _relocating_install(binary)
    _runtime(monkeypatch, relocated=True)
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert payload["decision"] == "applied"
    name, target, swap_busy, _auto = calls.log[-1]
    assert (name, swap_busy) == ("apply_installer", True), "/SWAPBUSY — только при самопереносе"


def test_execute_idle_server_installs_without_swapbusy(env, monkeypatch):
    """Сервер не запущен — установщик без /SWAPBUSY (подменять нечего)."""
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    _run(state, ctx)

    name, _target, swap_busy, _auto = calls.log[-1]
    assert (name, swap_busy) == ("apply_installer", False)


def test_execute_exe_path_swap_only_with_self_relocation(env, monkeypatch):
    state, ctx, binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls, installer=False)
    _run(state, ctx)
    assert ("apply_staged", False) in calls.log

    state.releases["auto"] = None
    state.save()  # под замком общие ключи перечитываются с диска
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    _relocating_install(binary)
    _runtime(monkeypatch, relocated=True)
    calls2 = _Calls()
    _stub_channel(monkeypatch, calls2, installer=False)
    payload = _run(state, ctx)
    assert ("apply_staged", True) in calls2.log, payload


def test_exit_trigger_is_an_ordinary_pass_and_logged(env, monkeypatch):
    """`exit` (сервер при выходе из хоста) — обычный проход политики; триггер — в событии."""
    state, ctx, _binary, _marker = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)
    assert "exit" in autoupdate.TRIGGERS

    payload = _run(state, ctx, trigger="exit")

    assert (payload["decision"], payload["trigger"]) == ("applied", "exit")
    assert state.releases["last_auto_event"]["trigger"] == "exit"
    assert state.releases["last_auto_decision"]["trigger"] == "exit"



@pytest.mark.parametrize("manifest,expected", [
    # основной путь: признак поставки в `_meta["pro.bpmkit"]` (верхний `features` ломает
    # упаковку MCPB — её схема manifest строгая)
    ({"_meta": {"pro.bpmkit": {"features": ["self_relocate"]}}}, True),
    # запасной путь — верхнеуровневый `features`
    ({"features": ["self_relocate"]}, True),
    ({"_meta": {"pro.bpmkit": {"features": ["other"]}}, "features": ["self_relocate"]}, True),
    # мусор и отсутствие — признака нет
    ({"_meta": {"pro.bpmkit": {"features": "self_relocate"}}}, False),
    ({"_meta": {"pro.bpmkit": {"features": {"self_relocate": True}}}}, False),
    ({"_meta": {"pro.bpmkit": {}}}, False),
    ({"_meta": {"pro.bpmkit": None}}, False),
    ({"_meta": "мусор"}, False),
    ({"features": "self_relocate"}, False),
    ({"features": {"self_relocate": True}}, False),
    ({"version": "1.3.19"}, False),
])
def test_self_relocate_feature_location_in_manifest(env, monkeypatch, manifest, expected):
    _state, _ctx, binary, _marker = env
    (binary.parent.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    _runtime(monkeypatch, relocated=True)

    assert autoupdate.self_relocate_active(binary) is expected



# --------------------------------------------------------------------------------------
# Маркер старта засчитывается только ПОСЛЕ автоустановки; источник отката — копия ЭТОЙ
# установки, `.old` — запасной
# --------------------------------------------------------------------------------------
def test_marker_older_than_install_neither_confirms_nor_rolls_back(env):
    """Смоук/VM на машине кольца early написали маркер этой версии ДО установки: он не
    доказывает ни рабочий старт, ни провал новой версии."""
    state, _ctx, binary, marker = env
    _broken_install(binary)
    _pending(state, binary)  # applied_at 11:00
    _marker(marker, attempts=3, first="2026-10-20T09:00:00Z", last="2026-10-20T09:10:00Z")

    assert autoupdate.maybe_rollback(state, now=NOW) is None
    assert _unconfirmed(autoupdate.reconcile_pending(state, now=NOW))
    assert binary.read_bytes() == b"MZ slomannyj 1.3.20"

    _marker(marker, attempts=1, ok=True, first="2026-10-20T09:00:00Z",
            last="2026-10-20T09:00:05Z", ok_at="2026-10-20T09:00:06Z")
    assert _unconfirmed(autoupdate.reconcile_pending(state, now=NOW))
    assert autoupdate.pending_record(state) is not None, "старый ok не подтверждает установку"


def test_marker_attempts_before_install_are_not_counted(env):
    """Счётчик маркера этой версии в момент установки (смоук того же exe до неё)
    запоминается: откат — только при двух попытках СВЕРХ него."""
    state, _ctx, binary, marker = env
    _broken_install(binary)
    _pending(state, binary, swap_busy=True)
    state.releases["auto"]["startup_attempts_at_install"] = 2
    _marker(marker, attempts=3, first="2026-10-20T10:00:00Z", last="2026-10-20T11:55:00Z")

    assert autoupdate.maybe_rollback(state, now=NOW) is None, "после установки — 1 попытка"

    _marker(marker, attempts=4, first="2026-10-20T10:00:00Z", last="2026-10-20T11:55:00Z")
    assert autoupdate.maybe_rollback(state, now=NOW)["decision"] == "rolled_back"


def test_apply_resets_sticky_marker_of_same_version(env, monkeypatch):
    """Маркер ТОЙ ЖЕ версии с `ok=true`, оставшийся до автоустановки (смоук, сервер из
    исходников), сервер для той же версии не сбрасывает — установка переносит его в
    `.prev` и начинает счёт с нуля. Маркер другой версии не трогается."""
    state, ctx, _binary, marker = env
    _marker(marker, version="1.3.20", attempts=3, ok=True, first="2026-10-19T09:00:00Z",
            last="2026-10-19T09:30:00Z", ok_at="2026-10-19T09:00:05Z")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    assert _run(state, ctx)["decision"] == "applied"

    record = state.releases["auto"]
    assert record["startup_attempts_at_install"] == 0
    assert record["workdir"] == str(Path(ctx.workdir))
    assert not marker.exists()
    prev = marker.with_name(marker.name + ".prev")
    assert json.loads(prev.read_text(encoding="utf-8"))["ok"] is True

    # Сервер установленной версии начинает свой маркер — рабочий старт подтверждает.
    _marker(marker, version="1.3.20", attempts=1, ok=True, first="2026-10-20T12:10:00Z",
            last="2026-10-20T12:10:00Z", ok_at="2026-10-20T12:10:05Z")
    assert autoupdate.reconcile_pending(state, now="2026-10-20T12:20:00Z")["kind"] == "confirmed"


def test_apply_keeps_marker_of_other_version(env, monkeypatch):
    state, ctx, _binary, marker = env
    _marker(marker, version="1.3.19", attempts=5, ok=True, ok_at="2026-10-19T09:00:05Z")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    _run(state, ctx)

    assert json.loads(marker.read_text(encoding="utf-8"))["version"] == "1.3.19"


def test_apply_refuses_when_sticky_marker_cannot_be_reset(env, monkeypatch):
    state, ctx, _binary, _marker_path = env
    monkeypatch.setattr(autoupdate, "_reset_startup_marker", lambda version: "занят")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["ok"], payload["decision"], payload["reason"]) == (
        False, "waiting", "startup_marker_busy")
    assert not [c for c in calls.log if c[0] == "apply_installer"]
    assert state.releases.get("auto") is None


def test_sticky_ok_before_install_does_not_block_rollback(env):
    """`ok` с меткой ДО установки — не про установленный файл: две неудачные попытки
    сверх счётчика при установке — откат (а не вечное ожидание)."""
    state, _ctx, binary, marker = env
    _broken_install(binary)
    _pending(state, binary, swap_busy=True)
    state.releases["auto"]["startup_attempts_at_install"] = 3
    marker.write_text(json.dumps({
        "version": "1.3.20", "attempts": 6, "ok": True,
        "first_attempt_at": "2026-10-19T09:00:00Z", "last_attempt_at": "2026-10-20T11:50:00Z",
        "ok_at": "2026-10-19T09:00:05Z"}), encoding="utf-8")

    assert _unconfirmed(autoupdate.reconcile_pending(state, now=NOW)), "старый ok — не подтверждение"
    assert autoupdate.maybe_rollback(state, now=NOW)["decision"] == "rolled_back"


def test_rollback_prefers_this_installs_backup_over_old(env):
    """`.old` мог остаться от ПРЕДЫДУЩЕЙ подмены (позапрошлая версия) — откат «через
    версию»; первой берётся копия, снятая этой установкой."""
    state, _ctx, binary, marker = env
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    old.write_bytes(b"MZ pozaproshlaya 1.3.18")
    backup = binary.parent.parent / "backup-1.3.19.exe"
    backup.write_bytes(b"MZ stary 1.3.19")
    binary.write_bytes(b"MZ slomannyj 1.3.20")
    _pending(state, binary, backup=str(backup))
    _marker(marker)

    payload = autoupdate.maybe_rollback(state, now=NOW)

    assert payload["decision"] == "rolled_back"
    assert binary.read_bytes() == b"MZ stary 1.3.19"
    assert old.read_bytes() == b"MZ pozaproshlaya 1.3.18", ".old не тронут"


def test_self_relocate_needs_live_process_running_from_cache_copy(env, monkeypatch):
    """Маркер умершего процесса или процесса, исполняющегося из самого `bpmkit.exe`, —
    не самоперенос: файл держит (или может держать) сервер."""
    _state, _ctx, binary, _marker = env
    _relocating_install(binary)
    monkeypatch.setattr(autoupdate, "_pid_alive", lambda pid: False)
    _runtime(monkeypatch, relocated=True)
    assert autoupdate.self_relocate_active(binary) is False, "процесс маркера не жив"

    monkeypatch.setattr(autoupdate, "_pid_alive", lambda pid: True)
    _runtime(monkeypatch, relocated=True, relocated_binary=str(binary))
    assert autoupdate.self_relocate_active(binary) is False, "исполняется из bpmkit.exe"
    inside = binary.parent / "cache" / "bpmkit.exe"
    inside.parent.mkdir()
    inside.write_bytes(b"MZ")
    _runtime(monkeypatch, relocated=True, relocated_binary=str(inside))
    assert autoupdate.self_relocate_active(binary) is False, "копия в каталоге установки"
    _runtime(monkeypatch, relocated=True, relocated_binary="")
    assert autoupdate.self_relocate_active(binary) is False, "откуда — не известно"
    _runtime(monkeypatch, relocated=True,
             relocated_binary=str(binary.parent.parent.parent / "net" / "bpmkit.exe"))
    assert autoupdate.self_relocate_active(binary) is False, "копии на диске нет"
    _runtime(monkeypatch, relocated=True)
    assert autoupdate.self_relocate_active(binary) is True
    monkeypatch.setattr(releases.mcp_mutex, "pinned_server_running", lambda: True)
    assert autoupdate.self_relocate_active(binary) is False, (
        "виден BPMkitMcpServerPinned — второй сервер держит сам bpmkit.exe")


def test_self_relocate_contract_with_copy_marker_sample(env, monkeypatch, tmp_path):
    """Контракт с самопереносом поставки: образец `mcp_runtime.json`, который пишет копия
    (`binary` — установленный exe, путь копии — `relocated_binary`)."""
    _state, _ctx, binary, _marker = env
    _relocating_install(binary)
    marker = tmp_path / "mcp_runtime.json"
    sample = {"version": "1.3.19", "started_at": "2026-10-20T09:00:00Z", "pid": os.getpid(),
              "frozen": True, "binary": str(binary), "relocated": True,
              "relocated_from": str(binary), "relocated_binary": _CACHE["copy"]}
    marker.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(releases, "read_runtime_marker", _REAL_READ_RUNTIME_MARKER)
    monkeypatch.setattr(releases, "_runtime_marker_path", lambda: marker)

    read = releases.read_runtime_marker()
    assert (read["binary"], read["relocated_binary"], read["relocated_from"]) == (
        str(binary), _CACHE["copy"], str(binary)), "поле relocated_binary не выбрасывается"
    assert autoupdate.self_relocate_active(binary) is True

    # Обычный процесс (прежние пять полей) — не самоперенос.
    marker.write_text(json.dumps({key: sample[key] for key in (
        "version", "started_at", "pid", "frozen", "binary")}), encoding="utf-8")
    assert releases.read_runtime_marker()["relocated_binary"] == ""
    assert autoupdate.self_relocate_active(binary) is False


# --------------------------------------------------------------------------------------
# Ревью: повторная установка, битый конфиг, живой процесс, несогласованный `.old`,
# неизвестная версия, два процесса, пауза без метки, окно простоя под замком
# --------------------------------------------------------------------------------------
class _VersionClient(FakeClient):
    """Подставной бэкенд с `GET /v1/version/latest` (раскатка) поверх релизного канала."""

    def __init__(self, *a, latest=None, rollout=None, **k):
        super().__init__(*a, **k)
        self._latest = latest
        self._rollout = rollout if rollout is not None else {"paused": False}

    def get_json(self, path, *, params=None, authorized=True, etag=None):
        if path == "/v1/version/latest":
            self.calls.append(("GET", path))
            return {"latest": self._latest, "rollout": self._rollout}, {}
        return super().get_json(path, params=params, authorized=authorized, etag=etag)


def test_installed_by_installer_is_not_installed_again(env, monkeypatch):
    """Установщик не пишет `releases.current`; после установки и подтверждения та же
    версия не ставится снова — установленную версию даёт `manifest.json` поставки."""
    from tests.test_companion_releases import _meta

    state, ctx, binary, _m = env
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    ctx.mcp_version = "1.3.20"
    state.releases["current"] = {"version": "1.3.19", "applied_at": "2026-10-01T00:00:00Z",
                                 "path": str(binary)}
    state.releases["auto"] = {"applied_version": "1.3.20", "previous_version": "1.3.19",
                              "binary": str(binary), "via": "installer",
                              "applied_at": "2026-10-20T10:00:00Z",
                              "confirmed_at": "2026-10-20T10:30:00Z"}
    blob = _blob("1.3.20")
    client = _VersionClient(_meta("1.3.20", blob), blob, latest="1.3.20")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = autoupdate.execute(state, _Session(client, ctx), _settings(),
                                 trigger="schedule", now=NOW)

    assert (payload["decision"], payload["reason"]) == ("skipped", "no_update")
    assert payload["current"] == "1.3.20"
    assert not [c for c in calls.log if c[0] in ("apply_installer", "apply_staged")]


def test_confirmation_of_installer_records_installed_version(env):
    state, _ctx, binary, marker = env
    state.releases["current"] = {"version": "1.3.19"}
    _pending(state, binary)
    _marker(marker, attempts=1, ok=True)

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "confirmed"
    assert state.releases["current"]["version"] == "1.3.20"
    assert state.releases["current"]["via"] == "installer"


def test_unknown_update_mode_or_broken_config_does_not_install(env, monkeypatch, tmp_path):
    """Битый конфиг (или незнакомый режим) — не выбор человека: автоматика ведёт себя как
    `notify` (проверяет и готовит, но не ставит) с причиной `settings_unreadable`."""
    from standkit_hub.config import SETTINGS_UNREADABLE, HubConfig

    state, ctx, _binary, _m = env
    cfg = tmp_path / "standkit-hub.json"
    cfg.write_text('{"companion": {"update_mode": "notify", "releases": {"enabled": tru',
                   encoding="utf-8")
    broken = HubConfig.load(cfg).companion
    cfg.write_text(json.dumps({"companion": {"update_mode": "turbo"}}), encoding="utf-8")
    unknown = HubConfig.load(cfg).companion

    for settings in (broken, unknown):
        assert settings.load_problem == SETTINGS_UNREADABLE
        state.releases["auto"] = None
        state.save()
        calls = _Calls()
        _stub_channel(monkeypatch, calls)
        payload = _run(state, ctx, settings=settings)
        assert (payload["decision"], payload["reason"]) == ("skipped", "settings_unreadable")
        assert [c[0] for c in calls.log] == ["stage_installer"], "подготовка — как в notify"


def test_live_process_postpones_rollback_but_never_confirms(env, monkeypatch):
    """Две попытки без `ok`, процесс этой версии жив (возможно, повис до рабочего старта):
    откат откладывается, но установка НЕ подтверждается; процесс завершился — откат."""
    state, _ctx, binary, marker = env
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    old.write_bytes(binary.read_bytes())
    binary.write_bytes(b"MZ visit 1.3.20")
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    _pending(state, binary, swap_busy=True)
    _marker(marker, attempts=2, ok=False, last="2026-10-20T11:55:00Z")
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    _runtime(monkeypatch, relocated=False, version="1.3.20", binary=str(binary),
             started_at="2026-10-20T11:55:00Z")

    assert autoupdate.maybe_rollback(state, now=NOW) is None, "жив — откат отложен"
    assert _unconfirmed(autoupdate.reconcile_pending(state, now=NOW)), "живость — не ok"
    assert autoupdate.pending_record(state) is not None
    assert not state.releases.get("bad_versions")

    _runtime(monkeypatch, relocated=False, version="1.3.20", binary=str(binary),
             started_at="2026-10-20T11:55:00Z", pid=999999)
    monkeypatch.setattr(autoupdate, "_pid_alive", lambda pid: False)
    assert autoupdate.maybe_rollback(state, now=NOW)["decision"] == "rolled_back"


def test_liveness_without_ok_never_confirms(env, monkeypatch):
    """Попытка 1 без `ok`, мьютекс держит какой-то сервер, маркер процесса этой версии —
    подтверждения нет: подтверждает только явный `ok` маркера старта."""
    state, _ctx, binary, marker = env
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    _pending(state, binary)
    _marker(marker, attempts=1, ok=False, last="2026-10-20T11:50:00Z")
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    for pid in (999999, None):
        _runtime(monkeypatch, relocated=False, version="1.3.20", binary=str(binary),
                 started_at="2026-10-20T11:50:00Z", pid=pid)
        assert _unconfirmed(autoupdate.reconcile_pending(state, now=NOW))
        assert autoupdate.pending_record(state) is not None


def test_rollback_does_not_use_inconsistent_old(env):
    """Установка без `/SWAPBUSY` `.old` не создаёт: оставшийся `.old` — от прежней подмены.
    Без копии этой установки откатывать им нельзя — честное «откатить нечем»."""
    state, _ctx, binary, marker = env
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    old.write_bytes(b"MZ pozaproshlaya 1.3.18")
    binary.write_bytes(b"MZ slomannyj 1.3.20")
    _pending(state, binary, swap_busy=False)
    _marker(marker)

    payload = autoupdate.maybe_rollback(state, now=NOW)

    assert (payload["decision"], payload["reason"]) == ("skipped", "rollback_unavailable")
    assert binary.read_bytes() == b"MZ slomannyj 1.3.20"
    assert old.read_bytes() == b"MZ pozaproshlaya 1.3.18"


@pytest.mark.parametrize("latest", [None, "", "latest", "1.3.20-beta"])
def test_unknown_version_is_never_installed(env, monkeypatch, latest):
    """Номер новой версии не известен — не проверить ни плохую версию, ни раскатку:
    `skipped / version_unknown`, ничего не качается и не ставится."""
    state, ctx, _binary, _m = env
    state.releases["bad_versions"] = ["1.3.20"]
    state.releases["rollout_version"] = "1.3.19"
    assert autoupdate.rollout_for(state.releases, latest) is None
    calls = _Calls()
    _stub_channel(monkeypatch, calls)
    check = {"available": True, "latest": latest, "current": "1.3.19", "target": "latest",
             "requires_installer": False, "reason": "version_unknown_use_latest"}

    payload = _run(state, ctx, check=check)

    assert (payload["decision"], payload["reason"]) == ("skipped", "version_unknown")
    assert calls.log == []


def test_staged_artifact_of_other_version_is_not_installed(env, monkeypatch):
    state, ctx, _binary, _m = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    def stage_other(client, st, c, version="latest"):
        calls.log.append(("stage_installer", version))
        return {"version": "1.3.21", "filename": "bpmkit-setup-1.3.21.exe", "path": "x"}

    monkeypatch.setattr(releases, "stage_installer", stage_other)

    payload = _run(state, ctx)

    assert (payload["ok"], payload["decision"], payload["reason"]) == (
        False, "skipped", "artifact_version_mismatch")
    assert not [c for c in calls.log if c[0] == "apply_installer"]


def test_second_process_bad_version_is_seen_under_lock_and_kept(env, monkeypatch):
    """Два процесса: CLI пометил версию плохой на диске, у диспетчера в памяти — старая
    копия. Под замком решение принимается по диску, а запись диспетчера не затирает
    запись CLI."""
    state, ctx, _binary, _m = env
    state.save()
    other = CompanionState.load(state.path)
    other.releases["bad_versions"] = ["1.3.20"]
    other.save()
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("skipped", "bad_version")
    assert not [c for c in calls.log if c[0] == "apply_installer"]
    disk = json.loads(Path(state.path).read_text(encoding="utf-8"))
    assert disk["releases"]["bad_versions"] == ["1.3.20"]


def test_save_merges_keys_written_by_another_process(tmp_path):
    """Общие ключи, которые этот процесс не менял, при записи берутся с диска;
    изменённые здесь — из памяти."""
    path = tmp_path / "companion-state.json"
    hub = CompanionState(path)
    hub.save()
    cli = CompanionState.load(path)
    cli.releases["bad_versions"] = ["1.3.20"]
    cli.releases["installer_launched"] = {"pid": 5, "launched_at": NOW}
    cli.save()

    hub.releases["last_auto_decision"] = {"decision": "waiting"}
    hub.patterns["since"] = "2026-10-20T00:00:00Z"
    hub.save()

    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["releases"]["bad_versions"] == ["1.3.20"]
    assert disk["releases"]["installer_launched"]["pid"] == 5
    assert disk["releases"]["last_auto_decision"] == {"decision": "waiting"}
    assert disk["patterns"]["since"] == "2026-10-20T00:00:00Z"
    assert hub.releases["bad_versions"] == ["1.3.20"], "память догоняет диск"


@pytest.mark.parametrize("last", [None, "мусор"])
def test_rollback_grace_applies_without_last_attempt(env, last):
    """Нет `last_attempt_at` (или мусор) — пауза всё равно выдерживается: отсчёт от
    последней записи маркера, а не «паузы нет»."""
    state, _ctx, binary, marker = env
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    old.write_bytes(binary.read_bytes())
    binary.write_bytes(b"MZ novyj 1.3.20")
    _pending(state, binary, swap_busy=True)
    marker.write_text(json.dumps({"version": "1.3.20", "attempts": 2, "ok": False,
                                  "first_attempt_at": "2026-10-20T11:30:00Z",
                                  "last_attempt_at": last}), encoding="utf-8")
    written = autoupdate.parse_iso(NOW).timestamp() - 30
    os.utime(marker, (written, written))

    assert autoupdate.maybe_rollback(state, now=NOW) is None, "маркер писался 30 с назад"
    later = "2026-10-20T12:05:00Z"
    assert autoupdate.maybe_rollback(state, now=later)["decision"] == "rolled_back"


def test_server_started_while_downloading_defers_install(env, monkeypatch):
    """Мьютекс перепроверяется под замком прямо перед установкой: сервер, запущенный,
    пока качался файл, — `waiting / mcp_running`, без установки и без счёта неудач."""
    state, ctx, _binary, _m = env
    calls = _Calls()
    _stub_channel(monkeypatch, calls)
    seen = []

    def mutex(*a, **k):
        seen.append(k.get("strict"))
        return len(seen) > 2  # видим только после подготовки

    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", mutex)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("waiting", "mcp_running")
    assert not [c for c in calls.log if c[0] == "apply_installer"]
    assert set(seen) == {True}, "автоматика спрашивает мьютекс строго"
    assert not state.releases.get("auto_failures")


#: Хвост журнала установщика BPMkit при отказе из-за запущенного MCP-сервера (образец
#: прежнего журнала без ASCII-маркера — запасной различитель).
_INSTALLER_REFUSED_LOG = (
    "2026-10-20 11:00:02.000   BPMkit: обнаружены запущенные компоненты (MCP-сервер "
    "(мьютекс BPMkitMcpServer)) -- разбор гейта.\n"
    "2026-10-20 11:00:02.100   BPMkit: установка отменена ДО копирования файлов -- "
    "закройте приложение с BPMkit.\n")


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1251"])
def test_installer_refused_by_running_server_is_not_a_version_failure(env, monkeypatch,
                                                                      tmp_path, encoding):
    """Отказ установщика из-за сервера — по его журналу: ожидание снимается без счёта."""
    state, _ctx, binary, _m = env
    log = tmp_path / "installer_setup.log"
    log.write_bytes(("Log opened.\n" * 50 + _INSTALLER_REFUSED_LOG).encode(encoding))
    _pending(state, binary)
    state.releases["installer_launched"] = {"pid": 0, "log": str(log),
                                            "launched_at": "2026-10-20T11:00:00Z"}

    result = autoupdate.reconcile_pending(state, now=NOW)

    assert result["kind"] == "install_deferred"
    assert not state.releases.get("auto_failures")
    assert state.releases["auto"] is None


def test_installer_ascii_deferred_marker_is_primary(env, tmp_path):
    """Основной различитель — ASCII-маркер `BPMKIT_DEFERRED: server_running`."""
    state, _ctx, binary, _m = env
    log = tmp_path / "installer_setup.log"
    log.write_bytes(b"Log opened.\r\n" * 50
                    + b"2026-10-20 11:00:02.100   BPMKIT_DEFERRED: server_running\r\n")
    _pending(state, binary)
    state.releases["installer_launched"] = {"pid": 0, "log": str(log),
                                            "launched_at": "2026-10-20T11:00:00Z"}

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "install_deferred"
    assert not state.releases.get("auto_failures")


def test_installer_needs_admin_marker_is_elevation_required(env, tmp_path, monkeypatch):
    """Тихий личный запуск поверх установки «для всех»: метка `BPMKIT_NEEDS_ADMIN` —
    `elevation_required` с понятным текстом, неудачей версии не считается."""
    state, ctx, binary, _m = env
    log = tmp_path / "installer_setup.log"
    log.write_bytes(b"Log opened.\r\n" * 50
                    + b"2026-12-07 11:00:02.100   BPMKIT_NEEDS_ADMIN: machine_install\r\n")
    _pending(state, binary)
    state.releases["installer_launched"] = {"pid": 0, "log": str(log),
                                            "launched_at": "2026-10-20T11:00:00Z"}

    result = autoupdate.reconcile_pending(state, now=NOW)

    assert result["kind"] == "elevation_required"
    assert not state.releases.get("auto_failures")
    assert state.releases["auto"] is None
    assert "администратора" in state.data["releases"]["last_detail"]
    assert state.data["releases"]["last_status"] == "skipped"

    # следующий проход при записываемом каталоге установки не запускает установщик снова
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda binary: True)
    calls = _Calls()
    _stub_channel(monkeypatch, calls)
    payload = _run(state, ctx)
    assert (payload["decision"], payload["reason"]) == ("skipped", "machine_scope")
    assert not [c for c in calls.log if c[0] == "apply_installer"]

    # явная очистка запретов снимает и этот запрет; ответ -- не «нечего снимать»
    out = autoupdate._clear_bad_versions(state, version="1.3.20")
    assert out["reason"] == "bad_versions_cleared" and "1.3.20" in out["cleared"]
    assert not state.releases.get("elevation_required_version")

    # строгая метка: подстрока посреди строки -- не она
    other = tmp_path / "other.log"
    other.write_bytes(b"x BPMKIT_NEEDS_ADMIN: machine_install_old y\r\n")
    assert not autoupdate._installer_needs_admin(str(other))


def test_mutex_at_reconcile_time_does_not_excuse_failed_install(env, monkeypatch, tmp_path):
    """Сервер поднялся уже после работы установщика: мьютекс в момент сверки ничего не
    доказывает — неудача версии считается."""
    state, _ctx, binary, _m = env
    log = tmp_path / "installer_setup.log"
    log.write_text("Log opened.\nInstallation process failed: disk full\n", encoding="utf-8")
    _pending(state, binary)
    state.releases["installer_launched"] = {"pid": 0, "log": str(log),
                                            "launched_at": "2026-10-20T11:00:00Z"}
    monkeypatch.setattr(releases.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)

    assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "install_failed"
    assert state.releases["auto_failures"] == {"1.3.20": 1}


def test_rollback_and_clear_wait_for_machine_lock(env):
    """Автооткат и снятие запрета — под тем же замком машины, что и установка."""
    from standkit_companion.errors import ChannelError as _ChannelError

    state, ctx, binary, marker = env
    _broken_install(binary)
    _pending(state, binary, swap_busy=True)
    state.releases["auto"]["workdir"] = ctx.workdir
    state.releases["bad_versions"] = ["1.3.18"]
    state.save()
    _marker(marker)
    lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "at": NOW}), encoding="utf-8")

    payload = autoupdate.maybe_rollback(state, now=NOW)
    assert (payload["decision"], payload["reason"]) == ("waiting", "busy_other_process")
    assert binary.read_bytes() == b"MZ slomannyj 1.3.20", "под чужим замком не откатываем"
    with pytest.raises(_ChannelError):
        autoupdate.clear_bad_versions(state)
    assert state.releases["bad_versions"] == ["1.3.18"]

    lock.unlink()
    assert autoupdate.maybe_rollback(state, now=NOW)["decision"] == "rolled_back"
    assert not lock.exists(), "свой замок снимается"


def test_pending_with_unreadable_manifest_is_not_eternal(env):
    state, _ctx, binary, _m = env
    (binary.parent.parent / "manifest.json").write_text("{битый", encoding="utf-8")
    _pending(state, binary)  # applied_at 11:00

    assert autoupdate.reconcile_pending(state, now=NOW) is None, "ещё ждём"
    later = "2026-10-20T17:30:00Z"
    result = autoupdate.reconcile_pending(state, now=later)
    assert result["kind"] == "install_unverified"
    assert state.releases["auto"] is None
    assert state.releases["auto_failures"] == {"1.3.20": 1}
    assert state.releases["last_auto_event"]["kind"] == "install_unverified"


def test_machine_lock_of_dead_process_is_taken_over(env, monkeypatch):
    state, ctx, _binary, _m = env
    lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": 999999, "at": NOW}), encoding="utf-8")
    monkeypatch.setattr(autoupdate, "_pid_alive", lambda pid: False)
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    assert _run(state, ctx)["decision"] == "applied"


def test_machine_lock_of_live_process_waits(env, monkeypatch):
    state, ctx, _binary, _m = env
    lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "at": NOW}), encoding="utf-8")
    calls = _Calls()
    _stub_channel(monkeypatch, calls)

    payload = _run(state, ctx)

    assert (payload["decision"], payload["reason"]) == ("waiting", "busy_other_process")
    assert lock.exists()


def test_clear_bad_versions(env):
    state, _ctx, _binary, _m = env
    state.releases["bad_versions"] = ["1.3.18", "1.3.20"]
    state.releases["auto_failures"] = {"1.3.21": 3}
    state.save()

    one = autoupdate.clear_bad_versions(state, version="1.3.20")
    assert one["cleared"] == ["1.3.20"]
    assert state.releases["bad_versions"] == ["1.3.18"]

    rest = autoupdate.clear_bad_versions(state)
    assert rest["cleared"] == ["1.3.18", "1.3.21"]
    assert (state.releases["bad_versions"], state.releases["auto_failures"]) == ([], {})
    disk = json.loads(Path(state.path).read_text(encoding="utf-8"))
    assert disk["releases"]["bad_versions"] == []
    assert autoupdate.clear_bad_versions(state)["reason"] == "nothing_to_clear"


# --------------------------------------------------------------------------------------
# Гонка двух запусков автообновления, сверка результата установки, ремонт
# (живой случай приёмки на VM 24.10.2026: установщик, запущенный триггером выхода, не
# заменил занятый bpmkit.exe — его держал параллельный `setup auto-update --trigger
# schedule`, — ушёл в Abort и оставил manifest.json новой версии рядом со старым exe, а
# канал записал «applied»).
# --------------------------------------------------------------------------------------
def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


#: Хвост журнала Inno Setup того случая (Abort на замене занятого файла).
_INNO_ABORT_LOG = (
    "2026-10-24 13:01:21.500   -- File entry --\r\n"
    "2026-10-24 13:01:21.510   Dest filename: C:\\BPMkit\\server\\BPMkit.exe\r\n"
    "2026-10-24 13:01:21.520   Installing the file.\r\n"
    "2026-10-24 13:01:21.600   DeleteFile: The existing file appears to be in use (32/5).\r\n"
    "2026-10-24 13:01:21.610   Defaulting to Abort for suppressed message box "
    "(Abort/Retry/Ignore):\r\n"
    "2026-10-24 13:01:21.620   User canceled the installation process.\r\n"
    "2026-10-24 13:01:21.700   Rolling back changes.\r\n")

OLD_EXE = b"MZ stary 1.3.19"
NEW_EXE = b"MZ novyj 1.3.20"


def _mixed_delivery(binary, *, sidecar_of=OLD_EXE):
    """manifest.json — новой версии, bpmkit.exe и эталон суммы — старой."""
    (binary.parent.parent / "manifest.json").write_text(json.dumps({"version": "1.3.20"}),
                                                       encoding="utf-8")
    binary.write_bytes(OLD_EXE)
    binary.with_name(binary.name + ".sha256").write_text(
        f"{_sha(sidecar_of)}  BPMkit.exe\n", encoding="utf-8")


def _launched_finished(state, log_path):
    state.releases["installer_launched"] = {"pid": 0, "log": str(log_path),
                                            "launched_at": "2026-10-20T11:00:00Z"}


class TestConcurrentAutoUpdateAndVerification:
    def test_second_run_exits_while_installer_runs_without_network(self, env, monkeypatch):
        """Второй запуск при живом установщике — `waiting/installer_running` сразу: ни
        проверки релиза (клиент — пустышка, сеть упала бы), ни подготовки."""
        state, ctx, _binary, _m = env
        state.releases["installer_launched"] = {
            "pid": os.getpid(), "log": "setup.log", "launched_at": NOW}
        calls = _Calls()
        _stub_channel(monkeypatch, calls)

        payload = autoupdate.execute(state, _Session(object(), ctx), _settings(),
                                     trigger="schedule", now=NOW)

        assert (payload["decision"], payload["reason"]) == ("waiting", "installer_running")
        assert calls.log == []
        assert state.releases["last_auto_decision"]["reason"] == "installer_running"

    def test_busy_reason_lock_of_other_live_process(self, env):
        state, ctx, _binary, _m = env
        lock = Path(ctx.workdir) / autoupdate.LOCK_FILENAME
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({"pid": os.getppid(), "at": NOW}), encoding="utf-8")
        assert autoupdate.busy_reason(state, ctx=ctx) == "busy_other_process"
        lock.write_text(json.dumps({"pid": os.getpid(), "at": NOW}), encoding="utf-8")
        assert autoupdate.busy_reason(state, ctx=ctx) is None, "свой замок — не занятость"
        lock.unlink()
        assert autoupdate.busy_reason(state, ctx=ctx) is None

    def test_busy_payload_is_waiting(self, env):
        state, _ctx, _binary, _m = env
        state.releases["installer_launched"] = {
            "pid": os.getpid(), "log": "setup.log", "launched_at": NOW}
        payload = autoupdate.busy_payload(state, trigger="schedule", now=NOW)
        assert (payload["decision"], payload["reason"], payload["trigger"]) == (
            "waiting", "installer_running", "schedule")

    def test_mixed_delivery_is_partial_not_applied(self, env, tmp_path):
        """manifest.json — поставленная версия, а exe и эталон — прежние: не `installed`, а
        `install_partial` с заданием ремонта и неудачей версии."""
        state, _ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"]["expected_sha256"] = _sha(NEW_EXE)
        state.releases["auto"]["previous_sha256"] = _sha(OLD_EXE)
        state.releases["auto"]["verified_at"] = None
        _mixed_delivery(binary)
        log = tmp_path / "installer_setup.log"
        log.write_text(_INNO_ABORT_LOG, encoding="utf-8")
        _launched_finished(state, log)

        result = autoupdate.reconcile_pending(state, now=NOW)

        assert result["kind"] == "install_partial"
        assert "exe_sha256" in result["problems"]
        assert state.releases["auto"] is None
        assert state.releases["auto_failures"] == {"1.3.20": 1}
        assert state.releases["last_auto_event"]["kind"] == "install_partial"
        repair = state.releases["auto_repair"]
        assert repair["version"] == "1.3.20" and repair["manifest"] == "1.3.20"
        assert autoupdate.repair_target(state) == "1.3.20"
        assert state.data["releases"]["last_status"] == "error"

    def test_exe_not_replaced_without_known_release_sum(self, env, tmp_path):
        """Сумма релиза не известна (проверка 304) — смесь видна по сумме ДО установки."""
        state, _ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"]["previous_sha256"] = _sha(OLD_EXE)
        _mixed_delivery(binary)
        _launched_finished(state, tmp_path / "missing.log")

        result = autoupdate.reconcile_pending(state, now=NOW)

        assert result["kind"] == "install_partial"
        assert result["problems"] == ["exe_not_replaced"]

    def test_sidecar_of_other_build_is_partial(self, env, tmp_path):
        state, _ctx, binary, _m = env
        _pending(state, binary)
        (binary.parent.parent / "manifest.json").write_text(
            json.dumps({"version": "1.3.20"}), encoding="utf-8")
        binary.write_bytes(NEW_EXE)
        binary.with_name(binary.name + ".sha256").write_text(
            f"{_sha(OLD_EXE)}  BPMkit.exe\n", encoding="utf-8")
        _launched_finished(state, tmp_path / "missing.log")

        assert autoupdate.reconcile_pending(state, now=NOW)["problems"] == ["sidecar"]

    def test_consistent_delivery_is_verified_once(self, env, tmp_path):
        state, _ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"]["expected_sha256"] = _sha(NEW_EXE)
        state.releases["auto"]["previous_sha256"] = _sha(OLD_EXE)
        state.releases["auto_repair"] = {"version": "1.3.20"}
        (binary.parent.parent / "manifest.json").write_text(
            json.dumps({"version": "1.3.20"}), encoding="utf-8")
        binary.write_bytes(NEW_EXE)
        binary.with_name(binary.name + ".sha256").write_text(
            f"{_sha(NEW_EXE)}  BPMkit.exe\n", encoding="utf-8")
        _launched_finished(state, tmp_path / "missing.log")

        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "installed"
        event = state.releases["last_auto_event"]
        assert (event["kind"], event.get("verified")) == ("applied", True)
        assert state.releases["auto"]["verified_at"] == NOW
        assert state.releases["auto_repair"] is None, "ремонт удался — задание снято"
        assert autoupdate.reconcile_pending(state, now=NOW) is None
        assert autoupdate.pending_record(state) is not None, "ждём рабочего старта"

    def test_installer_running_is_never_verified(self, env):
        state, _ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"]["previous_sha256"] = _sha(OLD_EXE)
        _mixed_delivery(binary)
        state.releases["installer_launched"] = {
            "pid": os.getpid(), "log": "setup.log",
            "launched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

        assert autoupdate.reconcile_pending(state, now=NOW) is None
        assert state.releases["auto"] is not None

    def test_installer_partial_marker_with_old_manifest(self, env, tmp_path):
        state, _ctx, binary, _m = env
        _pending(state, binary)
        log = tmp_path / "installer_setup.log"
        log.write_bytes(b"Log opened.\r\n" * 20
                        + b"2026-10-24 13:01:21.600   BPMKIT_PARTIAL: exe_busy\r\n")
        _launched_finished(state, log)

        result = autoupdate.reconcile_pending(state, now=NOW)

        assert result["kind"] == "install_partial"
        assert autoupdate.repair_target(state) == "1.3.20"

    @pytest.mark.parametrize("server_started", [False, True])
    def test_partial_marker_wins_over_matching_exe_and_manifest(self, env, tmp_path,
                                                                server_started):
        """Прерванная установка успела заменить manifest.json и exe, а новые файлы канала
        откат удалил: сверка сумм сходится, но это `install_partial` с ремонтом, а не
        `installed`/`confirmed` — даже если сервер новой версии уже поднялся."""
        state, _ctx, binary, marker_path = env
        _pending(state, binary)
        (binary.parent.parent / "manifest.json").write_text(
            json.dumps({"version": "1.3.20"}), encoding="utf-8")
        binary.write_bytes(NEW_EXE)
        if server_started:
            _marker(marker_path, ok=True, ok_at="2026-10-20T11:55:00Z")
        log = tmp_path / "installer_setup.log"
        log.write_bytes(b"Log opened.\r\n"
                        + b"2026-10-24 13:01:21.600   BPMKIT_PARTIAL: aborted_mid_copy\r\n")
        _launched_finished(state, log)

        result = autoupdate.reconcile_pending(state, now=NOW)

        assert result["kind"] == "install_partial"
        assert result["problems"] == ["installer_aborted"]
        assert autoupdate.repair_target(state) == "1.3.20"
        assert state.releases["last_auto_event"]["kind"] == "install_partial"

    def test_repair_after_abort_between_exe_and_manifest(self, env, monkeypatch, tmp_path):
        """Обрыв после замены exe, но до manifest.json: повтор установщика доводит поставку до
        конца, и совпадение exe с файлом ДО повтора — не «exe не заменён»: его сумма равна
        сумме релиза."""
        state, ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"].update(expected_sha256=_sha(NEW_EXE),
                                      previous_sha256=_sha(OLD_EXE), verified_at=None)
        binary.write_bytes(NEW_EXE)
        log = tmp_path / "installer_setup.log"
        log.write_bytes(b"2026-10-24 13:01:21.600   BPMKIT_PARTIAL: aborted_mid_copy\r\n")
        _launched_finished(state, log)
        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "install_partial"

        calls = _Calls()
        _stub_channel(monkeypatch, calls)
        payload = _run(state, ctx, check=_check(sha256=_sha(NEW_EXE)))
        assert (payload["decision"], calls.log[-1][0]) == ("applied", "apply_installer")
        assert state.releases["auto"]["previous_sha256"] == _sha(NEW_EXE)
        (binary.parent.parent / "manifest.json").write_text(
            json.dumps({"version": "1.3.20"}), encoding="utf-8")
        binary.with_name(binary.name + ".sha256").write_text(
            f"{_sha(NEW_EXE)}  BPMkit.exe\n", encoding="utf-8")
        log.write_bytes(b"Installation process succeeded.\r\n")
        _launched_finished(state, log)

        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "installed"
        assert state.releases["auto_repair"] is None
        assert state.releases["auto_failures"] == {"1.3.20": 1}, "неудача только у обрыва"

    def test_installer_exe_busy_deferred_marker(self, env, tmp_path):
        """Установщик не дождался освобождения exe и отказал ДО копирования — отложено."""
        state, _ctx, binary, _m = env
        _pending(state, binary)
        log = tmp_path / "installer_setup.log"
        log.write_bytes(b"Log opened.\r\n" * 20
                        + b"2026-10-24 13:01:21.600   BPMKIT_DEFERRED: exe_busy\r\n")
        _launched_finished(state, log)

        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "install_deferred"
        assert not state.releases.get("auto_failures")

    def test_repair_reinstalls_same_version(self, env, monkeypatch):
        """После смешанной поставки manifest.json уже «1.3.20», проверка говорит «нет
        обновления», но ремонт ставит ту же версию заново."""
        state, ctx, binary, _m = env
        _mixed_delivery(binary)
        state.releases["auto_repair"] = {"version": "1.3.20", "problems": ["exe_sha256"]}
        state.releases["auto_failures"] = {"1.3.20": 1}
        calls = _Calls()
        _stub_channel(monkeypatch, calls)

        payload = _run(state, ctx, check=_check(current="1.3.20", available=False,
                                                sha256=_sha(NEW_EXE)))

        assert (payload["decision"], payload["reason"]) == ("applied", "policy_ok")
        name, target, _swap, auto_at_launch = calls.log[-1]
        assert (name, target) == ("apply_installer", "1.3.20")
        assert auto_at_launch["repair"] is True
        assert auto_at_launch["expected_sha256"] == _sha(NEW_EXE)
        assert state.releases["last_auto_event"]["repair"] is True

    def test_repair_launches_real_installer_when_manifest_is_already_new(
            self, env, monkeypatch, tmp_path):
        """Обрыв после manifest.json и exe: подготовка и запуск — настоящие. Установщик той
        же версии запускается (не `nothing_staged`), между проходами не снимается и второй
        раз не качается; ремонт удался — снимается."""
        state, ctx, binary, _m = env
        _pending(state, binary)
        (binary.parent.parent / "manifest.json").write_text(
            json.dumps({"version": "1.3.20"}), encoding="utf-8")
        binary.write_bytes(NEW_EXE)
        log = tmp_path / "installer_setup.log"
        log.write_bytes(b"2026-10-24 13:01:21.600   BPMKIT_PARTIAL: aborted_mid_copy\r\n")
        _launched_finished(state, log)
        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "install_partial"
        blob = _blob("1.3.20")
        filename = "bpmkit-setup-1.3.20.exe"
        client = FakeClient(_installer_meta("1.3.20", blob, filename=filename), blob,
                            sidecar=_installer_sidecar(filename, blob))
        launches = []

        def busy_then_ok(argv, **_kw):
            launches.append(Path(argv[0]))
            if len(launches) == 1:
                raise releases.ProcessError("файл занят")
            return 77

        monkeypatch.setattr(releases, "spawn_hidden", busy_then_ok)
        check = _check(current="1.3.20", available=False)

        def run():
            return autoupdate.execute(state, _Session(client, ctx), _settings(),
                                      trigger="schedule", now=NOW, check=check)

        assert run()["reason"] != "nothing_staged"
        assert releases.prune_stale_installer_staged(state, ctx) is False, "ремонт не закончен"
        payload = run()

        assert (payload["decision"], payload["reason"]) == ("applied", "policy_ok")
        assert len(launches) == 2 and launches[-1].is_file()
        assert len(client.file_calls) == 1, "повторный проход не качает установщик заново"
        assert state.releases["auto"]["repair"] is True
        log.write_bytes(b"Installation process succeeded.\r\n")
        _launched_finished(state, log)
        assert autoupdate.reconcile_pending(state, now=NOW)["kind"] == "installed"
        assert releases.prune_stale_installer_staged(state, ctx) is True

    def test_repair_stops_after_failure_limit(self, env, monkeypatch):
        state, ctx, binary, _m = env
        _mixed_delivery(binary)
        state.releases["auto_repair"] = {"version": "1.3.20"}
        state.releases["auto_failures"] = {"1.3.20": autoupdate.INSTALL_FAILURES_LIMIT}
        calls = _Calls()
        _stub_channel(monkeypatch, calls)

        payload = _run(state, ctx, check=_check(current="1.3.20", available=False))

        assert (payload["decision"], payload["reason"]) == ("skipped", "install_failed")
        assert not [c for c in calls.log if c[0] == "apply_installer"]

    def test_no_repair_without_task(self, env, monkeypatch):
        state, ctx, binary, _m = env
        _mixed_delivery(binary)
        calls = _Calls()
        _stub_channel(monkeypatch, calls)

        payload = _run(state, ctx, check=_check(current="1.3.20", available=False))

        assert (payload["decision"], payload["reason"]) == ("skipped", "no_update")

    def test_status_shows_unverified_install(self, env):
        state, _ctx, binary, _m = env
        _pending(state, binary)
        state.releases["auto"]["verified_at"] = None
        assert state.summary()["releases"]["auto_pending_verified"] is False
        state.releases["auto"]["verified_at"] = NOW
        assert state.summary()["releases"]["auto_pending_verified"] is True
        del state.releases["auto"]["verified_at"]
        assert state.summary()["releases"]["auto_pending_verified"] is True, (
            "запись прежней версии канала — не «идёт установка» навсегда")
