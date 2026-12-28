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
import re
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
    assert "recheckHubAndReload(" in body
    assert "closeUpdatesDialog()" in body


# Что видит вкладка по времени: [до какой миллисекунды, ответ /api/version, исход по билету].
# Первым ещё до 5 с отвечает ПРЕЖНИЙ процесс — на нём страницу перезагружать нельзя.
_OLD, _GAP = [5000, "ok", "pending"], [12000, "down", None]
_END = 10 ** 9
WAIT_CASES = {
    "failed": [[_END, "unauthorized", "failed"]],
    "ok": [[_END, "unauthorized", "ok"]],
    "pending": [[_END, "unauthorized", "pending"]],
    "no_endpoint": [[_END, "unauthorized", None]],
    "down": [[_END, "down", None]],
    # успех, новая вкладка обновила cookie: прежний жив, пауза, новый
    "updated_session": [_OLD, _GAP, [_END, "ok", "ok"]],
    # то же, но паузу между опросами не застали
    "updated_no_gap": [[12000, "ok", "pending"], [_END, "ok", "ok"]],
    # отказ: помощник поднял прежнюю версию, cookie обновлён новой вкладкой
    "failed_session": [_OLD, _GAP, [_END, "ok", "failed"]],
    # диспетчер так и не перезапустился: прежний отвечает всё время
    "old_only": [[_END, "ok", "pending"]],
    # исход по билету узнать нельзя, но перезапуск виден по обрыву связи
    "no_endpoint_restarted": [_OLD, _GAP, [_END, "ok", None]],
}


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_wait_for_hub_restart_never_claims_success_without_outcome(tmp_path):
    """Исход виден всегда; перезагрузка — только на подтверждённый новый живой процесс."""
    import shutil
    import subprocess
    js = _read_js()
    functions = "\n".join(_extract_function(js, n) for n in (
        "rememberPendingHubUpdate", "readHubUpdateOutcome", "showHubUpdateFailed",
        "recheckHubAndReload", "waitForHubRestart"))
    script = f'''
const cases = {json.dumps(WAIT_CASES, ensure_ascii=False)};
const HUB_UPDATE_PENDING_KEY = "k", HUB_SHORTCUT_HINT = "ярлыком";
const HUB_SELF_UPDATE_WAIT_MS = 120000, HUB_SELF_UPDATE_POLL_MS = 1500;
const HUB_FETCH_TIMEOUT_MS = 5000;
const INSTALL_SESSION_WAIT_MS = 30000;
let now = 0, current = null, overlay = null, reloads = [], tickets = [], hubVersion = "1";
Date.now = () => now;
const sleep = async (ms) => {{ now += ms; }};
const sessionStorage = {{ setItem() {{}} }};
const window = {{ location: {{ reload() {{ reloads.push(now); }} }} }};
const phase = () => current.find((p) => now < p[0]);
const probeHubByCookie = async () => phase()[1];
const showInstallOverlay = (text, hint, closable, label, handler, details) => {{
  overlay = {{ text, hint, label: label || "", handler, details: details || "" }}; }};
const fetch = async (url, opts) => {{
  tickets.push(url + " " + opts.headers["X-Standkit-Update-Ticket"]);
  const state = phase()[2];
  if (phase()[1] === "down") throw new TypeError("refused");
  return {{ ok: !!state, json: async () => ({{ state, reason: state === "failed" ? "файл занят" : "" }}) }}; }};
{functions}
(async () => {{
  const out = {{}};
  for (const [name, c] of Object.entries(cases)) {{
    now = 0; current = c; reloads = []; tickets = []; overlay = null;
    await waitForHubRestart({{ log: "C:\\\\hub_self_update.log", outcome_ticket: "T" }});
    out[name] = {{ text: overlay.text, hint: overlay.hint, label: overlay.label, reloads: reloads.slice(), now,
                  details: overlay.details, ticket: tickets[0] || "" }};
    if (name === "failed") {{ await overlay.handler(); out.failed_click = overlay.hint; }}
    if (name === "down") {{
      await overlay.handler(); out.down_click = [reloads.length, overlay.hint];
      current = [[1e9, "ok", null]];
      await overlay.handler(); out.alive_click = reloads.length;
    }}
  }}
  console.log(JSON.stringify(out));
}})();
'''
    path = tmp_path / "wait.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)

    for name in ("failed", "failed_session"):
        assert r[name]["text"] == "Обновление диспетчера не удалось.", name
        assert "файл занят" in r[name]["details"], name
        assert "hub_self_update.log" in r[name]["details"], name
        assert r[name]["label"] == "Обновить установщиком" and r[name]["reloads"] == [], name
        assert r[name]["now"] < 120000, name
    assert r["failed"]["ticket"] == "/api/hub/self-update-outcome T"
    # Без сессии кнопка не молчит, а говорит, где открыть окно «Обновления».
    assert "потеряла связь" in r["failed_click"]
    assert r["ok"]["text"].startswith("Диспетчер обновлён и перезапущен")
    # Перезагрузка — одна и только после того, как отвечает новый процесс.
    for name in ("updated_session", "updated_no_gap", "no_endpoint_restarted"):
        assert len(r[name]["reloads"]) == 1 and r[name]["reloads"][0] >= 12000, (name, r[name])
    for name in ("pending", "no_endpoint", "down", "old_only"):
        assert r[name]["reloads"] == [], name
        assert "обновлён и" not in r[name]["text"], name
        assert "не удалось" in r[name]["text"] or "неизвестно" in r[name]["text"], name
        assert "hub_self_update.log" in r[name]["details"], name
        assert r[name]["label"] == "Проверить", name
    assert r["old_only"]["text"].startswith("Не дождались перезапуска")
    # «Проверить» при молчащем диспетчере не уводит на страницу ошибки браузера.
    assert r["down_click"][0] == 0 and "не отвечает" in r["down_click"][1]
    assert r["alive_click"] == 1


