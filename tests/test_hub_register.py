"""
Тесты ``POST /api/stand/register`` (standkit_hub.server::_api_stand_register)
— кнопка "Зарегистрировать стенд" веб-дашборда. Пишет запись УЖЕ существующего
стенда в общий реестр (projects.json), НЕ провижининг.

Переиспользует лёгкие хелперы поднятия хаба в daemon-потоке из
tests/test_hub_server.py (тот же паттерн, без реальной сети/БД).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

import standkit_hub.server as server_module
from standkit.registry import Registry
from standkit_hub.config import DEFAULT_REMOTE_TOKEN_REF
from standkit_hub.server import _REGISTER_ALLOWED_FIELDS

from tests.test_hub_server import _request, _start_hub, _write_config


WEB_DIR = Path(server_module.__file__).parent / "web"

# Поля реестра, доехавшие до формы регистрации по GAP-001/GAP-003. Без них
# стенд за TLS и адрес Redis настраивались только правкой projects.json руками
# (и, соответственно, перезапуском агента).
_NEW_REGISTER_FIELDS = ("stand_scheme", "verify_tls", "redis_host", "redis_port", "logs_dir")


def _app_js() -> str:
    return (WEB_DIR / "app.js").read_text(encoding="utf-8")


def _client_register_field_names() -> list[str]:
    """
    Имена из ``app.js::_REGISTER_FIELD_NAMES`` — читаем исходник статически
    (тот же приём, что в tests/test_hub_pwa_and_compact.py для style.css:
    JS-движка в тестах нет, а рассинхрон списков ловить надо).
    """
    match = re.search(r"const _REGISTER_FIELD_NAMES = \[(.*?)\];", _app_js(), re.S)
    assert match, "в app.js не найден список _REGISTER_FIELD_NAMES"
    return re.findall(r'"([^"]+)"', match.group(1))


def _collect_register_payload_source() -> str:
    """Тело ``app.js::collectRegisterPayload`` — для регрессий по его логике."""
    match = re.search(
        r"function collectRegisterPayload\(form\) \{(.*?)\n  \}", _app_js(), re.S
    )
    assert match, "в app.js не найдена функция collectRegisterPayload"
    return match.group(1)


# --- успех: запись реально появляется в файле реестра ---


def test_register_minimal_local_stand_succeeds_and_persists(tmp_path):
    base_url, token, config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    payload = {
        "name": "new-stand",
        "transport": "local",
        "host_kind": "kestrel",
        "stand_dir": str(tmp_path / "new-stand"),
        "stand_host": "127.0.0.1",
        "stand_port": "5050",
        "db_type": "postgres",
        "db_host": "127.0.0.1",
        "db_port": "5432",
        "db_name": "new_stand_db",
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )

    assert status == 200
    assert body == {"ok": True, "name": "new-stand"}

    reloaded = Registry.load(registry_path)
    assert "new-stand" in reloaded
    stand = reloaded.get("new-stand")
    assert stand.stand_dir == str(tmp_path / "new-stand")
    assert stand.stand_port == 5050
    assert stand.db_name == "new_stand_db"
    # исходная запись "existing" не пострадала
    assert "existing" in reloaded


def test_register_docker_stand_with_all_conditional_fields(tmp_path):
    base_url, token, config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    payload = {
        "name": "docker-stand",
        "transport": "local",
        "host_kind": "docker",
        "stand_dir": str(tmp_path / "docker-stand"),
        "docker_container": "bpmsoft-docker-stand",
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )
    assert status == 200

    reloaded = Registry.load(registry_path)
    stand = reloaded.get("docker-stand")
    assert stand.host_kind.value == "docker"
    assert stand.docker_container == "bpmsoft-docker-stand"


def test_register_agent_stand_with_agent_fields(tmp_path):
    base_url, token, config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    payload = {
        "name": "remote-stand",
        "transport": "agent",
        "host_kind": "kestrel",
        "stand_dir": str(tmp_path / "remote-stand"),
        "agent_url": "https://remote-host:8765",
        "agent_secret_ref": "standkit:remote-stand:agent-token",
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )
    assert status == 200

    reloaded = Registry.load(registry_path)
    stand = reloaded.get("remote-stand")
    assert stand.transport.value == "agent"
    assert stand.agent_url == "https://remote-host:8765"
    assert stand.agent_secret_ref == "standkit:remote-stand:agent-token"


# --- 400: валидация ---


def test_register_missing_name_returns_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={"stand_dir": str(tmp_path / "x")},
    )
    assert status == 400
    assert "name" in body.get("fields", [])


def test_register_agent_transport_without_agent_url_returns_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "bad-agent-stand",
            "transport": "agent",
            "stand_dir": str(tmp_path / "bad-agent-stand"),
        },
    )
    assert status == 400
    assert "error" in body


def test_register_docker_host_kind_without_container_returns_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "bad-docker-stand",
            "host_kind": "docker",
            "stand_dir": str(tmp_path / "bad-docker-stand"),
        },
    )
    assert status == 400
    assert "error" in body


def test_register_invalid_transport_value_returns_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "bad-transport-stand",
            "transport": "teleport",
            "stand_dir": str(tmp_path / "bad-transport-stand"),
        },
    )
    assert status == 400
    assert "transport" in body.get("fields", [])


def test_register_non_numeric_port_returns_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "bad-port-stand",
            "stand_dir": str(tmp_path / "bad-port-stand"),
            "stand_port": "not-a-number",
        },
    )
    assert status == 400
    assert "stand_port" in body.get("fields", [])


def test_register_password_field_is_rejected_with_400(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "pwd-stand",
            "stand_dir": str(tmp_path / "pwd-stand"),
            "db_password": "hunter2",
        },
    )
    assert status == 400
    assert "db_password" in body.get("fields", [])


def test_register_password_field_never_reaches_registry(tmp_path):
    base_url, token, config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")
    _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "pwd-stand-2",
            "stand_dir": str(tmp_path / "pwd-stand-2"),
            "db_password": "hunter2",
        },
    )
    raw = registry_path.read_text(encoding="utf-8")
    assert "hunter2" not in raw
    assert "pwd-stand-2" not in raw


# --- 409: дубликат имени ---


def test_register_duplicate_name_returns_409_and_does_not_overwrite(tmp_path):
    base_url, token, config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={"name": "existing", "stand_dir": str(tmp_path / "some-other-dir")},
    )
    assert status == 409
    assert "error" in body

    reloaded = Registry.load(registry_path)
    stand = reloaded.get("existing")
    # исходный stand_dir не перезаписан
    assert stand.stand_dir == str(tmp_path / "existing")


# --- 401/403: CSRF / Origin ---


def test_register_without_token_is_unauthorized_or_forbidden(tmp_path):
    base_url, *_ = _start_hub(tmp_path, stand_name="existing")
    status, _, _ = _request(
        base_url,
        "/api/stand/register",
        method="POST",
        origin=base_url,
        body={"name": "no-token-stand", "stand_dir": str(tmp_path / "no-token-stand")},
    )
    assert status in (401, 403)


def test_register_with_cookie_only_no_header_is_forbidden(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, _, _ = _request(
        base_url,
        "/api/stand/register",
        cookie_token=token,
        method="POST",
        origin=base_url,
        body={"name": "cookie-only-stand", "stand_dir": str(tmp_path / "cookie-only-stand")},
    )
    assert status == 403


def test_register_with_wrong_origin_is_forbidden(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, _, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin="http://evil.example.com",
        body={"name": "evil-origin-stand", "stand_dir": str(tmp_path / "evil-origin-stand")},
    )
    assert status == 403


def test_register_with_wrong_token_is_forbidden(tmp_path):
    base_url, *_ = _start_hub(tmp_path, stand_name="existing")
    status, _, _ = _request(
        base_url,
        "/api/stand/register",
        token="wrong-token",
        method="POST",
        origin=base_url,
        body={"name": "wrong-token-stand", "stand_dir": str(tmp_path / "wrong-token-stand")},
    )
    assert status == 403


# --- согласованность формы, клиентского и серверного белых списков (GAP-001/GAP-003) ---


def test_new_registry_fields_are_in_both_client_and_server_field_lists():
    """
    Форма регистрации собирается по ДВУМ независимым белым спискам: что
    отправит клиент (``app.js::_REGISTER_FIELD_NAMES``) и что примет сервер
    (``server.py::_REGISTER_ALLOWED_FIELDS``). Именно рассинхрон этих списков и
    был причиной GAP-001: поля появились в модели, но ни в один список не
    попали, и стенд за TLS настраивался только правкой projects.json.
    """
    client = set(_client_register_field_names())
    for field in _NEW_REGISTER_FIELDS:
        assert field in client, f"{field} не собирается формой (app.js)"
        assert field in _REGISTER_ALLOWED_FIELDS, f"{field} не принимается сервером"


def test_client_register_field_names_are_a_subset_of_server_whitelist():
    """
    Всё, что клиент кладёт в тело запроса, сервер должен уметь принять — иначе
    поле молча выбрасывается и оператор считает, что значение сохранено.
    Исключение ровно одно: ``name`` — ключ записи реестра, сервер разбирает его
    отдельной веткой и в белом списке полей его нет.
    """
    client = set(_client_register_field_names())
    assert "name" in client
    assert "name" not in _REGISTER_ALLOWED_FIELDS
    unknown = client - {"name"} - set(_REGISTER_ALLOWED_FIELDS)
    assert not unknown, f"клиент шлёт поля, неизвестные серверу: {sorted(unknown)}"


def test_register_form_markup_has_controls_for_new_registry_fields():
    """Список в app.js бесполезен, если в разметке нет самих полей."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    form = html.split('<form id="register-form">', 1)[1].split("</form>", 1)[0]
    for field in _NEW_REGISTER_FIELDS:
        assert f'name="{field}"' in form, f"в форме регистрации нет поля {field}"

    # stand_scheme — именно select с двумя допустимыми значениями модели.
    assert re.search(r'<select name="stand_scheme">', form)
    for option in ('value="http"', 'value="https"'):
        assert option in form

    # verify_tls — чекбокс (булево поле), включённый по умолчанию, и живёт в
    # условном блоке: при stand_scheme=http флаг ничего не значит (GAP-001 п.3).
    assert re.search(r'<input type="checkbox" name="verify_tls" checked />', form)
    assert 'data-when-scheme="https"' in form


