"""
Секреты стендов в диспетчере, рядом с которым стоит BPMkit: одно хранилище на двоих.

Диспетчер из установщика (``BPMkit-hub.exe``) собран без ``keyring`` и сам пароль сохранить не
может, а pip-версия писала его в своё хранилище (служба ``standkit``), которого не видит агент
BPMkit: пароль приходилось вводить дважды. Поэтому, если диспетчер -- exe либо на машине есть
``BPMkit.exe``, запись, удаление, проверку наличия и перенос выполняет CLI BPMkit::

    BPMkit.exe setup secrets set <ref> --from-env <ПЕРЕМЕННАЯ> --force
    BPMkit.exe setup secrets has <ref>
    BPMkit.exe setup secrets delete <ref> --json
    BPMkit.exe setup secrets migrate <standkit:...> --to <ref>

Значение уходит ТОЛЬКО переменной окружения дочернего процесса: не argv, не журнал, не ответ API.
Назад значение не читается: диспетчеру достаточно факта наличия.

Без BPMkit (свободная pip-версия) модуль не действует: работает ``standkit.secrets``. Токены
агента standkit (``token_ref``, ``agent_secret_ref``) сюда не относятся: их читает не BPMkit.
"""
from __future__ import annotations

import ntpath
import os
import sys
import threading
from dataclasses import replace
from typing import Optional

from standkit.secrets import SecretError, has_secret as _local_has_secret
from standkit_hub import installed_exe, license_api, remote_mode, self_version
from standkit_hub.config import DEFAULT_REMOTE_TOKEN_REF, HubConfig

__all__ = ["LEGACY_PREFIX", "REF_PREFIX", "VALUE_ENV_VAR", "SecretBridge", "is_legacy",
           "resolve_cli", "stand_ref"]

#: Пространство имён секретов BPMkit -- то же, что предлагает его ``stand_register``.
REF_PREFIX = DEFAULT_REMOTE_TOKEN_REF.split(":", 1)[0] + ":"
#: Прежние ссылки диспетчера: значение лежит в хранилище standkit.
LEGACY_PREFIX = "standkit:"
#: Переменная дочернего процесса, в которой уходит значение.
VALUE_ENV_VAR = "BPMKIT_HUB_SECRET_VALUE"

_CLI_EXE = "BPMkit.exe"
#: Записи -- по одной: у файлового бэкенда BPMkit общий файл.
_WRITE_LOCK = threading.Lock()


def is_legacy(ref: Optional[str]) -> bool:
    return str(ref or "").startswith(LEGACY_PREFIX)


def stand_ref(ref: Optional[str], name: str, kind: str) -> str:
    """Ссылка на секрет стенда в хранилище BPMkit: заданная человеком, а пустая или прежняя
    ``standkit:*`` -- в пространстве имён BPMkit. ``kind`` -- ``db`` | ``admin``."""
    ref = str(ref or "").strip()
    if not ref:
        return f"{REF_PREFIX}{name}:{kind}"
    return REF_PREFIX + ref[len(LEGACY_PREFIX):] if is_legacy(ref) else ref


def _is_exe(argv: Optional[list]) -> bool:
    return bool(argv) and len(argv) == 1 and ntpath.basename(argv[0]).lower() in ("bpmkit.exe", "bpmkit")


def resolve_cli(config: HubConfig) -> Optional[list]:
    """Команда CLI BPMkit для хранилища секретов либо ``None``.

    exe-диспетчер берёт тот же путь, что экран лицензии, а если его нет -- ``server\\BPMkit.exe``
    рядом с собой. pip-версия переходит на хранилище BPMkit, только когда на машине есть
    собранный ``BPMkit.exe`` (рядом, в настройках или поставленный установщиком)."""
    found = license_api.find_cli(config.companion)
    frozen = self_version.is_frozen()
    if found and (frozen or _is_exe(found)):
        return found
    roots = [os.path.dirname(os.path.abspath(sys.executable))] if frozen else []
    for base in roots + installed_exe.install_dirs():
        path = os.path.join(base, "server", _CLI_EXE)
        if os.path.isfile(path):
            return [path]
    return None