# Настоящие probeHubByCookie и readHubUpdateOutcome на поддельном fetch. Фаза: [до какой
# миллисекунды, /api/version, исход по билету]; "hang" — соединение принято, ответа нет.
FETCH_CASES = {
    "version_hangs": [[10 ** 9, "hang", "hang"]],
    "outcome_hangs": [[10 ** 9, 401, "hang"]],
    "body_hangs": [[10 ** 9, 401, "hang_body"]],
    # прежний процесс жив, один опрос версии сорвался
    "blip_pending": [[3000, 200, "pending"], [4500, "refused", "refused"],
                     [10 ** 9, 200, "pending"]],
    "blip_unknown": [[3000, 200, "pending"], [4500, "refused", "refused"],
                     [10 ** 9, 200, "refused"]],
    # обрыв долгий, но отвечает снова прежний: пока помощник не отчитался, не перезагружаем
    "outage_pending": [[3000, 200, "pending"], [12000, "refused", "refused"],
                       [10 ** 9, 200, "pending"]],
}


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_wait_for_hub_restart_survives_hung_request_and_blip(tmp_path):
    """Повисший запрос не держит оверлей вечно; разовый сбой опроса не перезагружает."""
    import shutil
    import subprocess
    js = _read_js()
    functions = "\n".join(_extract_function(js, n) for n in (
        "probeHubByCookie", "rememberPendingHubUpdate", "readHubUpdateOutcome",
        "showHubUpdateFailed", "recheckHubAndReload", "waitForHubRestart"))
    limit = re.search(r"const HUB_FETCH_TIMEOUT_MS = (\d+)", js)
    script = f'''
const cases = {json.dumps(FETCH_CASES)};
const HUB_UPDATE_PENDING_KEY = "k", HUB_SHORTCUT_HINT = "ярлыком";
const HUB_SELF_UPDATE_WAIT_MS = 120000, HUB_SELF_UPDATE_POLL_MS = 1500;
const HUB_FETCH_TIMEOUT_MS = {limit.group(1) if limit else 0};
const INSTALL_SESSION_WAIT_MS = 30000;
let now = 0, current = null, overlay = null, reloads = 0, hubVersion = "1";
Date.now = () => now;
const sleep = async (ms) => {{ now += ms; }};
// Таймер срабатывает, только когда ждать больше нечего, и двигает виртуальные часы.
const setTimeout = (fn, ms) => setImmediate(() => {{ now += ms; fn(); }});
const clearTimeout = (h) => clearImmediate(h);
const sessionStorage = {{ setItem() {{}} }};
const window = {{ location: {{ reload() {{ reloads += 1; }} }} }};
const showInstallOverlay = (text) => {{ overlay = text; }};
const hang = (signal) => new Promise((resolve, reject) => {{
  if (signal) signal.addEventListener("abort", () => reject(new Error("aborted"))); }});
const fetch = async (url, opts) => {{
  const phase = current.find((p) => now < p[0]);
  const what = url === "/api/version" ? phase[1] : phase[2];
  if (what === "hang") return hang(opts.signal);
  if (what === "hang_body") return {{ ok: true, json: () => hang(opts.signal) }};
  if (what === "refused") throw new TypeError("refused");
  if (url === "/api/version") return {{ ok: what === 200, status: what }};
  return {{ ok: true, json: async () => ({{ state: what, reason: "" }}) }}; }};
{functions}
const out = {{}};
process.on("exit", () => console.log(JSON.stringify(out)));
(async () => {{
  for (const [name, c] of Object.entries(cases)) {{
    now = 0; current = c; reloads = 0; overlay = null;
    out[name] = {{ text: "(оверлей завис)", reloads: 0, now: 0 }};
    await waitForHubRestart({{ log: "C:\\\\hub_self_update.log", outcome_ticket: "T" }});
    out[name] = {{ text: overlay, reloads, now }};
  }}
}})();
'''
    path = tmp_path / "hang.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)

    assert sorted(r) == sorted(FETCH_CASES), r
    for name, got in r.items():
        assert got["reloads"] == 0, (name, got)
        assert "неизвестно" in got["text"] or "не удалось" in got["text"], (name, got)
        # дедлайн 120 с плюс не больше пары повисших запросов
        assert got["now"] <= 140000, (name, got)