def test_collect_register_payload_has_dedicated_checkbox_branch():
    """
    Регрессия на GAP-001 п.2. У чекбокса ``input.value`` — это "on" независимо
    от состояния флажка, поэтому общая ветка «взять value, пустое пропустить»
    для него не годится: снятый verify_tls либо приехал бы как "on", либо
    исчез бы из тела и молча получил дефолт модели ``verify_tls=true``.
    JS-движка в тестах нет — проверяем наличие ветки по исходнику.
    """
    body = _collect_register_payload_source()
    assert 'input.type === "checkbox"' in body
    assert "input.checked" in body


def test_collect_register_payload_skips_hidden_conditional_blocks():
    """
    Скрытый условный блок не должен слать значения: при stand_scheme=http
    чекбокс verify_tls невидим, и его состояние не имеет смысла — на сервере
    должен остаться дефолт. Для текстовых полей это раньше выходило само собой
    (пустая строка отсекалась), для чекбокса — нет.
    """
    body = _collect_register_payload_source()
    # проверка вынесена в inHiddenRegisterBlock — она смотрит на ВСЕ
    # скрытые блоки-предки (вложенные локальные поля удалённого стенда).
    assert "inHiddenRegisterBlock(input)" in body
    helper = re.search(r"function inHiddenRegisterBlock\(input\) \{(.*?)\n  \}", _app_js(), re.S)
    assert helper, "в app.js не найдена inHiddenRegisterBlock"
    assert "register-conditional" in helper.group(1)
    assert "register-local" in helper.group(1)
    assert "el.hidden" in helper.group(1)