class _StateProbe(remote_mode.RemoteModeController):
    """Проверка наличия: кэш, один фоновый процесс и короткое ожидание -- как у токена
    удалённого режима, но командой ``secrets has``."""

    def _status_tail(self, ref: str) -> list:
        return ["setup", "secrets", "has", ref]


class SecretBridge:
    """Хранилище секретов BPMkit глазами диспетчера. Отказ записи -- ``SecretError``."""

    def __init__(self, config: HubConfig):
        self._config = config
        self.cli = resolve_cli(config)

    @property
    def active(self) -> bool:
        """Секреты стендов хранит BPMkit (exe-диспетчер -- всегда, даже если CLI не найден:
        своего хранилища у него нет)."""
        return self.cli is not None or self_version.is_frozen()

    def state(self, ref: str) -> str:
        """``present`` | ``absent`` | ``checking`` | ``unknown`` (см. ``remote_mode``)."""
        if is_legacy(ref) and _local_has_secret(ref):
            return remote_mode.TOKEN_PRESENT
        if self.cli is None:
            return remote_mode.TOKEN_UNKNOWN
        probe = _StateProbe(replace(self._config, remote_token_ref=ref),
                            cli_resolver=lambda: self.cli)
        return probe.token_state()

    def set(self, ref: str, value: str) -> None:
        # --force: замена -- явное действие человека (кнопка или флажок формы)
        self._write(ref, ["set", ref, "--from-env", VALUE_ENV_VAR, "--force"],
                    env={VALUE_ENV_VAR: value}, failure="Секрет не сохранён",
                    after=remote_mode.TOKEN_PRESENT)

    def delete(self, ref: str) -> None:
        self._write(ref, ["delete", ref, "--json"], failure="Секрет не удалён",
                    after=remote_mode.TOKEN_ABSENT)

    def migrate(self, ref: str) -> tuple:
        """Перенести секрет прежней ссылки: ``(новая ссылка, перенесён ли)``. Под новой ссылкой
        секрет уже есть (его задали агенту раньше) -- не затираем: ``(ссылка, False)``."""
        target = stand_ref(ref, "", "")
        payload = self._write(target, ["migrate", ref, "--to", target], accept_existing=True,
                              failure="Секрет не перенесён", after=remote_mode.TOKEN_PRESENT)
        return target, bool(payload.get("ok"))

    def _write(self, ref: str, tail: list, *, failure: str, after: str,
               env: Optional[dict] = None, accept_existing: bool = False) -> dict:
        if self.cli is None:
            raise SecretError(self._no_cli_text(ref, failure))
        with _WRITE_LOCK:
            rc, out, err = remote_mode.default_cli_runner(
                list(self.cli) + ["setup", "secrets"] + tail, env,
                remote_mode.WRITE_CLI_TIMEOUT_S)
        payload = license_api._parse_json(out) or {}
        done = rc == 0 or (accept_existing and payload.get("exists") is True)
        remote_mode.remember_token_state(self.cli, ref, after if done else None)
        if done:
            return payload
        if rc == 2 and not payload:
            raise SecretError(f"{failure}: установленный BPMkit не знает этой команды — обновите BPMkit.")
        raise SecretError(f"{failure}: {remote_mode._cli_error_text(out, err)}")

    @staticmethod
    def _no_cli_text(ref: str, failure: str) -> str:
        folder = os.path.dirname(os.path.abspath(sys.executable))
        exe = os.path.join(folder, "server", _CLI_EXE)
        return (f"{failure}: не найден BPMkit.exe (Настройки → Основные → «CLI BPMkit»). "
                f"Задайте его командой в терминале: \"{exe}\" setup secrets set {ref}")