# Свежее окно «Обновления» после неудачного самообновления: настоящие renderHubRow и
# updateCompanionActions на элементах с начальными атрибутами из index.html.
def _window_elements(html: str) -> dict:
    from html.parser import HTMLParser
    found, stack = {}, []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            ident = attrs.get("id")
            if ident:
                found[ident] = {"hidden": "hidden" in attrs, "parents": [i for _, i in stack if i],
                                "action": attrs.get("data-companion-action")}
            if tag not in ("input", "br", "img", "meta", "link", "hr"):
                stack.append((tag, ident))

        def handle_endtag(self, tag):
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0] == tag:
                    del stack[index:]
                    break

    Parser().feed(html)
    return found


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_updates_window_shows_failure_and_disables_install_via_node(tmp_path):
    """Отказ виден в свежем окне, «Установить» диспетчера неактивна; успех — наоборот."""
    import shutil
    import subprocess
    js = _read_js()
    elements = _window_elements(_read("index.html"))
    functions = "\n".join(_extract_function(js, n) for n in (
        "hubBlock", "hubIsFrozen", "hubVersionLabel", "setChip", "setDetail", "parseVersion",
        "compareVersions", "isNewerVersion", "hubSelfUpdateWaiting", "hubSelfUpdatePhase",
        "renderHubRow", "updateCompanionActions"))
    functions = "const licenseUnknownText = () => \"\";\n" + functions
    hub = {"frozen": True, "current": "0.12.38", "known_latest": "0.12.39",
           "staged": {"version": "0.12.39"}, "update_available": True, "status": "ok"}
    failed = dict(hub, self_update_outcome={"rc": 2, "reason": "нет прав"},
                  self_update_launched={"pid": 5, "version": "0.12.39", "log": "h.log"})
    script = f'''
const elements = {json.dumps(elements)};
let nodes = {{}}, companionBusy = false, hubVersion = "0.12.38";
const byId = (id) => {{
  if (!elements[id]) return null;
  return nodes[id] || (nodes[id] = {{ hidden: elements[id].hidden, disabled: false, title: "",
    textContent: "", dataset: {{ companionAction: elements[id].action }}, removeAttribute() {{}} }});
}};
const document = {{ querySelectorAll: () =>
  Object.keys(elements).filter((id) => elements[id].action).map(byId) }};
const updatesLocked = () => false;
const COMPANION_DISABLED_REASON = "", actionUnavailableReason = () => "";
{functions}
const render = (hub) => {{
  nodes = {{}};
  const status = {{ hub, actions: {{ apply_hub: true, stage_installer: true }} }};
  renderHubRow(status); updateCompanionActions(status);
  return {{ fail: !byId("upd-hub-selfupdate-fail").hidden,
    more: byId("upd-hub-selfupdate-fail-more").textContent,
    installer: !byId("upd-hub-installer-btn").hidden && !byId("upd-hub-installer-btn").disabled,
    apply: !byId("upd-hub-apply-btn").hidden, disabled: byId("upd-hub-apply-btn").disabled }};
}};
console.log(JSON.stringify([render({json.dumps(failed, ensure_ascii=False)}), render({json.dumps(hub)})]));
'''
    path = tmp_path / "window.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    failed_view, clean_view = json.loads(proc.stdout)

    assert failed_view == {"fail": True, "more": "нет прав. Журнал: h.log", "installer": True,
                           "apply": True, "disabled": True}
    assert clean_view["fail"] is False and clean_view["disabled"] is False
    # Блок не спрятан внутри строк редакций: их переключают по сводке лицензии.
    parents = elements["upd-hub-selfupdate-fail"]["parents"]
    assert "updates-overlay" in parents
    assert not {"upd-paid-rows", "upd-free-rows"} & set(parents)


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