def test_register_tls_stand_with_redis_and_logs_dir_persists_new_fields(tmp_path):
    """
    Критерий приёмки GAP-001/GAP-003: стенд за TLS с self-signed и адресом
    Redis регистрируется ЦЕЛИКОМ из формы. Тело — ровно то, что соберёт
    collectRegisterPayload: порты строками (значения ``<input type="number">``),
    verify_tls — настоящий JSON-bool, а не строка "on"/"off".
    """
    base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    payload = {
        "name": "tls-stand",
        "transport": "local",
        "host_kind": "kestrel",
        "stand_dir": str(tmp_path / "tls-stand"),
        "logs_dir": str(tmp_path / "tls-stand" / "Logs"),
        "stand_scheme": "https",
        "verify_tls": False,
        "stand_host": "10.0.0.10",
        "stand_port": "5443",
        "redis_host": "10.0.0.11",
        "redis_port": "6379",
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )
    assert status == 200, body

    stand = Registry.load(registry_path).get("tls-stand")
    assert stand.stand_scheme == "https"
    assert stand.verify_tls is False
    assert stand.stand_port == 5443
    assert stand.redis_host == "10.0.0.11"
    # redis_port приводится к int так же, как stand_port/db_port, — иначе
    # строка уехала бы в реестр и падала уже внутри пробы (GAP-003).
    assert stand.redis_port == 6379
    assert stand.logs_dir == str(tmp_path / "tls-stand" / "Logs")


def test_register_half_configured_redis_pair_returns_400(tmp_path):
    """
    GAP-003 п.2: половина пары redis_host/redis_port — явная ошибка формы, а не
    молчаливый ``unknown`` в дашборде.
    """
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "half-redis-stand",
            "stand_dir": str(tmp_path / "half-redis-stand"),
            "redis_host": "10.0.0.11",
        },
    )
    assert status == 400
    assert "redis" in body.get("error", "").lower()


# --- доверие к сертификату агента в форме регистрации (GAP-008) ---

# Пара полей канала «хаб → агент». Их отсутствие в форме и было половиной
# GAP-008: оператор находил verify_tls, снимал его и не понимал, почему агент
# с самоподписанным сертификатом всё равно недоступен.
_AGENT_TRUST_FIELDS = ("agent_ca", "agent_verify_tls")


