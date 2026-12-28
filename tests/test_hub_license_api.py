# -*- coding: utf-8 -*-
"""Экран лицензии диспетчера: ``standkit_hub/license_api.py`` и маршруты ``/api/license``.

Предмет — ГРАНИЦА «хаб ↔ CLI BPMkit», а не лицензионная логика: она живёт в самом
MCP и на бэкенде издателя, у хаба её нет вовсе. Проверяется ровно то, за что хаб
отвечает:

* сводка отдаётся даже когда CLI рядом нет — ``edition: "free"`` и причина текстом,
  а не 500 на экране лицензии;
* КЛЮЧ НЕ ПОПАДАЕТ В КОМАНДНУЮ СТРОКУ. Командная строка чужого процесса видна всей
  машине (``tasklist``/``ps``), поэтому ключ уезжает временным файлом с правами
  только владельца — и файл удаляется при любом исходе, включая отказ CLI;
* кэш сводки живёт минуту, но КАЖДАЯ мутация сбрасывает его немедленно: «ввёл ключ,
  а ничего не изменилось» — это дефект, а не кэш;
* отказ CLI превращается в 400 с человеческим текстом, а отсутствие CLI — в 503
  (чинится путём в настройках, а не обращением к издателю).

Настоящий CLI не запускается ни разу: во все функции модуля инъектируется
``run(argv) -> (rc, stdout, stderr)`` — та же точка инъекции, что у
``standkit_companion.context.resolve``.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from standkit.cli_resolve import CLI_ENV_VAR
from standkit.models import Stand
from standkit.registry import Registry
from standkit_hub import license_api
from standkit_hub.config import CompanionSettings, HubConfig
from standkit_hub.security import generate_session_token
from standkit_hub import server as server_module
from standkit_hub.server import create_hub_server

#: Каталог статики диспетчера — для гардов разметки экрана лицензии (GAP-241).
WEB_DIR = Path(server_module.__file__).parent / "web"

# Текст, изображающий лицензионный ключ. Ни в одном argv он появиться не имеет права.
FAKE_KEY = "BPMKIT-KEY-c0ffee-НЕ-ДОЛЖЕН-ПОПАСТЬ-В-ARGV"

INFO_OK = {
    "ok": True,
    "status": "valid",
    "licensee": "ООО Ромашка",
    "tier": "pro",
    "tier_label": "Pro",
    "license_id_tail": "7f3a",
    "expires_at": "2027-03-12T00:00:00+00:00",
    "days_left": 185,
    "source": "keyring",
    "activated": True,
    "fingerprint_label": "t14r7",
    "reason": None,
    "backend_url": "https://updates.example",
}


@pytest.fixture(autouse=True)
def _clean_cache():
    """Кэш модульный — соседние тесты не имеют права видеть чужую сводку."""
    license_api.invalidate_cache()
    license_api._activation_job.clear()
    license_api._good_suspect = False
    yield
    license_api.invalidate_cache()
    license_api._activation_job.clear()
    license_api._good_suspect = False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """`BPMKIT_CLI` (GAP-273) — тест обязан видеть только то, что сам задал, а не
    то, что случайно осталось в окружении хоста/CI."""
    monkeypatch.delenv(CLI_ENV_VAR, raising=False)


@pytest.fixture()
def cli_path(tmp_path) -> Path:
    """Файл, изображающий ``bpmkit.exe``: резолв смотрит на существование файла."""
    path = tmp_path / "bpmkit.exe"
    path.write_text("", encoding="utf-8")
    return path


def _settings(cli_path) -> CompanionSettings:
    return CompanionSettings(mcp_cli=str(cli_path))


class _Runs:
    """Записывающий подставной запуск CLI: ``run(argv) -> (rc, stdout, stderr)``.

    Помимо кодов и вывода фиксирует СОДЕРЖИМОЕ файлов-аргументов на момент вызова:
    после возврата файл ключа удаляется, и проверить его иначе уже нечем.
    """

    def __init__(self, *responses):
        self.responses = list(responses) or [(0, json.dumps(INFO_OK), "")]
        self.calls: list = []
        self.file_args: list = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        for item in argv:
            candidate = Path(str(item))
            try:
                if candidate.is_file():
                    self.file_args.append((str(candidate),
                                           candidate.read_text(encoding="utf-8"),
                                           os.stat(candidate).st_mode))
            except OSError:
                continue
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


# ======================================================================================
# Резолв CLI
# ======================================================================================


def test_find_cli_prefers_explicit_setting(cli_path):
    assert license_api.find_cli(_settings(cli_path)) == [str(cli_path)]


def test_find_cli_splits_command_line_setting():
    """`python -m bpmkit` — это команда, а не путь: её нужно разобрать на argv."""
    result = license_api.find_cli(CompanionSettings(mcp_cli="python -m bpmkit"))
    assert result == ["python", "-m", "bpmkit"]


def test_find_cli_returns_none_without_cli(tmp_path, monkeypatch):
    """Автодетект ничего не нашёл — это `None`, а не догадка про PATH.

    `bpmkit` в PATH может оказаться другой сборкой; экран лицензии обязан спрашивать
    ТОТ MCP, рядом с которым установлен диспетчер (та же политика, что в context.py).
    """
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])
    assert license_api.find_cli(CompanionSettings()) is None


def test_find_cli_falls_back_to_source_main_py(tmp_path):
    """GAP-273: MCP, запущенный из исходников (`server/main.py`, без бинаря) — тот же
    общий хелпер `standkit.cli_resolve`, что и у `standkit_companion.context`."""
    root = tmp_path / "BPMkit"
    (root / "server").mkdir(parents=True)
    main_py = root / "server" / "main.py"
    main_py.write_text("", encoding="utf-8")

    assert license_api.find_cli(CompanionSettings(), extra_roots=[root]) == \
        [sys.executable, str(main_py)]


def test_find_cli_uses_env_var_between_setting_and_autodetect(tmp_path, monkeypatch):
    """`BPMKIT_CLI` (GAP-273) — ниже явной настройки, но выше автодетекта: тот же
    порядок, что у канала обновлений."""
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])
    monkeypatch.setenv(CLI_ENV_VAR, "python -m bpmkit")

    assert license_api.find_cli(CompanionSettings()) == ["python", "-m", "bpmkit"]


def test_find_cli_setting_overrides_env_var(cli_path, monkeypatch):
    monkeypatch.setenv(CLI_ENV_VAR, "python -m совсем-другой-bpmkit")

    assert license_api.find_cli(_settings(cli_path)) == [str(cli_path)]


def test_missing_cli_message_lists_settings(tmp_path, monkeypatch):
    """Текст отказа (GAP-273) обязан называть оба способа задать CLI."""
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])

    with pytest.raises(license_api.LicenseCliError) as exc:
        license_api.license_deactivate(CompanionSettings())

    err = exc.value
    assert "companion.mcp_cli" not in err.error and "CLI BPMkit" in err.error
    assert CLI_ENV_VAR in err.error
    assert str(tmp_path) in err.detail
    assert CLI_ENV_VAR in err.detail


# ======================================================================================
# Сводка
# ======================================================================================


def test_license_info_returns_companion_edition_snapshot(cli_path):
    runs = _Runs((0, json.dumps(INFO_OK), ""))

    payload = license_api.license_info(_settings(cli_path), run=runs)

    assert payload["edition"] == "companion"
    assert payload["status"] == "valid"
    assert payload["licensee"] == "ООО Ромашка"
    assert payload["license_id_tail"] == "7f3a"
    assert runs.calls[0] == [str(cli_path), "setup", "license-info", "--json"]
    # cli/cli_source — итоговая команда строкой и источник резолва (GAP-311/
    # CLI-версия): экран настроек показывает «сейчас используется: …» без
    # отдельного запроса.
    assert payload["cli"] == str(cli_path)
    assert payload["cli_source"] == "settings"


def test_license_info_cli_source_is_env_or_auto(tmp_path, monkeypatch):
    """Источник резолва различает настройку, переменную окружения и автодетект —
    это тот же порядок, что у `find_cli`, вычисленный БЕЗ повторного запуска CLI."""
    bin_path = tmp_path / "server" / "bpmkit.exe"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_text("", encoding="utf-8")
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])

    payload = license_api.license_info(CompanionSettings(), cache_ttl=0,
                                       run=_Runs((0, json.dumps(INFO_OK), "")))
    assert payload["cli_source"] == "auto"
    assert payload["cli"] == str(bin_path)

    monkeypatch.setenv(CLI_ENV_VAR, str(bin_path))
    payload = license_api.license_info(CompanionSettings(), cache_ttl=0,
                                       run=_Runs((0, json.dumps(INFO_OK), "")))
    assert payload["cli_source"] == "env"


def test_license_info_without_cli_is_free_edition(tmp_path, monkeypatch):
    """Диспетчер без MCP — штатная ситуация, а не ошибка экрана."""
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])

    payload = license_api.license_info(CompanionSettings())

    assert payload["edition"] == "free"
    assert payload["status"] == "unavailable"
    assert payload["detail"]
    # CLI не найден вовсе — оба поля пустые (не строка "None").
    assert payload["cli"] is None
    assert payload["cli_source"] is None


def test_license_info_survives_broken_cli_output(cli_path):
    """CLI ответил мусором — «сведений нет», а не исключение наружу."""
    payload = license_api.license_info(_settings(cli_path),
                                       run=_Runs((1, "не JSON вовсе", "boom")))

    assert payload["edition"] == "free"
    assert payload["status"] == "unavailable"
    assert "boom" in payload["detail"]
    # CLI НАЙДЕН (просто не ответил) — cli/cli_source не превращаются в null.
    assert payload["cli"] == str(cli_path)
    assert payload["cli_source"] == "settings"


def test_license_info_tolerates_banner_around_json(cli_path):
    """Баннер рантайма вокруг JSON — не повод считать ответ битым."""
    noisy = "WARNING: тут баннер\n" + json.dumps(INFO_OK) + "\n"
    payload = license_api.license_info(_settings(cli_path), run=_Runs((0, noisy, "")))

    assert payload["status"] == "valid"


def test_license_info_is_cached_for_a_minute(cli_path):
    runs = _Runs((0, json.dumps(INFO_OK), ""))

    license_api.license_info(_settings(cli_path), run=runs)
    license_api.license_info(_settings(cli_path), run=runs)

    assert len(runs.calls) == 1, "вторая сводка обязана прийти из кэша"


def test_failed_snapshot_is_not_cached(cli_path):
    """Отказ не кэшируется: починку (установку MCP) обязано быть видно сразу."""
    runs = _Runs((1, "", "нет ответа"))

    license_api.license_info(_settings(cli_path), run=runs)
    license_api.license_info(_settings(cli_path), run=runs)

    assert len(runs.calls) == 2


def test_ttl_zero_disables_cache(cli_path):
    runs = _Runs((0, json.dumps(INFO_OK), ""))

    license_api.license_info(_settings(cli_path), run=runs, cache_ttl=0)
    license_api.license_info(_settings(cli_path), run=runs, cache_ttl=0)

    assert len(runs.calls) == 2


# ======================================================================================
# Запись ключа: ключ не в argv, файл с правами владельца, уборка
# ======================================================================================


def test_store_token_never_puts_key_into_argv(cli_path, tmp_path, monkeypatch):
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    runs = _Runs((0, json.dumps({"ok": True, "status": "valid"}), ""))

    result = license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=runs)

    assert result["ok"] is True
    argv = runs.calls[0]
    assert FAKE_KEY not in " ".join(argv), "ключ виден в командной строке процесса"
    assert argv[:3] == [str(cli_path), "setup", "license-store"]
    assert argv[-1] == "--json"
    # Ключ уехал ФАЙЛОМ — и на момент вызова файл содержал именно его.
    assert runs.file_args, "CLI не получил файла с ключом"
    _path, content, mode = runs.file_args[-1]
    assert content == FAKE_KEY
    if os.name != "nt":
        # Права только у владельца: на общей машине сосед не должен успеть прочитать.
        assert stat.S_IMODE(mode) == 0o600


def test_store_token_removes_temp_file_even_on_failure(cli_path, tmp_path, monkeypatch):
    key_dir = tmp_path / "cfg"
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: key_dir)
    runs = _Runs((1, json.dumps({"ok": False, "error": "Ключ не распознан",
                                 "detail": "подпись не сошлась"}), ""))

    with pytest.raises(license_api.LicenseCliError) as exc:
        license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=runs)

    assert exc.value.status == 400
    assert exc.value.error == "Ключ не распознан"
    assert exc.value.detail == "подпись не сошлась"
    assert list(key_dir.glob("license-input-*")) == [], "временный файл ключа остался на диске"


def test_store_token_rejects_empty_key(cli_path):
    with pytest.raises(license_api.LicenseCliError):
        license_api.license_store_token(_settings(cli_path), "   ", run=_Runs())


def test_store_token_invalidates_snapshot_cache(cli_path, tmp_path, monkeypatch):
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    info_runs = _Runs((0, json.dumps(INFO_OK), ""))
    license_api.license_info(_settings(cli_path), run=info_runs)

    license_api.license_store_token(_settings(cli_path), FAKE_KEY,
                                    run=_Runs((0, json.dumps({"ok": True}), "")))
    license_api.license_info(_settings(cli_path), run=info_runs)

    assert len(info_runs.calls) == 2, "после записи ключа сводка обязана перечитаться"


def test_store_file_reads_key_from_path(cli_path, tmp_path, monkeypatch):
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    source = tmp_path / "license.lic"
    source.write_text(FAKE_KEY, encoding="utf-8")
    runs = _Runs((0, json.dumps({"ok": True}), ""))

    license_api.license_store_file(_settings(cli_path), str(source), run=runs)

    _path, content, _mode = runs.file_args[-1]
    assert content == FAKE_KEY
    # Путь, пришедший из браузера, самому CLI не передаётся — только своя копия.
    assert str(source) not in runs.calls[0]


def test_store_file_reports_unreadable_path(cli_path, tmp_path):
    with pytest.raises(license_api.LicenseCliError) as exc:
        license_api.license_store_file(_settings(cli_path),
                                       str(tmp_path / "нет-такого.lic"), run=_Runs())

    assert exc.value.status == 400
    assert "не прочитан" in exc.value.error


def test_missing_cli_is_503_not_400(tmp_path, monkeypatch):
    """Нет CLI — «возможность недоступна» (503), чинится путём в настройках."""
    monkeypatch.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path])

    with pytest.raises(license_api.LicenseCliError) as exc:
        license_api.license_deactivate(CompanionSettings())

    assert exc.value.status == 503


# ======================================================================================
# Снятие активации
# ======================================================================================


def test_deactivate_returns_cli_outcome_as_is(cli_path):
    payload = {"ok": True, "remote": "unreachable", "remote_detail": "нет сети",
               "removed": ["keyring", "state-cache"], "left": ["env-file"]}
    runs = _Runs((0, json.dumps(payload), ""))

    result = license_api.license_deactivate(_settings(cli_path), run=runs)

    assert result["remote"] == "unreachable"
    assert result["removed"] == ["keyring", "state-cache"]
    assert result["left"] == ["env-file"]
    assert runs.calls[0][-3:] == ["setup", "license-deactivate", "--json"]


# ======================================================================================
# Маршруты хаба
# ======================================================================================


def _start_hub(tmp_path):
    registry_path = tmp_path / "projects.json"
    Registry(path=registry_path, default="demo",
             stands={"demo": Stand(name="demo", stand_dir=str(tmp_path / "demo"))}).save()
    config_path = tmp_path / "standkit-hub.json"
    HubConfig(registry_path=str(registry_path)).save(config_path)
    token = generate_session_token()
    httpd = create_hub_server("127.0.0.1", 0, config_path=config_path, session_token=token)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    return f"http://127.0.0.1:{port}", token, httpd


@pytest.fixture()
def hub(tmp_path):
    base_url, token, httpd = _start_hub(tmp_path)
    yield base_url, token
    for attr in ("status_poller", "companion_runner"):
        worker = getattr(httpd, attr, None)
        if worker is not None:
            try:
                worker.stop(timeout=0.2)
            except Exception:  # noqa: BLE001 - уборка не роняет тест
                pass
    stopper = threading.Thread(target=httpd.shutdown, daemon=True)
    stopper.start()
    stopper.join(timeout=1.0)
    try:
        httpd.server_close()
    except Exception:  # noqa: BLE001 - уборка не роняет тест
        pass


def _request(base_url, path, *, token=None, method="GET", body=None, origin=None):
    req = urllib.request.Request(base_url + path, method=method)
    if token is not None:
        req.add_header("X-Standkit-Token", token)
    if origin is not None:
        req.add_header("Origin", origin)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw else {}), raw


def test_get_license_returns_snapshot(hub, monkeypatch):
    base_url, token = hub
    monkeypatch.setattr(license_api, "license_info",
                        lambda settings, **kw: dict(INFO_OK, edition="companion"))

    status, body, _ = _request(base_url, "/api/license", token=token)

    assert status == 200
    assert body["edition"] == "companion"
    assert body["status"] == "valid"


def test_get_license_requires_token(hub):
    base_url, _token = hub
    status, _body, _ = _request(base_url, "/api/license")
    assert status == 401


@pytest.mark.parametrize("method,body", [("PUT", {"token": FAKE_KEY}),
                                         ("DELETE", None)])
def test_license_mutations_require_local_origin(hub, method, body):
    """CSRF-контур мутаций распространяется на лицензию без послаблений."""
    base_url, token = hub
    status, _body, _ = _request(base_url, "/api/license", token=token, method=method,
                                body=body, origin="http://evil.example")
    assert status == 403


def test_put_license_stores_key_and_returns_fresh_snapshot(hub, monkeypatch):
    base_url, token = hub
    stored: list = []
    monkeypatch.setattr(license_api, "license_store_token",
                        lambda settings, value, **kw: stored.append(value) or {"ok": True})
    monkeypatch.setattr(license_api, "license_info",
                        lambda settings, **kw: dict(INFO_OK, edition="companion"))

    status, body, raw = _request(base_url, "/api/license", token=token, method="PUT",
                                 body={"token": FAKE_KEY}, origin=base_url)

    assert status == 200
    assert stored == [FAKE_KEY]
    assert body["ok"] is True
    # Ответ — снимок, а не эхо запроса: ключ обратно в браузер не возвращается.
    assert body["status"] == "valid"
    assert FAKE_KEY not in raw


def test_put_license_rejects_empty_token(hub):
    base_url, token = hub
    status, body, _ = _request(base_url, "/api/license", token=token, method="PUT",
                               body={"token": "  "}, origin=base_url)
    assert status == 400
    assert body["ok"] is False
    assert "token" in body["error"]


def test_put_license_reports_cli_failure_as_400(hub, monkeypatch):
    base_url, token = hub

    def _fail(settings, value, **kw):
        raise license_api.LicenseCliError("Ключ не распознан", detail="подпись не сошлась")

    monkeypatch.setattr(license_api, "license_store_token", _fail)

    status, body, _ = _request(base_url, "/api/license", token=token, method="PUT",
                               body={"token": FAKE_KEY}, origin=base_url)

    assert status == 400
    assert body == {"ok": False, "error": "Ключ не распознан", "detail": "подпись не сошлась"}


def test_put_license_reports_missing_cli_as_503(hub, monkeypatch):
    base_url, token = hub

    def _fail(settings, value, **kw):
        raise license_api.LicenseCliError("Рядом не найден CLI BPMkit", status=503)

    monkeypatch.setattr(license_api, "license_store_token", _fail)

    status, body, _ = _request(base_url, "/api/license", token=token, method="PUT",
                               body={"token": FAKE_KEY}, origin=base_url)

    assert status == 503
    assert body["ok"] is False


def test_post_license_file_uses_path(hub, monkeypatch, tmp_path):
    base_url, token = hub
    seen: list = []
    monkeypatch.setattr(license_api, "license_store_file",
                        lambda settings, path, **kw: seen.append(path) or {"ok": True})
    monkeypatch.setattr(license_api, "license_info",
                        lambda settings, **kw: dict(INFO_OK, edition="companion"))

    target = str(tmp_path / "license.lic")
    status, body, _ = _request(base_url, "/api/license/file", token=token, method="POST",
                               body={"path": target}, origin=base_url)

    assert status == 200
    assert seen == [target]
    assert body["ok"] is True
    assert body["status"] == "valid"


def test_post_license_file_requires_path(hub):
    base_url, token = hub
    status, body, _ = _request(base_url, "/api/license/file", token=token, method="POST",
                               body={}, origin=base_url)
    assert status == 400
    assert "path" in body["error"]


def test_delete_license_returns_outcome_and_snapshot(hub, monkeypatch):
    base_url, token = hub
    monkeypatch.setattr(license_api, "license_deactivate",
                        lambda settings, **kw: {"ok": True, "remote": "released",
                                                "removed": ["keyring"], "left": []})
    monkeypatch.setattr(license_api, "license_info",
                        lambda settings, **kw: {"ok": True, "edition": "companion",
                                                "status": "none"})

    status, body, _ = _request(base_url, "/api/license", token=token, method="DELETE",
                               origin=base_url)

    assert status == 200
    assert body["ok"] is True
    assert body["remote"] == "released"
    assert body["removed"] == ["keyring"]
    # И сразу свежий снимок: ключа больше нет.
    assert body["status"] == "none"


def test_patch_license_is_405(hub):
    """PUT завёлся только для лицензии — прочие методы по-прежнему отвергаются."""
    base_url, token = hub
    status, _body, _ = _request(base_url, "/api/license", token=token, method="PATCH",
                                body={}, origin=base_url)
    assert status == 405


def test_put_unknown_path_is_405(hub):
    base_url, token = hub
    status, _body, _ = _request(base_url, "/api/settings", token=token, method="PUT",
                                body={}, origin=base_url)
    assert status == 405


# ======================================================================================
# Фронтенд: статические гарды экрана лицензии и новой шапки (GAP-241)
# ======================================================================================
#
# Браузера в наборе нет, поэтому проверяется то, потеря чего ломает экран молча:
# сами узлы карточки лицензии, форма ввода ключа, баннеры и строка состояния. Тест
# смотрит РАЗМЕТКУ и адреса в app.js — то, что нельзя проверить со стороны сервера.


def _web(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


def test_license_pane_markup_exists():
    """Раздел «Лицензия»: карточка активной лицензии И форма ввода ключа.

    Обе половины обязательны: карточка без формы не даёт добавить ключ, форма без
    карточки не даёт понять, что уже активировано.
    """
    html = _web("index.html")
    assert 'data-pane="license"' in html, "раздел «Лицензия» потерян"
    for node in ("license-active", "license-free", "lic-licensee", "lic-tier",
                 "lic-state", "lic-until", "lic-activated", "lic-source",
                 "lic-delete-btn", "license-token", "license-drop",
                 "license-pick-btn", "license-activate-btn",
                 # замена/продление поверх действующей лицензии без удаления
                 "license-form", "lic-replace-btn", "license-form-cancel-btn"):
        assert f'id="{node}"' in html, f"узел экрана лицензии потерян: {node}"


def test_license_ui_talks_to_license_routes():
    """Экран лицензии ходит РОВНО в маршруты хаба, а не в свой выдуманный API."""
    js = _web("app.js")
    for path in ('"/api/license"', '"/api/license/file"', '"/api/pick"'):
        assert path in js, f"фронт не знает маршрут {path}"
    # Удаление лицензии — DELETE, а не POST с флагом: метод несёт смысл.
    assert 'apiSend("DELETE", "/api/license")' in js
    # Ключ уезжает телом PUT (не query-параметром — он попал бы в лог доступа).
    assert 'apiSend("PUT", "/api/license", { token })' in js
    # Отказ записи ключа с неясным исходом (таймаут CLI) — экран перечитывает фактическую
    # сводку; обычный отказ проверки ключа — без приписки.
    assert "refreshLicenseAfterStoreError(e)" in js
    unclear = js.split("async function refreshLicenseAfterStoreError(e)", 1)[1][:400]
    assert "transient" in unclear and "if (!unclear) return;" in unclear
    # Форма нового ключа открыта для ВСЕХ «ключ есть, но не действует».
    for status in ("expired", "revoked", "invalid", "not_yet_valid", "device_mismatch"):
        assert f'"{status}"' in js.split("LICENSE_NEEDS_KEY_STATUSES = [", 1)[1].split("]", 1)[0]


def test_license_banners_and_statusline_exist():
    """Предупреждения о сроке — два уровня громкости плюс строка состояния."""
    html = _web("index.html")
    for node in ("license-banner-warn", "license-banner-crit", "license-crit-overlay",
                 "statusline", "sl-license", "sl-mcp-version", "sl-stands"):
        assert f'id="{node}"' in html, f"узел предупреждений/строки состояния потерян: {node}"
    js = _web("app.js")
    # Модальное окно про истёкшую/отозванную лицензию показывается ОДИН раз за
    # сессию вкладки: повтор на каждом опросе — травля, а не информирование.
    assert "sessionStorage" in js and "LICENSE_CRIT_SEEN_KEY" in js


def test_cli_field_lives_in_general_pane_not_updates():
    """Поле «CLI BPMkit» переехало в «Настройки → Основные» — в свободной
    редакции раздел «Обновления» скрыт целиком (rail-updates hidden), и путь
    к CLI там было нечем поправить, хотя сам CLI (проверка лицензии, версия
    MCP) нужен независимо от лицензии."""
    html = _web("index.html")

    general_pane = html.split('data-pane="general">', 1)[1].split('data-pane="updates"', 1)[0]
    assert 'name="companion_mcp_cli"' in general_pane
    assert "CLI BPMkit" in general_pane
    assert 'id="cli-current-hint"' in general_pane

    updates_pane = html.split('id="settings-companion"', 1)[1].split("</div>\n\n          <!-- ── Удалённые", 1)[0]
    assert 'name="companion_mcp_cli"' not in updates_pane


def test_cli_hint_rendered_from_license_snapshot():
    """«Сейчас используется: <команда>» / «Сейчас: CLI не найден» — один узел,
    одна функция-источник, вызываемая из applyLicense (см. renderCliHint)."""
    js = _web("app.js")
    body = _extract_function(js, "renderCliHint")

    assert 'byId("cli-current-hint")' in body
    assert "Сейчас используется:" in body
    assert "Сейчас: CLI не найден" in body
    apply_license = _extract_function(js, "applyLicense")
    assert "renderCliHint(snapshot)" in apply_license


def _extract_function(js: str, name: str) -> str:
    for prefix in (f"async function {name}(", f"function {name}("):
        idx = js.find(prefix)
        if idx != -1:
            break
    else:
        raise AssertionError(f"функция {name} не найдена в app.js")
    brace_start = js.index("{", idx)
    depth = 0
    for i in range(brace_start, len(js)):
        if js[i] == "{":
            depth += 1
        elif js[i] == "}":
            depth -= 1
            if depth == 0:
                return js[idx : i + 1]
    raise AssertionError(f"не нашли конец функции {name} (незакрытая скобка)")


def test_mcp_version_has_single_source_of_truth_function():
    """renderMcpVersion — единая функция, вызываемая и из статуса канала
    обновлений, и из применения лицензии (не два расходящихся расчёта)."""
    js = _web("app.js")
    body = _extract_function(js, "renderMcpVersion")

    assert "lic.mcp_version" in body
    assert "rel.current_version" in body
    assert "как в поставке" not in js
    assert "renderMcpVersion()" in _extract_function(js, "renderMcpRow")
    assert "renderMcpVersion()" in _extract_function(js, "applyLicense")


def test_topbar_has_no_text_glyph_icons():
    """Иконки шапки — инлайновый SVG, а не глиф из шрифта системы.

    Глифы «?»/«ⓘ»/«▭»/«🌓» рисовались разными шрифтами на разных машинах и
    выпадали из палитры (эмодзи приезжали в своём цвете). Регресс сюда легко
    вернуть копипастой, а увидеть — только на чужой машине.
    """
    html = _web("index.html")
    header = html.split("<header", 1)[1].split("</header>", 1)[0]
    for glyph in ("ⓘ", "▭", "▣", "🌓", ">?<"):
        assert glyph not in header, f"в шапке остался текстовый глиф {glyph!r}"
    assert header.count("<svg") >= 5, "иконки шапки перестали быть SVG"


# ======================================================================================
# Файл статуса лицензии, который пишет MCP (хаб читает без запуска exe)
# ======================================================================================
def _write_status(summary, valid_until, schema=1):
    path = license_api.status_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": schema, "written_at": 0,
                                "valid_until": valid_until, "ttl_sec": 300,
                                "mcp_version": "1.0.0", "summary": summary},
                               ensure_ascii=False), encoding="utf-8")


def test_status_file_path_env_and_default(tmp_path, monkeypatch):
    target = tmp_path / "s.json"
    monkeypatch.setenv(license_api.STATUS_FILE_ENV, str(target))
    assert license_api.status_file_path() == target
    monkeypatch.delenv(license_api.STATUS_FILE_ENV)
    assert license_api.status_file_path().name == "license_status.json"


def test_license_info_reads_fresh_status_file_without_cli_run(cli_path):
    _write_status(INFO_OK, time.time() + 300)
    runs = _Runs((1, "", "не должен запускаться"))

    payload = license_api.license_info(_settings(cli_path), run=runs)

    assert runs.calls == []
    assert payload["edition"] == "companion"
    assert payload["status"] == "valid"
    assert payload["from_status_file"] is True
    assert payload["cli"] == str(cli_path)


def test_license_info_expired_status_file_falls_back_to_cli(cli_path):
    _write_status({"status": "expired"}, time.time() - 1)
    runs = _Runs((0, json.dumps(INFO_OK), ""))

    payload = license_api.license_info(_settings(cli_path), run=runs)

    assert len(runs.calls) == 1
    assert payload["status"] == "valid"
    assert "from_status_file" not in payload


def test_license_info_broken_or_foreign_status_file_falls_back(cli_path):
    path = license_api.status_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{oops", encoding="utf-8")
    assert license_api.read_status_file() is None
    _write_status(INFO_OK, time.time() + 300, schema=99)
    assert license_api.read_status_file() is None
    runs = _Runs((0, json.dumps(INFO_OK), ""))
    license_api.license_info(_settings(cli_path), run=runs)
    assert len(runs.calls) == 1


def test_invalidate_cache_removes_status_file(cli_path):
    _write_status(INFO_OK, time.time() + 300)
    assert license_api.status_file_path().exists()
    license_api.invalidate_cache()
    assert not license_api.status_file_path().exists()
    license_api.invalidate_cache()  # повтор без файла не падает



# ------------------------------------------------------------------------------------
# Запись ключа без ожидания сети, активация фоном
# ------------------------------------------------------------------------------------
def _wait_activation_job(timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = license_api.activation_job()
        if job and job.get("state") != "running":
            return job
        time.sleep(0.02)
    return license_api.activation_job()


def test_store_saves_without_network_and_activates_in_background(cli_path, tmp_path,
                                                                 monkeypatch):
    """Ключ пишется `license-store … --no-activate --json` (CLI не ждёт сервер
    активации), сводка из ответа сразу в кэше -- второго запуска CLI ради показа нет,
    а активация идёт фоном (`license-info --json --refresh`) и отражается в activation_job."""
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    pending = dict(INFO_OK, activated=False, activation_state="pending")
    active = dict(INFO_OK, activation_state="active")
    store_reply = {"ok": True, "online_activation": {"ok": None, "skipped": True},
                   "replaced": {"kind": "other"}, "summary": pending}
    runs = _Runs((0, json.dumps(store_reply), ""), (0, json.dumps(active), ""))

    result = license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=runs)

    assert result["replaced"] == {"kind": "other"}
    store_argv = runs.calls[0]
    assert store_argv[2] == "license-store" and "--no-activate" in store_argv
    assert store_argv[-1] == "--json"
    job = _wait_activation_job()
    assert job["state"] == "done" and job["ok"] is True, job
    assert runs.calls[1][-3:] == ["license-info", "--json", "--refresh"]
    # повторная активация MCP с повторами на сетевом отказе дольше записи ключа
    assert license_api._CLI_REFRESH_TIMEOUT_S >= 150 > license_api._CLI_WRITE_TIMEOUT_S
    # свежая сводка -- из кэша, без нового запуска CLI
    snapshot = license_api.license_info(_settings(cli_path), run=runs)
    assert snapshot["activation_state"] == "active"
    assert len(runs.calls) == 2

    # Гонка: ключ записан, пока идёт «Повторить активацию» по прежнему ключу -- после
    # текущей попытки запускается ещё одна (для нового ключа), а не теряется.
    gate = threading.Event()
    refreshes = []

    def _run(argv):
        if "--refresh" in argv:
            refreshes.append(1)
            if len(refreshes) == 1:
                gate.wait(5)
            return 0, json.dumps(active), ""
        return 0, json.dumps(store_reply), ""

    license_api._activation_job.clear()
    assert license_api.start_background_activation(_settings(cli_path), run=_run) is True
    time.sleep(0.1)
    license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=_run)
    # повторное «Повторить активацию», пока идёт, повтор НЕ заказывает
    assert license_api.start_background_activation(_settings(cli_path), run=_run) is False
    gate.set()
    job = _wait_activation_job()
    assert job["state"] == "done", job
    assert len(refreshes) == 2, "после записи ключа во время попытки нужна ещё одна"


def test_store_falls_back_for_mcp_without_no_activate(cli_path, tmp_path, monkeypatch):
    """MCP старше флага отвечает отказом argparse -- один повтор прежним вызовом
    (активация синхронно, как раньше); фоновая активация не запускается.
    Строка отказа стоит после usage длиннее обрезки показа (300 знаков)."""
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    started = []
    monkeypatch.setattr(license_api, "start_background_activation",
                        lambda *a, **k: started.append(1))
    usage = "usage: BPMkit.exe [-h]\n" + "                  [--option VALUE]\n" * 20
    stderr = usage + "BPMkit.exe: error: unrecognized arguments: --no-activate"
    assert stderr.index("unrecognized") > license_api._DETAIL_LIMIT
    runs = _Runs((2, "", stderr),
                 (0, json.dumps({"ok": True, "online_activation": {"ok": True}}), ""))

    result = license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=runs)

    assert result["ok"] is True
    assert "--no-activate" in runs.calls[0]
    assert "--no-activate" not in runs.calls[1]
    assert started == []

    # Таймаут записи: ключ мог успеть сохраниться — сводка прежнего ключа из кэша не
    # отдаётся, следующее чтение спрашивает CLI заново.
    info = _Runs((0, json.dumps(INFO_OK), ""))
    license_api.license_info(_settings(cli_path), run=info)
    timeout = _Runs((-1, "", "CLI не ответил за 60 с"))
    with pytest.raises(license_api.LicenseCliError) as err:
        license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=timeout)
    assert err.value.to_dict().get("transient") is True  # UI перечитает фактическое состояние
    license_api.license_info(_settings(cli_path), run=info)
    assert len(info.calls) == 2, "после отказа записи сводка взята из кэша прежнего ключа"


def test_background_activation_result_is_the_server_answer(cli_path, tmp_path, monkeypatch):
    """При продлении `activation_state=active` перенесён с прежнего ключа ещё до
    сверки. Итог фоновой попытки -- ответ сервера (`refresh_ok`), у MCP без этого поля --
    учёт неудачных попыток; итог прежнего ключа к новому не относится."""
    monkeypatch.setattr(license_api, "bpmkit_config_dir", lambda: tmp_path / "cfg")
    carried = dict(INFO_OK, activation_state="active")
    cases = [
        ({"refresh_ok": False, "activation_attempts_failed": 3}, False),
        ({"refresh_ok": False, "refresh_timeout": True}, False),
        ({"refresh_ok": True, "activation_attempts_failed": 0}, True),
        ({"refresh_ok": True, "activation_state": "revoked"}, False),
        ({"activation_attempts_failed": 1}, False),
        ({}, True),
    ]
    for extra, expected in cases:
        license_api._activation_job.clear()
        runs = _Runs((0, json.dumps(dict(carried, **extra)), ""))
        assert license_api.start_background_activation(_settings(cli_path), run=runs)
        job = _wait_activation_job()
        assert job["state"] == "done" and job["ok"] is expected, (extra, job)
        assert bool(job["error"]) is bool(extra.get("refresh_timeout")), (extra, job)

    # MCP без --no-activate активирует сам: прежний итог фоновой попытки убирается
    synced = _Runs((0, json.dumps({"ok": True, "online_activation": {"ok": True}}), ""))
    license_api.license_store_token(_settings(cli_path), FAKE_KEY, run=synced)
    assert license_api.activation_job() is None


# --- экран лицензии не ждёт холодный CLI -----------------------------------------------
@pytest.mark.parametrize("known", [True, False])
def test_fast_snapshot_does_not_wait_for_cold_cli(cli_path, known):
    """Медленный CLI: ответ сразу (последняя сводка либо «проверяется»), итог -- следующим
    опросом; отказ CLI тоже доходит, а не превращается в вечную проверку."""
    import threading

    settings = _settings(cli_path)
    if known:
        license_api.license_info(settings, run=_Runs(), cache_ttl=0)
    gate = threading.Event()
    calls = []

    def slow(argv):
        calls.append(argv)
        assert gate.wait(10)
        return 2, "", "broken"

    first = license_api.license_snapshot(settings, run=slow, wait=0.05)
    again = license_api.license_snapshot(settings, run=slow, wait=0.05)
    assert first["checking"] is True and again["checking"] is True and len(calls) == 1
    assert first["edition"] == "companion"
    assert first["status"] == (INFO_OK["status"] if known else "checking")

    gate.set()
    done = license_api.license_snapshot(settings, run=slow, wait=5)
    assert "checking" not in done and done["check_failed"] is True and len(calls) == 1


def test_fast_snapshot_after_key_change_never_shows_previous_key(cli_path, tmp_path, monkeypatch):
    """После смены ключа экран сразу пишет «проверяется», прежняя сводка не показывается даже
    при отказе CLI, а ответ CLI, начатого до смены ключа, в кэш не попадает."""
    import threading

    settings = _settings(cli_path)
    license_api.license_info(settings, run=_Runs(), cache_ttl=0)
    gate, started = threading.Event(), threading.Event()

    def stale_run(argv):
        started.set()
        assert gate.wait(10)
        return _Runs()(argv)

    assert license_api.license_snapshot(settings, run=stale_run, wait=0.05)["checking"] is True
    assert started.wait(5)
    license_api.invalidate_cache(key_changed=True)
    new_gate = threading.Event()
    snap = license_api.license_snapshot(
        settings, run=lambda argv: (new_gate.wait(10), (2, "", "сбой"))[1], wait=0.05)
    assert snap["status"] == "checking" and snap["key_changed"] is True and "licensee" not in snap
    new_gate.set()
    gate.set()
    failed = license_api.license_snapshot(settings, run=None, wait=5)
    assert failed["status"] == "unavailable" and failed["check_failed"] is True
    assert failed["key_changed"] is True  # быстрый отказ тоже говорит о смене ключа
    # exe на время обновления нет на диске: прежний ключ тоже не показывается
    with monkeypatch.context() as m:
        m.setattr(license_api, "_candidate_roots", lambda extra_roots=None: [tmp_path / "empty"])
        gone = license_api.license_snapshot(CompanionSettings(), wait=5)
    assert gone["status"] == "unavailable" and gone["check_failed"] and gone["key_changed"]
    assert "licensee" not in gone
    fresh = dict(INFO_OK, licensee="Новый ключ")
    snap = license_api.license_snapshot(settings, run=_Runs((0, json.dumps(fresh), "")), wait=5)
    assert snap["licensee"] == "Новый ключ" and "checking" not in snap
    # отказ без смены ключа оставляет прежние данные
    license_api.invalidate_cache()
    kept = license_api.license_snapshot(settings, run=_Runs((2, "", "сбой")), wait=5)
    assert kept["licensee"] == "Новый ключ" and kept["check_failed"] and "key_changed" not in kept


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_page_polls_while_license_is_being_checked(tmp_path):
    """«Проверяется» без сводки -- не «нет лицензии»: снимок не применяется, опрос раз в 2 с."""
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    js = (Path(server_module.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    script = "\n".join([
        "let licenseRecheckTimer = null, lastLicense = null; const applied = [], waits = [];",
        "const LICENSE_RECHECK_MS = 30000, LICENSE_CHECKING_POLL_MS = 2000;",
        "const setTimeout = (f, ms) => { waits.push(ms); return 1; }, clearTimeout = () => {};",
        "const LICENSE_CHANNEL_STATUSES = ['valid', 'expiring'], document = {querySelector: () => null};",
        "const noop = () => {}, updatesDialogIsOpen = () => false, renderLicensePane = noop,",
        "  renderLicenseNet = noop, renderLicenseBanners = noop, renderLicenseStatusline = noop,",
        "  renderCliHint = noop, renderMcpVersion = noop, renderAboutUpdates = noop, renderMcpChip = noop,",
        "  maybeShowLicenseCritModal = noop, maybeAutoNetProbe = () => applied.push(lastLicense.status);",
        "const renderLicenseChecking = () => applied.push('reset');",
        "const byId = () => ({}), describeApiError = String;",
        "let reply = null; const apiGet = async () => reply;",
        _extract_function(js, "applyLicense"),
        _extract_function(js, "takeLicense"), _extract_function(js, "refreshLicense"),
        "const ok = {status: 'valid', edition: 'companion'}, bad = {status: 'unavailable', check_failed: true};",
        "(async () => { for (const r of [{status: 'checking', checking: true},",
        "  {...ok, checking: true}, ok, bad, {...bad, key_changed: true},",
        "  {status: 'checking', checking: true, key_changed: true}])",
        "  { reply = r; await refreshLicense(); }",
        "  console.log(JSON.stringify({applied, waits})); })();"])
    path = tmp_path / "poll.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    # отказ без смены ключа держит рабочий вид, после смены ключа -- нет
    assert json.loads(proc.stdout) == {
        "applied": ["valid", "valid", "valid", "unavailable", "reset"],
        "waits": [2000, 2000, 30000, 30000, 2000]}


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_poll_failure_note_leaves_after_successful_poll(tmp_path):
    """Сообщение о сбое опроса уходит после успешного; ошибка ввода ключа остаётся."""
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    js = (Path(server_module.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    script = "\n".join([
        "let licenseRecheckTimer = null, lastLicense = null;",
        "const LICENSE_RECHECK_MS = 30000, LICENSE_CHECKING_POLL_MS = 2000;",
        "const setTimeout = () => 1, clearTimeout = () => {}, applyLicense = () => {};",
        "const renderLicenseChecking = () => {};",
        "const el = {textContent: ''}; const byId = () => el;",
        "const describeApiError = (e) => e.message;",
        "let fail = false; const apiGet = async () => {",
        "  if (fail) throw new Error('Нет связи с диспетчером'); return {status: 'valid'}; };",
        _extract_function(js, "takeLicense"), "async " + _extract_function(
            js, "refreshLicense").removeprefix("async "),
        "const poll = async (bad) => { fail = bad; await refreshLicense(); return el.textContent; };",
        "(async () => { const out = [await poll(true), await poll(false)];",
        "  el.textContent = 'Ключ не принят'; out.push(await poll(false), await poll(true),",
        "    await poll(false));",
        "  console.log(JSON.stringify(out)); })();"])
    path = tmp_path / "poll_note.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [
        "Нет связи с диспетчером", "", "Ключ не принят", "Ключ не принят", "Ключ не принят"]


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_page_reports_activation_by_server_answer(tmp_path):
    """«Подтверждена сервером» -- только по итогу фоновой попытки; активация,
    перенесённая с прежнего ключа, подтверждением не считается ни в тосте, ни в строке."""
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    js = (Path(server_module.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    script = "\n".join([
        "let licenseActPollTimer = null, licenseActPollStarted = 0, licenseRetryNotify = false;",
        "const LICENSE_ACT_POLL_MS = 1, LICENSE_ACT_POLL_MAX_MS = 9999, toasts = [];",
        "const toast = (t) => toasts.push(t), takeLicense = () => {}, runNetProbe = () => {};",
        "const why = 'Сервер активации не отвечает'; let reply = null; const apiGet = async () => reply;",
        *[_extract_function(js, name) for name in (
            "formatDate", "licenseActivationView", "finishLicenseRetry", "pollLicenseActivation",
            "licenseStoredToast")],
        "const base = {activation_state: 'active', activated: true, activated_at: '2026-10-05T10:00:00'};",
        "const at = '2026-12-28T07:00:00Z', later = '2026-12-28T08:00:00+00:00';",
        "const failed = {...base, activation_job: {state: 'done', ok: false, error: '', started_at: at},",
        "  activation_attempts_failed: 3, activation_last_error_message_ru: why};",
        "const passed = {...base, activation_job: {state: 'done', ok: true, started_at: at}};",
        "const running = {...base, activation_job: {state: 'running', started_at: at}};",
        "const healed = {...failed, activation_attempts_failed: 0, activation_last_attempt_at: later,",
        "  activation_last_error_message_ru: ''};",
        "(async () => { const got = [];",
        "  for (const retry of [false, true]) for (const r of [failed, passed]) {",
        "    toasts.length = 0; licenseRetryNotify = retry; reply = r; pollLicenseActivation(running);",
        "    await new Promise((res) => setTimeout(res, 40)); got.push(toasts.slice()); }",
        "  const row = (s) => licenseActivationView(s).text;",
        "  const stored = licenseStoredToast({...running, online_activation: {ok: null, skipped: true},",
        "    replaced: {kind: 'renewal_same_id'}});",
        "  console.log(JSON.stringify({got, stored, running: row(running), failed: row(failed),",
        "    passed: row(passed), healed: row(healed),",
        "    offline: row({...failed, activation_exempt: 'offline'})})); })();"])
    path = tmp_path / "activation.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    why = "Сервер активации не отвечает"
    assert out["got"] == [[], ["Активация подтверждена сервером"],
                          [f"Активация не подтверждена: {why}"], ["Активация подтверждена сервером."]]
    assert "в фоне" in out["stored"]
    assert out["running"] == "проверяется сервером активации…"
    assert "не подтвердил" in out["failed"] and why in out["failed"]
    here = "этом компьютере · 05.10.2026"
    assert out["passed"] == out["healed"] == out["offline"] == here