def test_outcome_by_ticket_without_session_gives_minimum(tmp_path, monkeypatch):
    """Вкладка без сессии читает исход по своему билету — и ничего сверх исхода."""
    from tests import test_hub_companion_api as hub_api

    monkeypatch.setattr(hub_channel, "is_frozen_hub", lambda: True)
    monkeypatch.setattr(hub_channel, "_standkit_version", "0.12.39")
    monkeypatch.setattr(hub_channel, "_ensure_target_writable", lambda target: None)
    monkeypatch.setattr(hub_channel.signature, "decode_pubkey", lambda raw: b"pk")
    monkeypatch.setattr(hub_channel.signature, "verify_artifact", lambda *a, **k: {})
    monkeypatch.setattr(hub_channel, "spawn_hidden", lambda *a, **k: 7)
    state = CompanionState(tmp_path / "companion-state.json")
    _stage_hub_record(state, tmp_path, "0.12.40")
    workdir = tmp_path / "companion"
    workdir.mkdir()
    result_file = workdir / "hub_self_update_result.json"
    result_file.write_text('{"rc": 2, "reason": "прошлая попытка"}', encoding="utf-8")
    log = workdir / "hub_self_update.log"
    log.write_bytes(b"???? \x97 ????")

    ticket = hub_channel.apply_self_update(state, FakeCtx(workdir=str(workdir)))["outcome_ticket"]

    assert not log.exists() and (workdir / "hub_self_update.log.old").exists()
    assert ticket not in (tmp_path / "companion-state.json").read_text(encoding="utf-8")
    # Другой процесс (поднятый диспетчер) читает состояние с диска.
    state = CompanionState.load(tmp_path / "companion-state.json")

    class _Runner:
        def self_update_outcome_by_ticket(self, value):
            return hub_channel.outcome_by_ticket(state, value)

        def stop(self, timeout=None):
            pass

    httpd = server_module.create_hub_server(
        "127.0.0.1", 0, session_token="s" * 32,
        config_path=hub_api._write_config(tmp_path, registry_path=hub_api._write_registry(tmp_path)))
    httpd.companion_runner = _Runner()
    import threading
    import urllib.error
    import urllib.request
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def ask(value):
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/api/hub/self-update-outcome",
            headers={"X-Standkit-Update-Ticket": value} if value else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, None

    try:
        assert ask(ticket) == (200, {"state": "pending", "reason": ""})
        self_update.write_self_update_outcome(str(result_file), self_update.RC_FILE_BUSY)
        assert ask(ticket) == (200, {
            "state": "failed", "reason": self_update.RC_REASONS[self_update.RC_FILE_BUSY]})
        self_update.write_self_update_outcome(str(result_file), self_update.RC_OK)
        # Помощник доложил успех, но отвечает прежняя версия — успех не утверждаем.
        assert ask(ticket)[1]["state"] == "pending"
        monkeypatch.setattr(hub_channel, "_standkit_version", "0.12.40")
        hub_channel.hub_status(state)  # новый диспетчер снимает запись о запуске
        assert ask(ticket) == (200, {"state": "ok", "reason": ""})
        assert ask(None)[0] == ask("чужой".encode().hex())[0] == 404
        state.hub["self_update_ticket"]["issued_at"] -= hub_channel.OUTCOME_TICKET_TTL_S + 1
        assert ask(ticket)[0] == 404
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_render_hub_row_and_actions_reflect_self_update_outcome():
    # Блок отказа стоит ДО строк редакций: виден и без сводки лицензии.
    html = _read("index.html")
    assert html.index('id="upd-hub-selfupdate-fail"') < html.index('id="upd-paid-rows"')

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
    assert 'hubPhase !== ""' in actions
    assert "selfUpdateLost" in hub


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
             "hubSelfUpdateWaiting", "hubSelfUpdatePhase", "pendingHubInstaller",
             "repairHubByInstaller", "describeAutoEvent", "describeAutoDecision")
    both = {"state": {"releases": {"known_latest": "1.5.123", "staged_version": "1.5.123",
                                   "current_version": "1.5.107", "update_available": True}},
            "actions": {"apply_update": True, "apply_installer": True},
            "installer": {"staged": {"version": "1.5.123"}}}
    script = "\n".join([*(_extract_function(js, n) for n in names),
        "const AUTO_REASON_TEXT = {ring: (v) => 'ring ' + v};",
        f"const both = {json.dumps(both)};",
        "const launch = (ageSec, outcome) => ({self_update_outcome: outcome || null, self_update_launched:",
        "  {pid: 1, version: '0.12.39', launched_at: isNaN(ageSec) ? '' : new Date(Date.now() - ageSec * 1000).toISOString()}});",
        "const noInst = JSON.parse(JSON.stringify(both)); noInst.installer = {};",
        # «Обновить установщиком» при актуальной версии MCP: скачать и сразу предложить установку
        "let lastCompanionStatus = null, calls = []; const errorEl = {textContent: ''};",
        "const byId = () => errorEl;",
        "const card = (staged) => ({state: {releases: {current_version: '1.5.125'}}, installer: {staged}});",
        "let published = null;",
        "const runCompanionAction = async (a) => { calls.push(a); lastCompanionStatus = card(published); };",
        "const installUpdateFlow = async () => { calls.push('install'); };",
        "const repair = async (p) => { published = p; calls = []; errorEl.textContent = '';",
        "  lastCompanionStatus = card(null); await repairHubByInstaller({}); return [calls, errorEl.textContent]; };",
        "(async () => console.log(JSON.stringify({",
        "  repairSame: await repair({version: '1.5.125', for_hub: true}),",
        "  repairNone: await repair(null),",
        "  installBoth: mcpUpdateView(both).install,",
        "  installNoInstaller: mcpUpdateView(noInst).install,",
        "  waitSame: hubSelfUpdateWaiting({self_update_launched: {pid: 1, version: '0.12.38'}}, '0.12.38', false),",
        "  waitNewer: hubSelfUpdateWaiting(launch(60), '0.12.38', false),",
        "  phases: [launch(60), launch(301), launch(NaN), launch(301, {rc: 0})].map((h) => hubSelfUpdatePhase(h, '0.12.38', false)),",
        "  phaseFailed: hubSelfUpdatePhase(launch(301), '0.12.38', true),",
        "  decisionStale: describeAutoDecision({reason: 'ring', version: '1.5.123'}, '1.5.123'),",
        "  decisionNew: describeAutoDecision({reason: 'ring', version: '1.5.124'}, '1.5.123'),",
        "  eventStale: describeAutoEvent({kind: 'applied', from: '1.5.52', to: '1.5.91'}, '1.5.123'),",
        "})))();"])
    path = tmp_path / "one_install.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    # при готовом установщике тихая подмена не показывается — одна кнопка
    assert r["installBoth"] is False and r["installNoInstaller"] is True
    assert r["waitSame"] is False and r["waitNewer"] is True
    assert r["repairSame"] == [["stage_installer", "install"], ""]
    assert r["repairNone"][0] == ["stage_installer"] and "у издателя" in r["repairNone"][1]
    # помощник пропал без исхода: ожидание кончается, а не висит вечно
    assert r["phases"] == ["waiting", "lost", "lost", "lost"] and r["phaseFailed"] == ""
    assert r["decisionStale"] == "" and r["decisionNew"] == "ring 1.5.124"
    assert r["eventStale"].startswith("Последняя автоматическая установка: версия 1.5.91")
    assert "сейчас установлена 1.5.123" in r["eventStale"]


