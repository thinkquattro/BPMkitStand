# -*- coding: utf-8 -*-
"""Режим данных стенда в разделе «Данные и телеметрия»: ``standkit_hub/data_mode_api.py``,
маршрут ``/api/data-mode`` и форма. Хаб поднимается настоящий, реестр — временный файл."""

from __future__ import annotations

import json
import subprocess

import pytest

from standkit_hub import data_mode_api
from tests.test_hub_consent_api import (  # noqa: F401 -- hub: фикстура
    NODE, _consent_pane_html, _extract_function, _request, _web, hub)


def _post(base_url, token, body, origin=None):
    return _request(base_url, "/api/data-mode", token=token, method="POST", body=body,
                    origin=origin or base_url)


def test_data_mode_is_read_and_written_to_stand_record(hub, tmp_path, monkeypatch):  # noqa: F811
    """Режим и помеченные поля пишутся в запись стенда, остальной реестр не меняется; отказы
    (чужой origin, незнакомый режим, стенд BPMkit Server, занятый lock) файл не трогают."""
    base_url, token = hub
    path = tmp_path / "projects.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["scaffold_root"] = "C:/work"
    data["projects"]["demo"].update({"заметка": "как было", "data_mode": "ерунда"})
    data["projects"]["far"] = {"transport": "server", "server_url": "https://s.example"}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")

    status, info, _ = _request(base_url, "/api/data-mode", token=token)
    assert status == 200
    assert [m["value"] for m in info["modes"]] == ["full", "masked", "structure"]
    entries = {s["name"]: s for s in info["stands"]}
    # незнакомое значение BPMkit считает структурой — диспетчер показывает то же
    assert (entries["demo"]["mode"], entries["demo"]["broken"]) == ("structure", True)
    assert entries["far"]["on_server"] is True

    status, info, _ = _post(base_url, token, {
        "stand": "demo", "mode": "masked", "mask_columns": ["Email", " *Phone* ", "Email", ""]})
    assert status == 200, info
    after = json.loads(path.read_text(encoding="utf-8-sig"))
    data["projects"]["demo"].update({"data_mode": "masked", "data_mask_columns": ["Email", "*Phone*"]})
    assert after == data
    assert not (tmp_path / "projects.json.lock").exists()

    # режим без списка полей список не стирает
    assert _post(base_url, token, {"stand": "demo", "mode": "full"})[0] == 200
    data["projects"]["demo"]["data_mode"] = "full"

    monkeypatch.setattr(data_mode_api, "LOCK_TIMEOUT_SEC", 0.1)
    assert _request(base_url, "/api/data-mode")[0] == 401
    good = {"stand": "demo", "mode": "structure"}
    assert _post(base_url, token, good, origin="http://evil.example")[0] == 403
    for body, code in ((dict(good, mode="open"), 400), (dict(good, mode=""), 400),
                       (dict(good, extra=1), 400), (dict(good, mask_columns=["*"]), 400),
                       (dict(good, mask_columns=[1]), 400), (dict(good, stand="нет"), 404),
                       (dict(good, stand="far"), 409)):
        status, answer, _ = _post(base_url, token, body)
        assert (status, bool(answer.get("error"))) == (code, True), (body, answer)
    lock = tmp_path / "projects.json.lock"
    lock.write_text("", encoding="utf-8")
    assert _post(base_url, token, good)[0] == 409
    assert lock.exists()  # чужой lock не снимаем
    assert json.loads(path.read_text(encoding="utf-8")) == data


@pytest.mark.skipif(NODE is None, reason="node недоступен в этой среде")
def test_data_mode_form_shows_stand_mode_and_sends_it(tmp_path):
    """Форма вне блока, зависящего от CLI; показывает режим выбранного стенда, у стенда BPMkit
    Server закрыта, при отказе сохраняет набранное."""
    pane = _consent_pane_html(_web("index.html"))
    assert pane.index('id="data-mode-block"') > pane.index('id="consent-status"')
    js = _web("app.js")
    names = ("dataModeEntry", "dataModeNote", "renderDataModeEntry", "fillSelect",
             "applyDataMode", "saveDataMode")
    script = """
'use strict';
const nodes = {};
function byId(id) {
  if (!nodes[id]) nodes[id] = { value: "", textContent: "", hidden: false, disabled: false,
    options: [], replaceChildren(...o) { this.options = o; this.value = o.length ? o[0].value : ""; } };
  return nodes[id];
}
const document = { createElement: () => ({}) };
const describeApiError = (e) => e.message;
let lastDataMode = null, sent = null, reply = null;
const apiSend = async (method, path, body) => { sent = [method, path, body]; return reply(); };
""" + "\n".join(_extract_function(js, name) for name in names) + """
(async () => {
  const modes = ["full", "masked", "structure"].map((m) => ({ value: m, label: m }));
  const info = { default: "b", modes, stands: [
    { name: "a", mode: "full", mask_columns: [], on_server: true },
    { name: "b", mode: "masked", mask_columns: ["Email", "Phone"], on_server: false } ] };
  const out = {};
  applyDataMode(info);
  out.first = [byId("data-mode-stand").value, byId("data-mode-mode").value,
    byId("data-mode-columns").value, byId("data-mode-save-btn").disabled];
  byId("data-mode-columns").value = "Email, *Inn*\\n";
  reply = () => { throw new Error("отказ"); };
  await saveDataMode();
  out.refused = [byId("data-mode-error").textContent, byId("data-mode-columns").value];
  reply = () => info;
  await saveDataMode();
  out.sent = sent;
  out.status = byId("data-mode-status").textContent;
  byId("data-mode-stand").value = "a";
  renderDataModeEntry();
  out.server = [byId("data-mode-save-btn").disabled, byId("data-mode-note").hidden];
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e.stack); process.exit(1); });
"""
    path = tmp_path / "data_mode.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([NODE, str(path)], capture_output=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["first"] == ["b", "masked", "Email\nPhone", False]
    assert out["refused"] == ["отказ", "Email, *Inn*\n"]
    assert out["sent"] == ["POST", "/api/data-mode",
                           {"stand": "b", "mode": "masked", "mask_columns": ["Email", "*Inn*"]}]
    assert out["status"] == "Сохранено"
    assert out["server"] == [True, False]