def test_agent_trust_fields_are_in_both_client_and_server_field_lists():
    client = set(_client_register_field_names())
    for field in _AGENT_TRUST_FIELDS:
        assert field in client, f"{field} не собирается формой (app.js)"
        assert field in _REGISTER_ALLOWED_FIELDS, f"{field} не принимается сервером"


def test_register_form_markup_has_agent_trust_controls_in_the_agent_block():
    """
    Поля должны лежать ИМЕННО в условном блоке транспорта agent: при
    transport=local они бессмысленны, а скрытый блок клиент не отправляет.
    """
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    form = html.split('<form id="register-form">', 1)[1].split("</form>", 1)[0]
    agent_block = form.split('data-when-transport="agent"', 1)[1].split("</div>", 1)[0]

    assert 'name="agent_ca"' in agent_block
    assert '<input type="checkbox" name="agent_verify_tls" checked />' in agent_block
    # Различие «проба стенда / канал до агента» проговорено прямо в форме —
    # именно на нём спотыкается оператор.
    assert "verify_tls" in agent_block


def test_register_agent_stand_with_trust_fields_persists(tmp_path):
    """
    Критерий приёмки GAP-008 со стороны формы: стенд за агентом с
    самоподписанным сертификатом регистрируется целиком из дашборда.
    """
    base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    ca_path = tmp_path / "agent.crt"
    payload = {
        "name": "trusted-agent-stand",
        "transport": "agent",
        "host_kind": "kestrel",
        "stand_dir": str(tmp_path / "trusted-agent-stand"),
        "agent_url": "https://remote-host:8765",
        "agent_secret_ref": "standkit:trusted-agent-stand:agent-token",
        "agent_ca": str(ca_path),
        "agent_verify_tls": True,
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )
    assert status == 200, body

    stand = Registry.load(registry_path).get("trusted-agent-stand")
    assert stand.agent_ca == str(ca_path)
    assert stand.agent_verify_tls is True
    # Доверие к агенту не имеет отношения к пробе стенда — её флаг остался дефолтным.
    assert stand.verify_tls is True


def test_register_agent_stand_with_verification_disabled_persists_false(tmp_path):
    """
    Снятый чекбокс приезжает настоящим JSON-bool и обязан сохраниться как
    false: молчаливый откат к дефолту true — это и есть «оператор думает, что
    выключил, а он нет».
    """
    base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

    payload = {
        "name": "insecure-agent-stand",
        "transport": "agent",
        "stand_dir": str(tmp_path / "insecure-agent-stand"),
        "agent_url": "https://remote-host:8765",
        "agent_verify_tls": False,
    }
    status, body, _ = _request(
        base_url, "/api/stand/register", token=token, method="POST", origin=base_url, body=payload
    )
    assert status == 200, body

    stand = Registry.load(registry_path).get("insecure-agent-stand")
    assert stand.agent_verify_tls is False


def test_register_rejects_non_boolean_agent_verify_tls(tmp_path):
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "bad-bool-stand",
            "transport": "agent",
            "stand_dir": str(tmp_path / "bad-bool-stand"),
            "agent_url": "https://remote-host:8765",
            "agent_verify_tls": "ага",
        },
    )
    assert status == 400
    assert "agent_verify_tls" in body.get("fields", [])


def test_register_rejects_agent_ca_over_plain_http(tmp_path):
    """
    Валидация модели доезжает до формы: agent_ca при agent_url на http:// не
    применится никогда, и молчать об этом нельзя.
    """
    base_url, token, *_ = _start_hub(tmp_path, stand_name="existing")
    status, body, _ = _request(
        base_url,
        "/api/stand/register",
        token=token,
        method="POST",
        origin=base_url,
        body={
            "name": "http-agent-stand",
            "transport": "agent",
            "stand_dir": str(tmp_path / "http-agent-stand"),
            "agent_url": "http://remote-host:8765",
            "agent_ca": str(tmp_path / "agent.crt"),
        },
    )
    assert status == 400
    assert "agent_ca" in body.get("error", "")



# --- удалённый (http) стенд в форме регистрации ---------------------