@pytest.mark.skipif(NODE_BIN is None, reason="node недоступен в этой среде")
def test_updates_elevation_warning_only_when_install_needs_admin_via_node(tmp_path):
    """При установке «для меня» плашки нет; «для всех» и после отказа
    elevation_required -- есть, пока названная в отказе версия не установлена."""
    import subprocess
    js = _read_js()
    names = ("releasesBlock", "parseVersion", "compareVersions", "isNewerVersion",
             "installNeedsAdmin", "renderUpdatesElevationWarning")
    script = "\n".join([*(_extract_function(js, n) for n in names),
        "const banner = {hidden: true}; const byId = () => banner;",
        "let lastElevationData = null, lastCompanionStatus = null;",
        "const shown = (needs, event, current) => {",
        "  lastElevationData = {elevated: false, can_restart: true, install_needs_admin: needs};",
        "  lastCompanionStatus = event ? {state: {releases: {last_auto_event: event, current_version: current}}} : null;",
        "  renderUpdatesElevationWarning(); return !banner.hidden; };",
        "const refusal = {kind: 'elevation_required', to: '1.5.130'};",
        "console.log(JSON.stringify([shown(false), shown(true), shown(false, refusal, '1.5.125'),",
        "  shown(false, refusal, '1.5.130'), shown(false, {kind: 'applied', to: '1.5.130'}, '1.5.125')]));"])
    path = tmp_path / "elevation_warning.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [False, True, True, False, False]

