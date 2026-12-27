# -*- coding: utf-8 -*-
"""Кнопка «Тест» стенда BPMkit Server: токен, имя стенда на сервере и версия сервера.

Протокол сервера знает BPMkit, поэтому проверяет он, одним вызовом CLI (ничего не сохраняя)::

    BPMkit.exe setup server-connect --url <адрес> --check --stand <имя>
                                    (--token-stdin | --token-ref <ref>)

Токен из поля формы уходит стандартным вводом дочернего процесса, а ранее сохранённый CLI сам
берёт из своего хранилища по ссылке: ни в argv, ни в ответ, ни в журнал значение не попадает.
"""
from __future__ import annotations

import subprocess
from typing import Callable, Optional

from standkit.platform import run_console_tree
from standkit_hub import license_api

__all__ = ["TIMEOUT_S", "checks"]

#: Холодный старт ``.exe`` под антивирусом плюс ответы сервера.
TIMEOUT_S = 120.0

_TOKEN, _STAND, _VERSION = (
    ("server.token", "Токен"), ("server.stand", "Стенд на сервере"),
    ("server.version", "Версия сервера"))
#: Отказы, при которых до проверки токена дело не дошло.
_NOT_ABOUT_TOKEN = ("dns", "refused", "timeout", "network", "protocol", "not_found",
                    "server_error", "bad_url", "insecure")


def _row(what: tuple, status: str, message: str) -> dict:
    return {"id": what[0], "label": what[1], "status": status, "message": message}


def _run(argv: list, token: Optional[str]) -> tuple:
    try:
        kwargs = {} if token is None else {"input": token + "\n"}
        proc = run_console_tree(list(argv), capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=TIMEOUT_S, **kwargs)
    except subprocess.TimeoutExpired:
        return -1, "", f"BPMkit.exe не ответил за {int(TIMEOUT_S)} с"
    except Exception as exc:  # noqa: BLE001 - один вид отказа наружу
        return -1, "", f"{type(exc).__name__}: {exc}"
    return int(proc.returncode or 0), proc.stdout or "", proc.stderr or ""


def checks(cli: Optional[list], url: str, stand: str, *, token: str = "", ref: str = "",
           run: Callable = _run) -> list:
    """Строки проверки. «Не удалось проверить» -- ``skip``/``warn`` с причиной, а не ``ok``."""
    stand, token, ref = stand.strip(), token.strip(), ref.strip()
    if not cli:
        return [_row(_TOKEN, "skip", "токен, имя стенда и версия сервера не проверены: не найден "
                                     "BPMkit.exe (Настройки → Основные → «CLI BPMkit»)")]
    if not token and not ref:
        return [_row(_TOKEN, "fail", "не задан")]
    base = list(cli) + ["setup", "server-connect", "--url", url, "--check"]
    source = ["--token-stdin"] if token else ["--token-ref", ref]
    rc, out, err = run(base + source + (["--stand", stand] if stand else []), token or None)
    data = license_api._parse_json(out)
    old_cli = data is None and license_api.is_unknown_command(rc, err)
    if old_cli and token:   # прежний BPMkit умеет проверить только токен
        rc, out, err = run(base + source, token)
        data = license_api._parse_json(out)
    elif old_cli:
        return [_row(_TOKEN, "skip", "сохранённый токен, имя стенда и версия сервера не "
                                     "проверены: установленный BPMkit этого не умеет, обновите его")]
    if data is None:
        lines = (err or "").strip().splitlines()
        return [_row(_TOKEN, "warn", "проверить не удалось: "
                     + (lines[-1][:300] if lines else f"код возврата {rc}"))]
    message = str(data.get("message") or "")[:500]
    kind = str(data.get("kind") or "")
    if not data.get("ok") and kind != "stand_unknown":
        if kind in _NOT_ABOUT_TOKEN or kind.startswith("tls"):
            return [_row(_TOKEN, "fail", f"не проверен: {message}")]
        return [_row(_TOKEN, "fail", message or "сервер токен не принял")]
    rows = [_row(_TOKEN, "ok", "сервер токен принял")]
    if not stand:
        return rows + [_row(_STAND, "fail", "имя стенда на сервере не задано")]
    if old_cli:
        return rows + [_row(_STAND, "skip", "имя стенда и версия сервера не проверены: "
                                            "установленный BPMkit этого не умеет, обновите его")]
    known = data.get("stand_known")
    if known is True:
        rows.append(_row(_STAND, "ok", f"'{stand}' на сервере есть"))
    elif known is False:
        rows.append(_row(_STAND, "fail", message))
    else:
        rows.append(_row(_STAND, "warn", "список стендов сервер не отдал: имя не проверено"))
    version, verdict = str(data.get("server_version") or ""), data.get("version_kind")
    if verdict == "ok":
        rows.append(_row(_VERSION, "ok", f"{version}, совместима с этим BPMkit"))
    elif verdict in ("version_server_older", "version_local_older"):
        rows.append(_row(_VERSION, "fail", str(data.get("version_message") or "")[:500]))
    else:
        rows.append(_row(_VERSION, "warn", f"{version or 'неизвестна'}: совместимость не проверена"))
    return rows