class TestGap1037HttpStandForm:
    """Адрес одной строкой, без локальных полей и без дефолта stand_port=5000."""

    def _register(self, tmp_path, payload, path="/api/stand/register"):
        base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")
        status, body, _ = _request(
            base_url, path, token=token, method="POST", origin=base_url, body=payload
        )
        return status, body, registry_path, (base_url, token)

    def test_http_stand_from_url_without_port_gets_port_by_scheme(self, tmp_path):
        status, body, registry_path, _ = self._register(tmp_path, {
            "name": "remote-http",
            "transport": "http",
            "stand_url": "https://crm.example.test/crm/",
            "admin_user": "Supervisor",
            "secret_ref_admin": "standkit:remote-http:admin",
            # локальные поля, если их всё-таки прислали, в запись не попадают
            "host_kind": "iis",
            "iis_site": "Site",
            "redis_host": "127.0.0.1",
            "redis_port": "6379",
            "db_access": False,
        })
        assert status == 200, body
        stand = Registry.load(registry_path).get("remote-http")
        assert stand.transport.value == "http"
        assert stand.extra["stand_url"] == "https://crm.example.test/crm"
        assert (stand.stand_scheme, stand.stand_host, stand.stand_port) == ("https", "crm.example.test", 0)
        assert stand.web_url() == "https://crm.example.test/crm"
        assert stand.stand_dir == "" and stand.host_kind.value == "kestrel" and stand.iis_site is None
        assert (stand.redis_host, stand.redis_port) == ("", 0)
        assert (stand.admin_user, stand.secret_ref_admin) == ("Supervisor", "standkit:remote-http:admin")

    def test_http_stand_explicit_port_in_url_is_kept(self, tmp_path):
        status, body, registry_path, _ = self._register(tmp_path, {
            "name": "remote-port", "transport": "http",
            "stand_url": "http://crm.example.test:8080", "admin_user": "Supervisor",
        })
        assert status == 200, body
        stand = Registry.load(registry_path).get("remote-port")
        assert (stand.stand_scheme, stand.stand_port) == ("http", 8080)

    def test_http_stand_without_url_and_port_does_not_get_5000(self, tmp_path):
        status, body, registry_path, _ = self._register(tmp_path, {
            "name": "remote-host-only", "transport": "http", "stand_host": "crm.example.test",
        })
        assert status == 200, body
        assert Registry.load(registry_path).get("remote-host-only").stand_port == 0

    def test_invalid_stand_url_returns_400(self, tmp_path):
        status, body, _registry_path, _ = self._register(tmp_path, {
            "name": "bad-url", "transport": "http", "stand_url": "ftp://crm.example.test",
        })
        assert status == 400
        assert "stand_url" in body["fields"]

    def test_invalid_secret_ref_admin_returns_400(self, tmp_path):
        status, body, _registry_path, _ = self._register(tmp_path, {
            "name": "bad-ref", "transport": "http", "stand_url": "https://crm.example.test",
            "secret_ref_admin": "bad ref with spaces",
        })
        assert status == 400
        assert "secret_ref_admin" in body["fields"]

    def test_update_local_to_http_clears_local_and_db_fields(self, tmp_path):
        base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")
        local = {
            "name": "moving", "transport": "local", "host_kind": "kestrel",
            "stand_dir": str(tmp_path / "moving"), "stand_port": "5000",
            "db_host": "db.example.test", "db_port": "5432", "db_name": "moving_db",
            "redis_host": "127.0.0.1", "redis_port": "6379",
        }
        status, body, _ = _request(base_url, "/api/stand/register", token=token,
                                   method="POST", origin=base_url, body=local)
        assert status == 200, body
        status, body, _ = _request(base_url, "/api/stand/update", token=token, method="POST",
                                   origin=base_url, body={
                                       "name": "moving", "transport": "http",
                                       "stand_url": "https://crm.example.test",
                                       "admin_user": "Supervisor", "db_access": False,
                                   })
        assert status == 200, body
        stand = Registry.load(registry_path).get("moving")
        assert stand.stand_dir == "" and stand.stand_port == 0
        assert (stand.redis_host, stand.redis_port) == ("", 0)
        assert (stand.db_host, stand.db_port, stand.db_name) == ("", 0, "")

    def test_update_http_keeps_db_when_access_is_on(self, tmp_path):
        base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")
        status, body, _ = _request(base_url, "/api/stand/register", token=token, method="POST",
                                   origin=base_url, body={
                                       "name": "with-db", "transport": "http",
                                       "stand_url": "https://crm.example.test",
                                       "db_host": "db.example.test", "db_port": "5432",
                                       "db_name": "crm", "db_access": True,
                                   })
        assert status == 200, body
        stand = Registry.load(registry_path).get("with-db")
        assert (stand.db_host, stand.db_port, stand.db_name) == ("db.example.test", 5432, "crm")

    def test_client_sends_url_and_admin_fields(self):
        names = _client_register_field_names()
        for field in ("stand_url", "admin_user", "secret_ref_admin"):
            assert field in names and field in _REGISTER_ALLOWED_FIELDS
        body = _collect_register_payload_source()
        assert "parseStandUrl(payload.stand_url)" in body
        assert "payload.db_access" in body

    def test_form_markup_hides_local_fields_for_http(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        assert 'name="stand_url"' in html and 'name="admin_user"' in html
        assert 'name="secret_ref_admin"' in html and 'name="has_db"' in html
        assert html.count('data-hide-when-transport="http server"') >= 3
        assert "data-db-block" in html
        js = _app_js()
        assert "data-hide-when-transport" in js and "[data-db-block]" in js


def test_gap1037_web_url_for_http_and_local_stands():
    from standkit.models import Stand, Transport

    remote = Stand(name="r", transport=Transport.HTTP, stand_host="crm.example.test",
                   stand_port=0, stand_scheme="https")
    assert remote.web_url() == "https://crm.example.test"
    remote.extra["stand_url"] = "https://crm.example.test:8443/crm/"
    assert remote.web_url() == "https://crm.example.test:8443/crm"
    local = Stand(name="l", stand_dir="C:/x", stand_port=5000)
    assert local.web_url() == "http://127.0.0.1:5000"
    local.stand_port = 0
    assert local.web_url() is None



def test_gap1037_parse_stand_url_in_browser_js(tmp_path):
    """parseStandUrl: адрес из браузера как есть → схема/хост/порт (0 = по схеме)."""
    import shutil
    import subprocess

    from tests.test_gap604_updates_badge import _extract_function

    node = shutil.which("node")
    if node is None:
        import pytest
        pytest.skip("node недоступен в этой среде")
    fn = _extract_function(_app_js(), "parseStandUrl")
    cases = ["https://crm.example.test/", "crm.example.test:8443/crm/",
             "http://crm.example.test:8080", "ftp://x", ""]
    script = fn + "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(parseStandUrl)));"
    path = tmp_path / "gap1037_url.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    r = json.loads(proc.stdout)
    assert (r[0]["url"], r[0]["port"], r[0]["effectivePort"]) == ("https://crm.example.test", 0, 443)
    assert (r[1]["url"], r[1]["scheme"], r[1]["port"]) == ("https://crm.example.test:8443/crm", "https", 8443)
    assert (r[2]["scheme"], r[2]["port"]) == ("http", 8080)
    assert r[3]["ok"] is False and r[4]["ok"] is False


class TestGap1463PublicUrl:
    """Публичный адрес маршрута этажа пользователя (public_url) в форме стенда,
    проба ``GET <адрес>/healthz`` при сохранении -- предупреждение, а не отказ."""

    _HTTP = {"name": "pub", "transport": "http", "stand_url": "https://crm.example.test",
             "admin_user": "Supervisor"}

    def _post(self, hub, path, payload):
        base_url, token = hub
        return _request(base_url, path, token=token, method="POST", origin=base_url,
                        body=payload)[:2]

    def _hub(self, tmp_path):
        base_url, token, _config_path, registry_path, _ = _start_hub(tmp_path, stand_name="existing")
        return (base_url, token), registry_path

    def test_reachable_address_saved_and_checked(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(server_module, "_probe_public_url",
                            lambda url, timeout=3.0: (seen.append(url) or True, "HTTP 200"))
        hub, registry_path = self._hub(tmp_path)
        status, body = self._post(hub, "/api/stand/register",
                                  dict(self._HTTP, public_url="https://bpmkit.example.test/u/pub/"))
        assert status == 200, body
        assert body["public_url_check"]["ok"] is True
        assert "warnings" not in body
        assert seen == ["https://bpmkit.example.test/u/pub"]
        stand = Registry.load(registry_path).get("pub")
        assert stand.extra["public_url"] == "https://bpmkit.example.test/u/pub"

    def test_unreachable_address_is_warning_not_refusal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server_module, "_probe_public_url",
                            lambda url, timeout=3.0: (False, "HTTP 503"))
        hub, registry_path = self._hub(tmp_path)
        status, body = self._post(hub, "/api/stand/register",
                                  dict(self._HTTP, public_url="https://bpmkit.example.test/u/pub"))
        assert status == 200, body
        assert body["public_url_check"]["ok"] is False
        assert body["warnings"] and "HTTP 503" in body["warnings"][0]
        assert Registry.load(registry_path).get("pub").extra["public_url"]

    def test_invalid_address_is_400(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server_module, "_probe_public_url",
                            lambda url, timeout=3.0: (True, "HTTP 200"))
        hub, _registry_path = self._hub(tmp_path)
        status, body = self._post(hub, "/api/stand/register",
                                  dict(self._HTTP, public_url="ftp://bpmkit.example.test"))
        assert status == 400
        assert "public_url" in body["fields"]

    def test_config_returns_and_empty_update_clears(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server_module, "_probe_public_url",
                            lambda url, timeout=3.0: (True, "HTTP 200"))
        hub, registry_path = self._hub(tmp_path)
        status, body = self._post(hub, "/api/stand/register",
                                  dict(self._HTTP, public_url="https://bpmkit.example.test/u/pub"))
        assert status == 200, body
        base_url, token = hub
        status, cfg, _ = _request(base_url, "/api/stand/pub/config", token=token)
        assert status == 200, cfg
        assert cfg["config"]["public_url"] == "https://bpmkit.example.test/u/pub"
        status, body = self._post(hub, "/api/stand/update", dict(self._HTTP, public_url=""))
        assert status == 200, body
        assert "public_url_check" not in body
        assert "public_url" not in Registry.load(registry_path).get("pub").extra

    def test_probe_hits_healthz(self):
        import http.server
        import threading

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200 if self.path.endswith("/healthz") and
                                   self.path.startswith("/u/ok") else 404)
                self.end_headers()

            def log_message(self, *a):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            base = "http://127.0.0.1:{}".format(httpd.server_address[1])
            assert server_module._probe_public_url(base + "/u/ok/") == (True, "HTTP 200")
            ok, detail = server_module._probe_public_url(base + "/u/missing")
            assert (ok, detail) == (False, "HTTP 404")
        finally:
            httpd.shutdown()
        ok, _detail = server_module._probe_public_url("http://127.0.0.1:1", timeout=0.5)
        assert ok is False

    def test_form_has_field_and_empty_hint(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        assert 'name="public_url"' in html
        assert 'id="register-public-url-empty-hint"' in html
        assert "public_url" in _client_register_field_names()
        assert "public_url" in _REGISTER_ALLOWED_FIELDS


_REF = DEFAULT_REMOTE_TOKEN_REF.split(":", 1)[0] + ":srv:server"


class TestServerStandForm:
    """Регистрация «BPMkit Server» формой диспетчера."""

    _FORM = {
        "name": "srv",
        "transport": "server",
        "server_url": "https://bpmkit.example.test/dev/mcp",
        "server_stand": "crm-test",
    }
    _RECORD = {
        "transport": "server",
        "server_url": "https://bpmkit.example.test",
        "server_stand": "crm-test",
        "server_secret_ref": _REF,
    }

    def _hub(self, tmp_path):
        base_url, token, _config, registry_path, _ = _start_hub(tmp_path, stand_name="existing")

        def post(path, payload):
            return _request(base_url, path, token=token, method="POST", origin=base_url,
                            body=payload)[:2]

        return post, registry_path

    @staticmethod
    def _record(registry_path, name="srv"):
        return json.loads(registry_path.read_text(encoding="utf-8"))["projects"][name]

    def test_register_edit_and_neighbour_save_keep_server_record_intact(self, tmp_path):
        post, registry_path = self._hub(tmp_path)
        # локальные поля, если их всё-таки прислали, в запись не попадают
        status, body = post("/api/stand/register", dict(
            self._FORM, stand_dir="D:/x", secret_ref_db="standkit:srv:db", db_name="x",
            admin_user="Supervisor", redis_port="6379"))
        assert status == 200, body
        assert self._record(registry_path) == self._RECORD
        status, body = post("/api/stand/update", dict(self._FORM, description="Тест"))
        assert status == 200, body
        assert self._record(registry_path) == dict(self._RECORD, description="Тест")
        status, body = post("/api/stand/register",
                            {"name": "other", "transport": "local", "stand_dir": "D:/y"})
        assert status == 200, body
        assert self._record(registry_path) == dict(self._RECORD, description="Тест")

    def test_bad_server_fields_and_token_in_body_are_refused(self, tmp_path):
        post, registry_path = self._hub(tmp_path)
        for bad in ({"server_url": "http://bpmkit.example.test"},
                    {"server_stand": ""},
                    {"server_secret_ref": "bpk_d_VALUE"},
                    {"server_token": "bpk_d_VALUE"}):
            status, body = post("/api/stand/register", dict(self._FORM, **bad))
            assert status == 400, bad
            assert "bpk_d_VALUE" not in json.dumps(body, ensure_ascii=False)
        assert "srv" not in Registry.load(registry_path).names()

    def test_impossible_actions_refuse_and_token_goes_to_bpmkit_store(self, tmp_path, monkeypatch):
        stored, flushed = [], []
        monkeypatch.setattr(server_module.RemoteModeController, "set_token",
                            lambda self, value: (stored.append(
                                (self.config.remote_token_ref, value)) or True, "ok"))
        monkeypatch.setattr(server_module, "set_secret",
                            lambda *a: pytest.fail("токен сервера мимо хранилища BPMkit"))
        monkeypatch.setattr(server_module.redis_min, "flush_db", lambda *a: flushed.append(a))
        post, registry_path = self._hub(tmp_path)
        assert post("/api/stand/register", self._FORM)[0] == 200
        status, body = post(f"/api/secret/{quote(_REF, safe='')}", {"value": "bpk_d_VALUE"})
        assert status == 200, body
        assert stored == [(_REF, "bpk_d_VALUE")]
        assert "bpk_d_VALUE" not in registry_path.read_text(encoding="utf-8")
        for action in ("start", "stop", "restart", "redis-clear"):
            status, body = post(f"/api/stand/srv/{action}", {})
            assert status == 400 and "BPMkit Server" in body["error"], (action, body)
        assert flushed == []

    def test_form_has_server_type_and_protected_token_input(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        assert '<option value="server">' in html
        assert 'type="password" name="server_token"' in html
        names = _client_register_field_names()
        for field in ("server_url", "server_stand", "server_secret_ref"):
            assert f'name="{field}"' in html
            assert field in names and field in _REGISTER_ALLOWED_FIELDS
        assert "server_token" not in names


# --- «Изменить»: форма дожидается проверки секрета пароля БД ---

_PW_FLAG_HARNESS = r"""
const els = {};
function el() { return {value: "", checked: false, hidden: false, textContent: "", type: "", dataset: {},
  readOnly: false, disabled: false}; }
const pwBox = el(), fields = {db_password_from_config: pwBox};
const form = {reset() { Object.values(fields).forEach((f) => { f.value = ""; f.checked = false; }); },
  elements: {namedItem: (n) => fields[n] || (fields[n] = el())}};
const document = {getElementById: (id) => id === "register-form" ? form : (els[id] || (els[id] = el())),
  querySelectorAll: () => []};
const setEngineField = () => {}, updateRegisterConditionalFields = () => {}, showRegisterFormError = () => {};
const syncDbPortDefault = () => {}, showActionStatus = () => {}, describeApiError = String;
let replies = [], calls = 0;
const apiGet = async () => { calls++; const s = replies.length > 1 ? replies.shift() : replies[0];
  return {config: {}, db_secret_state: s, has_db_secret: s === "present"}; };
const sleep = () => new Promise((r) => setTimeout(r, 40));
const probe = () => applyProbeToForm(form, {db: {password_in_config: true}});
"""


def _run_pw_flag_js(tmp_path, scenario: str):
    import shutil
    import subprocess

    import pytest

    from tests.test_gap604_updates_badge import _extract_function

    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен в этой среде")
    js = _app_js()
    consts = "\n".join(re.findall(r"^  const (?:registerState|DB_SECRET_RECHECK_\w+) = .*$", js, re.M))
    consts = re.sub(r"(DB_SECRET_RECHECK_MS) = \d+", r"\1 = 1", consts)
    names = ("setRegisterMode", "resetRegisterAuxUi", "setFormValue", "openEditModal",
             "dbSecretState", "applyDbSecretState", "recheckDbSecret", "closeRegisterModal",
             "applyProbeToForm")
    script = "\n".join([_PW_FLAG_HARNESS, consts, *(_extract_function(js, n) for n in names),
                        "(async () => {", scenario, "})();"])
    path = tmp_path / "pw_flag.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_edit_form_sets_password_flag_after_secret_check(tmp_path):
    """«checking» перечитывается, флажок ставится по правилу регистрации."""
    r = _run_pw_flag_js(tmp_path, """
  const run = async (states, opts = {}) => {
    replies = states.slice(); await openEditModal("a");
    if (!opts.late) probe();
    if (opts.click !== undefined) { pwBox.checked = opts.click; registerState.dbPwTouched = true; }
    await sleep();
    if (opts.late) probe();
    return pwBox.checked;
  };
  console.log(JSON.stringify({
    absent: await run(["checking", "checking", "absent"]),
    absentProbeLate: await run(["checking", "absent"], {late: true}),
    present: await run(["checking", "present"]),
    unknown: await run(["checking", "unknown"]),
    atOnce: await run(["absent"]),
    clickedOff: await run(["checking", "absent"], {click: false}),
    clickedOn: await run(["checking", "present"], {click: true}),
  }));""")
    assert r == {"absent": True, "absentProbeLate": True, "present": False, "unknown": False,
                 "atOnce": True, "clickedOff": False, "clickedOn": True}


def test_secret_recheck_stops_and_is_bounded(tmp_path):
    """опрос кончается с закрытием формы, открытием другой и по пределу."""
    r = _run_pw_flag_js(tmp_path, """
  replies = ["checking"]; await openEditModal("a"); closeRegisterModal();
  let before = calls; await sleep();
  const afterClose = calls - before;
  await openEditModal("a");
  replies = ["present"]; await openEditModal("b"); probe();
  replies = ["absent"]; before = calls; await sleep();
  const stale = [calls - before, pwBox.checked];
  replies = ["checking"]; before = calls; await openEditModal("c");
  await new Promise((r) => setTimeout(r, 1500));
  console.log(JSON.stringify({afterClose, stale, bounded: calls - before - 1,
    limit: DB_SECRET_RECHECK_LIMIT}));""")
    assert r["afterClose"] == 0 and r["stale"] == [0, False]
    assert r["bounded"] == r["limit"]

    assert 'addEventListener("change", () => { registerState.dbPwTouched = true; })' in _app_js()