@pytest.mark.skipif(NODE_BIN is None, reason="node недоступен в этой среде")
def test_refused_manual_install_shows_elevation_warning_via_node(tmp_path):
    """Отказ из-за прав (установка MCP: сразу или по журналу установщика;
    самообновление диспетчера) даёт причину и кнопку перезапуска с правами."""
    import subprocess
    js = _read_js()
    names = ("releasesBlock", "installNeedsAdmin", "renderUpdatesElevationWarning",
             "requireUpdatesElevation")
    script = "\n".join([*(_extract_function(js, n) for n in names),
        *("async " + _extract_function(js, n).removeprefix("async ")
          for n in ("installUpdateFlow", "applyHubFlow", "waitForInstallerRestart")),
        "const banner = {hidden: true}; const errorEl = {textContent: ''};",
        "const byId = (id) => id === 'upd-elevation-warning' ? banner : errorEl;",
        "let companionBusy = false, lastCompanionStatus = null, kind = '';",
        "let lastElevationData = {elevated: false, can_restart: true, install_needs_admin: false};",
        "const COMPANION_ACTION_PATHS = {}, COMPANION_ACTION_BUSY = {}, COMPANION_ACTION_REASONS = {};",
        "const HUB_APPLY_WAIT_MS = 1000;",
        "const pendingInstaller = () => ({version: '1.5.130'}), pendingHubInstaller = () => null;",
        "const confirmPausedInstall = async () => true, styledConfirm = async () => true;",
        "const INSTALL_CLOSE_APPS_NOTE = '', INSTALL_CLOSE_APPS_DETAILS = '';",
        "const installerPreviewText = () => '', describeApiError = (e) => e.message;",
        "const setButtonBusy = () => {}, clearButtonBusy = () => {}, updateCompanionActions = () => {};",
        "const setNote = () => {}, refreshCompanionStatus = async () => {};",
        "const apiSend = async () => { const e = new Error('x'); e.data = {kind}; throw e; };",
        "let overlay = null, restarted = 0, hubRestarting = 0;",
        "const INSTALL_POLL_MS = 1, INSTALL_WAIT_MS = 1000, INSTALL_EXIT_GRACE_MS = 0;",
        "const sleep = async () => {}, installerBlock = (st) => st;",
        "const apiGet = async () => ({launched: {running: false, needs_admin: true}});",
        "const showInstallOverlay = (...a) => { overlay = a; }, hideInstallOverlay = () => {};",
        "const closeUpdatesDialog = () => { hubRestarting++; }, openUpdatesDialog = () => {};",
        "const restartElevatedFlow = () => { restarted++; };",
        "const INSTALL_PENDING_KEY = 'pending', removed = [];",
        "const sessionStorage = {removeItem: (k) => removed.push(k)};",
        "(async () => { const out = [];",
        "  for (kind of ['local_io', 'elevation_required']) {",
        "    await installUpdateFlow({}); out.push(!banner.hidden); }",
        "  banner.hidden = true; lastElevationData.install_needs_admin = false;",
        "  await applyHubFlow({}); out.push(!banner.hidden, hubRestarting);",
        "  banner.hidden = true; lastElevationData.install_needs_admin = false;",
        "  await waitForInstallerRestart({}); out.push(overlay[0].includes('права администратора'));",
        "  overlay[4](); out.push(!banner.hidden, restarted, removed.join());",
        "  console.log(JSON.stringify(out)); })();"])
    path = tmp_path / "refused_install.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [False, True, True, 0, True, True, 1, 'pending']


@pytest.mark.skipif(NODE_BIN is None, reason="node недоступен в этой среде")
def test_apply_hub_silent_server_ends_with_unconfirmed_overlay_via_node(tmp_path):
    """Сервер принял apply-hub и молчит -- по пределу ожидания спиннер снят,
    действия окна разблокированы, оверлей «не подтвердил» с «Проверить» без «не удалось»."""
    import subprocess
    js = _read_js()
    limit = re.search(r"const HUB_APPLY_WAIT_MS = (\d+);", js)
    assert limit and int(limit.group(1)) == 60000
    script = "\n".join([
        "async " + _extract_function(js, "applyHubFlow").removeprefix("async "),
        "const errorEl = {textContent: ''}; const byId = () => errorEl;",
        "let companionBusy = false, lastCompanionStatus = {};",
        "const HUB_APPLY_WAIT_MS = 20;",
        "const COMPANION_ACTION_PATHS = {}, COMPANION_ACTION_BUSY = {};",
        "const styledConfirm = async () => true, describeApiError = (e) => e.message;",
        "let spinner = false, locked = null, overlay = null, checked = 0;",
        "const setButtonBusy = () => { spinner = true; }, clearButtonBusy = () => { spinner = false; };",
        "const updateCompanionActions = () => { locked = companionBusy; };",
        "const apiSend = () => new Promise(() => {});",
        "const showInstallOverlay = (...a) => { overlay = a; }, closeUpdatesDialog = () => {};",
        "const recheckHubAndReload = () => { checked++; };",
        "(async () => { await applyHubFlow({}); overlay[4]();",
        "  console.log(JSON.stringify({spinner, locked, checked, label: overlay[3],",
        "    text: [overlay[0], overlay[1], overlay[5]].join(' ')})); })();"])
    path = tmp_path / "apply_hub_silent.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    assert (r["spinner"], r["locked"], r["checked"], r["label"]) == (False, False, 1, "Проверить")
    assert "Диспетчер не подтвердил обновление" in r["text"]
    assert "не удалось" not in r["text"].lower()


def test_install_needs_admin_follows_install_dir_write_access(tmp_path, monkeypatch):
    """Права нужны, если каталог установки не пишется без повышения либо установка
    «для всех» -- тогда даже при каталоге, открытом на запись."""
    from standkit_hub import server
    monkeypatch.setattr(server._installed_exe, "is_machine_install_only", lambda: True)
    monkeypatch.setattr(server._installed_exe, "install_dirs", lambda: [str(tmp_path)])
    assert server._install_needs_admin() is True
    monkeypatch.setattr(server._installed_exe, "is_machine_install_only", lambda: False)
    monkeypatch.setattr(server._installed_exe, "install_dirs", lambda: [str(tmp_path)])
    assert server._install_needs_admin() is False
    assert list(tmp_path.iterdir()) == []

    def _denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(server, "create_exclusive", _denied)
    assert server._install_needs_admin() is True
    monkeypatch.setattr(server._installed_exe, "install_dirs", lambda: [])
    assert server._install_needs_admin() is False


# ======================================================================================
# Плашка окна «Обновления» — «что случилось — что нажать», подробности по запросу
# ======================================================================================
NOTE_LIMIT = 140  # две строки; узкая колонка строки канала — вдвое короче


def test_update_notes_in_markup_and_literals_fit_two_lines():
    """Тексты плашек из разметки и постоянные тексты из app.js не длиннее лимита."""
    html = _read("index.html")
    window = html[html.index('id="updates-overlay"'):html.index('id="updates-footer-note"') + 200]
    window = re.sub(r"<!--.*?-->|<svg.*?</svg>|<details.*?</details>|<button.*?</button>",
                    " ", window, flags=re.S)
    texts = [re.sub(r"<[^>]+>", "", " ".join(t.split())).strip()
             for t in re.split(r"</?(?:div|p|select|option)\b[^>]*>", window)]
    assert max(map(len, texts)) <= NOTE_LIMIT, max(texts, key=len)

    js = _read_js()
    long = []
    for name in ("describeAutoEvent", "mcpUpdateView", "renderInstallerRow", "renderMcpRow",
                 "renderHubRow", "renderSelfVersionRow", "waitForInstallerRestart",
                 "waitForHubRestart", "showHubUpdateFailed", "patternsIndexReason"):
        body = re.sub(r"^\s*//.*$", "", _extract_function(js, name), flags=re.M)
        # подсказки (title, hint, details) длиной не ограничены
        body = re.sub(r"(?:\.title|Hint|\.hint|[dD]etails)\s*=[^;]*;", "", body)
        for quoted, templated in re.findall(r'"([^"\n]*)"|`([^`]*)`', body):
            text = re.sub(r"\$\{[^}]*\}", "1.5.123", quoted or templated)
            if len(text) > NOTE_LIMIT and re.search("[а-яё]", text):
                long.append((name, text))
    assert long == []


@pytest.mark.skipif(NODE_BIN is None, reason="node недоступен в этой среде")
def test_long_reasons_go_to_hint_or_more_via_node(tmp_path):
    """Причина отказа и путь к журналу — в подсказке/«Подробнее», не в плашке."""
    import subprocess
    js = _read_js()
    names = ("releasesBlock", "installerBlock", "parseVersion", "compareVersions",
             "isNewerVersion", "pendingInstaller", "formatMegabytes", "mcpUpdateView",
             "setNote", "autoEventNextStep", "describeAutoEvent")
    reason = ("причина " * 40).strip()
    refusal = reason + ". Перезапустите диспетчер с правами администратора."
    script = "\n".join([*(_extract_function(js, n) for n in names),
        "const NOTE_LIMIT = 140;",
        f"const reason = {json.dumps(reason)};",
        "const view = mcpUpdateView({state: {releases: {known_latest: '2.0.0', status: 'error',",
        "  current_version: '1.0.0', update_available: true, detail: reason}}});",
        f"const node = {{}}; setNote(node, {json.dumps(refusal)});",
        "const next = (kind, rel) => describeAutoEvent({kind, from: '1.0.0', to: '2.0.0'}, '1.0.0',",
        "  autoEventNextStep({state: {releases: rel}}, {kind, from: '1.0.0'}));",
        "console.log(JSON.stringify([view.detail, view.hint, node.textContent, node.title,",
        "  [next('install_failed', {update_available: true}), next('rolled_back', {bad_versions: ['1.0.0']}),",
        "   next('rolled_back', {})]]));"])
    path = tmp_path / "notes.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE_BIN, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    detail, hint, shown, title, events = json.loads(proc.stdout)
    # неудачная автоматика говорит, что нажать, -- по кнопкам, которые сейчас есть
    assert [e.split("— ")[1] for e in events] == [
        "нажмите «Скачать»", "для повтора нажмите «Разрешить снова»",
        "нажмите «Проверить обновления»"]
    assert len(detail) <= 80 and "Повторить" in detail and hint == reason
    # отказ действия виден целиком вместе с советом (перенос -- стилем), без подсказки
    assert shown == refusal and not title
    assert 'id="upd-hub-selfupdate-fail-more"' in _read("index.html")


# [до какой миллисекунды, /api/version, исход по билету] — вкладка после запуска установщика.
INSTALL_CASES = {
    "ok": [[10 ** 9, "unauthorized", "ok"]],
    "failed": [[6000, "unauthorized", "pending"], [10 ** 9, "unauthorized", "failed"]],
    "unknown": [[10 ** 9, "unauthorized", None]],
    "slow_ok": [[60000, "unauthorized", "pending"], [10 ** 9, "unauthorized", "ok"]],
}


@pytest.mark.skipif(__import__("shutil").which("node") is None,
                    reason="node недоступен в этой среде")
def test_wait_for_installer_restart_claims_success_only_on_outcome(tmp_path):
    """Вкладка без сессии — три исхода установки, успех только подтверждённый."""
    import shutil
    import subprocess
    js = _read_js()
    functions = "\n".join(_extract_function(js, n) for n in (
        "readHubUpdateOutcome", "waitForInstallerRestart"))
    script = f'''
const cases = {json.dumps(INSTALL_CASES)};
const INSTALL_WAIT_MS = 600000, INSTALL_POLL_MS = 2000, INSTALL_EXIT_GRACE_MS = 15000;
const INSTALL_SESSION_WAIT_MS = 30000, HUB_FETCH_TIMEOUT_MS = 5000, INSTALL_PENDING_KEY = "k";
const INSTALL_CLOSE_APPS_NOTE = "", INSTALL_CLOSE_APPS_DETAILS = "";
let now = 0, current = null, overlay = null, removed = 0;
Date.now = () => now;
const sleep = async (ms) => {{ now += ms; }};
const sessionStorage = {{ removeItem() {{ removed++; }} }};
const phase = () => current.find((p) => now < p[0]);
const apiGet = async () => {{ const e = new Error("401"); e.status = 401; throw e; }};
const isNetworkError = () => false;
const probeHubByCookie = async () => phase()[1];
const showInstallOverlay = (text, hint, closable, label, handler, details) => {{
  overlay = {{ text, details: details || "" }}; }};
const fetch = async () => {{ const state = phase()[2];
  return {{ ok: !!state, json: async () => ({{ state, reason: state === "failed" ? "версия прежняя" : "" }}) }}; }};
{functions}
(async () => {{
  const out = {{}};
  for (const [name, c] of Object.entries(cases)) {{
    now = 0; current = c; overlay = null; removed = 0;
    await waitForInstallerRestart({{ log: "installer_setup.log", outcome_ticket: "T" }});
    out[name] = {{ ...overlay, now, removed }};
  }}
  console.log(JSON.stringify(out));
}})();
'''
    path = tmp_path / "installer_wait.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)

    assert r["ok"]["text"].startswith("Обновление установлено")
    assert r["slow_ok"]["text"].startswith("Обновление установлено") and r["slow_ok"]["now"] >= 60000
    assert r["failed"]["text"] == "Обновление не установлено." and r["failed"]["removed"] == 1
    assert "версия прежняя" in r["failed"]["details"]
    assert "installer_setup.log" in r["failed"]["details"]
    assert "неизвестно" in r["unknown"]["text"]
    assert "Обновление установлено" not in r["unknown"]["text"]


def test_installer_outcome_by_ticket_follows_disk_version(tmp_path, monkeypatch):
    """Исход установщика — по версии поставки на диске и журналу установки."""
    from standkit_companion import releases

    alive = [True]
    monkeypatch.setattr(releases, "is_alive", lambda pid: alive[0])
    log = tmp_path / "installer_setup.log"
    on_disk = ["1.0.0"]
    monkeypatch.setattr(releases, "manifest_version", lambda binary: on_disk[0])
    state = CompanionState(tmp_path / "companion-state.json")
    ticket, state.releases["installer_ticket"] = releases.issue_outcome_ticket(
        version="1.1.0", standkit_version=None, for_hub=False, pid=7,
        launched_at=releases.utc_now_iso(), log=str(log), binary="x")
    state.save()
    state = CompanionState.load(tmp_path / "companion-state.json")

    def ask():
        return releases.installer_outcome_by_ticket(state, ticket)["state"]

    assert ask() == "pending"
    alive[0] = False
    assert ask() == "failed"
    on_disk[0] = "1.1.0"
    assert ask() == "ok"
    log.write_text("2026 BPMKIT_PARTIAL: copy\n", encoding="utf-8")
    assert ask() == "failed"
    log.unlink()
    on_disk[0] = None
    assert ask() == "unknown"
    # «Ради диспетчера»: версия MCP не меняется, без версии диспетчера сверить не с чем.
    on_disk[0] = "1.1.0"
    state.releases["installer_ticket"]["for_hub"] = True
    assert ask() == "unknown"
    assert releases.installer_outcome_by_ticket(state, "чужой") is None


def test_long_check_failure_wraps_inside_updates_window():
    """Длинная причина отказа в шапке переносится, «проверено …» -- в одну строку."""
    css = re.sub(r"/\*.*?\*/", "", (WEB_DIR / "style.css").read_text(encoding="utf-8"), flags=re.S)
    rules = [([s.strip() for s in head.split(",")], body)
             for head, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]

    def props(*selectors):
        return "".join(body for heads, body in rules if set(heads) & set(selectors))

    status = props(".upd-checked-at", ".modal-box-updates .upd-checked-at",
                   ".modal-box-updates #updates-check-status")
    assert "nowrap" not in status
    assert "max-width" in status and "overflow-wrap: anywhere" in status
    assert "nowrap" in props(".modal-box-updates #updates-checked-at")
    assert "overflow-wrap: anywhere" in props(".modal-box-updates #updates-error")
