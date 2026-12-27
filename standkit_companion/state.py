# -*- coding: utf-8 -*-
"""Состояние канала на диске — единственный источник правды о том, что уже применено.

Файл: `<bpmkit_config_dir>/companion-state.json` (на Windows — `%APPDATA%\\BPMkit\\`),
рядом с `standkit-hub.json`. Пишется атомарно (`fsutil.atomic_write_text`): состояние
переживает падение процесса и обрыв питания в середине записи — иначе битый JSON молча
сбросил бы курсор синхронизации и клиент перекачал бы базу паттернов с нуля.

Ключевое проектное решение: **индекс паттернов — проекция состояния, а не наоборот.**
`patterns.applied` хранит МЕТАДАННЫЕ межрелизных паттернов (без тел — тела выдаются
онлайн), а `dev/patterns_updates_index.json` рендерится из них целиком на каждое
применение. Полная перерисовка из состояния корректна по построению: отзыв (tombstone) —
это удаление записи и перерисовка.

Курсор синхронизации — ПАРА `(since, since_id)`. Хранить только время нельзя: строки с
одинаковой меткой на границе страницы теряются молча, сервер защищён именно парой
(`BPMkit-backend/app/routers/content.py`), и клиент обязан эту защиту не сломать.

Состояние НИКОГДА не содержит лицензионный конверт, токены и пути к секретам — только
результаты и метки времени. Конверт живёт в secretstore MCP и запрашивается на каждый тик.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any, Optional

from standkit.registry import bpmkit_config_dir

from . import fsutil
from .mcp_runtime import runtime_summary
from .patterns import compare_versions

__all__ = ["STATE_FILE_NAME", "SHARED_KEYS", "CompanionState", "state_path", "utc_now_iso"]

STATE_FILE_NAME = "companion-state.json"

_SCHEMA_VERSION = 1

# Сколько применённых версий бинаря помним для отката. 2 — минимум, при котором откат
# вообще имеет смысл (текущая + предыдущая); держим 3, чтобы пережить один неудачный
# промежуточный релиз.
RELEASE_HISTORY_KEEP = 3

#: Ключи, которые пишут НЕСКОЛЬКО процессов: диспетчер (долгоживущий, держит состояние в
#: памяти) и CLI BPMkit, запущенный задачей Планировщика (автообновление, ручные
#: команды `apply-update`/`rollback`). Каждый пишет сразу на диск, поэтому для этих ключей
#: запись — слияние с диском, а не «моя память поверх всего» (см. `CompanionState.save`):
#: иначе диспетчер, сохраняя что-то своё, затёр бы старой копией плохую версию, запуск
#: установщика или установленную версию, только что записанные CLI.
SHARED_KEYS = {
    "releases": ("auto", "bad_versions", "last_auto_event", "auto_failures",
                 "last_auto_decision", "current", "restart_required", "staged",
                 "history", "installer_staged", "installer_launched", "installer_ticket", "auto_repair"),
}

_MISSING = object()


def _auto_install_verified(record) -> bool:
    """Поставка последней автоустановки сверена с диском. Запись без поля `verified_at`
    (сделана прежней версией канала) и путь «только exe» считаются сверенными."""
    if not isinstance(record, dict):
        return False
    if record.get("via") != "installer" or "verified_at" not in record:
        return True
    return bool(record.get("verified_at"))


def utc_now_iso() -> str:
    """UTC-метка секундной точности с `Z` — та же форма, что у сайдкара подписи
    (`signed_at`) и у бэкенда. Локальные зоны в состоянии не появляются никогда."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def state_path(config_dir: Optional[Path] = None) -> Path:
    """Путь файла состояния. `config_dir` переопределяется только в тестах."""
    base = Path(config_dir) if config_dir else bpmkit_config_dir()
    return Path(base) / STATE_FILE_NAME


def _default_state() -> dict:
    return {
        "schema_version": _SCHEMA_VERSION,
        "patterns": {
            "since": None,
            "since_id": None,
            "seeded": False,
            "root": "",
            # размер поставочной базы, посчитанный при seed (см.
            # `patterns.seed_override_root`/`patterns._count_shipped_patterns`). `None` —
            # размер ещё не считался ЧЕСТНО (не «база пуста»).
            "shipped_count": None,
            "last_run_at": None,
            "last_status": "never",
            "last_detail": "",
            "last_bundle_sha256": "",
            "applied": [],
            # признак «последний проход канала реально что-то поменял в индексе».
            "had_new_last_run": False,
            # счётчик библиотеки на сервере для окна «Обновления»
            # (`patterns.fetch_stats`/`stats_from_error`): `None` — ещё не запрашивался.
            "server": None,
            # сверка индекса паттернов клиента с сервером (`patterns.reconcile_index`):
            # status/detail/local_sha/server_sha/last_check_at/last_fetch_at. `None` —
            # сверки ещё не было.
            "index_sync": None,
        },
        "releases": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "known_latest": None,
            "etag": None,
            "partial": None,
            "staged": None,
            "current": None,
            "restart_required": False,
            "history": [],
            # что реально работает СЕЙЧАС (маркер `mcp_runtime.json`), отдельно
            # от того, что канал СЧИТАЕТ установленным (`current`) — до перезапуска это два
            # разных факта. `None` — маркера ни разу не было видно.
            "running_version": None,
            "running_started_at": None,
            # состав обновления и известные проблемы (`GET /v1/version/latest`),
            # попутный запрос при проверке релиза — см. `releases._update_release_notes`.
            "release_notes_version": None,
            "release_notes": [],
            "known_issues": [],
            # издатель объявил, что версия `release_notes_version` ставится
            # ТОЛЬКО установщиком (`requires_installer` в `GET /v1/version/latest`,
            # булево, СИММЕТРИЧНО остальным полям попутного запроса выше). `False` —
            # значение по умолчанию и единственно верная трактовка отсутствия поля,
            # отсутствия записи для `latest` и мусора в поле (обратная совместимость
            # со старым бэкендом — см. докстринг `releases._update_release_notes`).
            "requires_installer": False,
            # раскатка версии `rollout_version` (поле `rollout` того же попутного
            # запроса): `{"paused": bool, "published_at": str|None, "stable_after":
            # str|None}`. `None` — в последней проверке узнать не удалось (запрос не
            # прошёл); автоматическая установка в этом случае ждёт, а не угадывает.
            "rollout": None,
            "rollout_version": None,
            # Автоматическое обновление (`autoupdate.py`). `auto` — последняя
            # установка без человека, ждущая подтверждения рабочего старта новой
            # версии; `bad_versions` — версии, которые автоматика больше не ставит
            # (не дошли до рабочего старта и откачены); `last_auto_event` — последнее
            # событие для показа человеку («обновлено с A до B», «откат»);
            # `auto_failures` — счётчик неудачных автоматических запусков установщика
            # по версиям.
            "auto": None,
            "bad_versions": [],
            "last_auto_event": None,
            "auto_failures": {},
            # последний исход автоматики (`{decision, reason, version, trigger, at}`).
            "last_auto_decision": None,
            # смешанная поставка после автоустановки (`{version, problems, detail, at}`):
            # следующий проход ставит эту версию заново (`autoupdate.reconcile_pending`).
            "auto_repair": None,
        },
        # узкий поток кукбука. Отдельная секция, а не поле внутри
        # `releases`, — по той же причине, по которой отдельный модуль
        # `cookbook.py`: у документа свой жизненный цикл, и он не должен ни
        # занимать слот `staged` бинаря, ни участвовать в откате релизов.
        "cookbook": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "known_latest": None,
            "last_sync_at": None,
            "installed": None,
        },
        # Обратный проход канала: единственный поток,
        # который не ПРИНИМАЕТ, а ОТДАЁТ. Свой слот по той же причине, что у
        # кукбука: у него свой исход («офлайн» здесь — норма, а не ошибка) и
        # своя строка в UI; мешать его в `patterns` значило бы объявлять
        # неудачей синхронизацию паттернов из-за того, что очередь не уехала.
        "candidates": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "last_sync_at": None,
            "last_sent": None,
            "last_remaining": None,
        },
        "revocations": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "etag": None,
            "revoked_ids": [],
        },
        # узкий поток самообновления диспетчера (kind=hub). Своя
        # секция, а не поле `releases` — предмет другой (бинарь диспетчера,
        # не бинарь MCP), свой стейджинг, свой цикл "подготовлено/запущено".
        "hub": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "known_latest": None,
            # "exe" — самообновляемая сборка (frozen), "pip" — pip-установка
            # (канал только показывает команду), None — режим ещё не
            # определялся (до первой проверки).
            "mode": None,
            "staged": None,
            "partial": None,
            "self_update_launched": None,
            # билет вкладки на чтение исхода самообновления (хранится только SHA-256)
            "self_update_ticket": None,
        },
        # узкий поток скиллов/плагина (kind=skills). Установленная
        # версия — не тут, а в маркере `%APPDATA%\\BPMkit\\skills\\installed.json`
        # (источник правды делят все процессы, включая CLI); здесь — только
        # то, что канал сам скачал/применил в ЭТОМ пробуждении.
        "skills": {
            "last_check_at": None,
            "last_status": "never",
            "last_detail": "",
            "known_latest": None,
            "staged": None,
            "partial": None,
            "installed": None,
        },
    }


def _latest_pattern_version(applied: list) -> Optional[str]:
    """Самая свежая версия среди применённых паттернов (`None`, если её не с чем сравнивать).

    Сравнение — той же функцией, что и у самого цикла паттернов (`patterns.compare_versions`,
    та же семантика "major.minor.patch", что и у версий MCP). Импорт отложен внутрь функции:
    `state.py` не тянет `patterns.py` на уровне модуля намеренно (симметрично тому, как
    `runner.py` откладывает импорт `standkit_hub.config` — держим границы модулей узкими).
    """
    from . import patterns as _patterns

    best: Optional[str] = None
    for rec in applied or []:
        if not isinstance(rec, dict):
            continue
        value = str(rec.get("version") or "").strip()
        if not value:
            continue
        if best is None or _patterns.compare_versions(value, best) > 0:
            best = value
    return best


def index_sync_summary(raw: Any) -> dict:
    """Статус сверки индекса паттернов для UI. Пустой блок — `never` (ещё не сверялись)."""
    from . import patterns as _patterns

    block = dict(raw) if isinstance(raw, dict) else {}
    status = str(block.get("status") or "never")
    block["status"] = status
    block["title"] = _patterns.INDEX_STATUS_TITLES.get(status, status)
    return block


def _rollout_summary(rel: dict) -> Optional[dict]:
    """Раскатка версии `rollout_version` для UI: `None` — не известна."""
    rollout = rel.get("rollout")
    if not isinstance(rollout, dict):
        return None
    return {
        "version": rel.get("rollout_version"),
        "paused": rollout.get("paused") is True,
        "published_at": rollout.get("published_at"),
        "stable_after": rollout.get("stable_after"),
    }


def _server_stats(raw: Any, index_raw: Any = None) -> dict:
    """Счётчик библиотеки на сервере + строка окна + статус сверки индекса (`index`).
    Пустой/битый блок — «ещё проверяем»."""
    from . import patterns as _patterns

    block = dict(raw) if isinstance(raw, dict) else {}
    block["line"] = _patterns.stats_line(block)
    block["index"] = index_sync_summary(index_raw)
    return block


class CompanionState:
    """Обёртка над файлом состояния. Не потокобезопасна сама по себе — сериализуется
    планировщиком (`runner.py`), у которого ровно один рабочий поток."""

    def __init__(self, path: Path, data: Optional[dict] = None) -> None:
        self.path = Path(path)
        self.data = data if data is not None else _default_state()
        # Значения общих ключей (`SHARED_KEYS`) на момент последнего чтения/записи: по
        # ним `save` отличает «этот процесс изменил ключ» от «ключ изменил другой».
        self._baseline = self._shared_snapshot()

    # -- загрузка/сохранение -----------------------------------------------------------
    @classmethod
    def load(cls, path: Optional[Path] = None) -> "CompanionState":
        """Битый/отсутствующий файл — НЕ исключение: канал обязан подняться и на пустом
        состоянии (максимум — перекачает паттерны заново). Ровно та же best-effort
        семантика, что у `HubConfig.load`."""
        p = Path(path) if path else state_path()
        try:
            raw = p.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("корень состояния — не объект")
        except (OSError, ValueError):
            return cls(p)
        return cls(p, cls._migrate(data))

    @staticmethod
    def _migrate(data: dict) -> dict:
        """Достройка отсутствующих секций дефолтами. Формального версионирования пока не
        нужно — схема одна; но недостающая секция не должна ронять чтение, иначе апгрейд
        Companion через установщик обнулял бы курсор."""
        base = _default_state()
        for section, defaults in base.items():
            if section == "schema_version":
                continue
            got = data.get(section)
            if not isinstance(got, dict):
                data[section] = defaults
                continue
            for key, value in defaults.items():
                got.setdefault(key, value)
        data["schema_version"] = _SCHEMA_VERSION
        return data

    def reload(self) -> None:
        """Перечитать файл в ЭТОТ же объект (держатели ссылки на него видят свежие данные).

        Нужен автоматическому обновлению: файл состояния пишут два процесса — диспетчер
        и CLI BPMkit, запущенный задачей Планировщика, — и решение «ставить ли» обязано
        видеть, что другой уже сделал (запуск установщика, плохие версии, откат).
        Нечитаемый файл не стирает то, что уже в памяти.
        """
        try:
            data = json.loads(Path(self.path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self.data = self._migrate(data)
            self._baseline = self._shared_snapshot()

    def _shared_snapshot(self) -> dict:
        snapshot = {}
        for section, keys in SHARED_KEYS.items():
            block = self.data.get(section) if isinstance(self.data, dict) else None
            if not isinstance(block, dict):
                continue
            for key in keys:
                if key in block:
                    snapshot[(section, key)] = copy.deepcopy(block[key])
        return snapshot

    def _read_disk(self) -> Optional[dict]:
        try:
            data = json.loads(Path(self.path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def refresh_shared(self) -> None:
        """Общие ключи (`SHARED_KEYS`) — с диска: другой процесс мог их изменить.

        Зовётся под замком машины автообновления перед решением «ставить ли». Нет файла
        или он не читается — память не трогается.
        """
        data = self._read_disk()
        if data is None:
            return
        for section, keys in SHARED_KEYS.items():
            block = data.get(section)
            if not isinstance(block, dict):
                continue
            target = self.data.setdefault(section, {})
            for key in keys:
                if key in block:
                    target[key] = copy.deepcopy(block[key])
                    self._baseline[(section, key)] = copy.deepcopy(block[key])

    def _merge_shared_from_disk(self) -> None:
        """Слияние общих ключей перед записью: ключ, который ЭТОТ процесс не менял с
        последнего чтения, берётся с диска (его мог записать другой процесс); изменённый
        здесь — из памяти."""
        data = self._read_disk()
        if data is None:
            return
        for section, keys in SHARED_KEYS.items():
            disk_block = data.get(section)
            block = self.data.get(section)
            if not isinstance(disk_block, dict) or not isinstance(block, dict):
                continue
            for key in keys:
                if key not in disk_block:
                    continue
                mine = block.get(key, _MISSING)
                base = self._baseline.get((section, key), _MISSING)
                changed_here = (mine is _MISSING) != (base is _MISSING) or (
                    mine is not _MISSING and mine != base)
                if not changed_here:
                    block[key] = copy.deepcopy(disk_block[key])

    def refresh_keys(self, section: str, keys) -> None:
        """Перечитать с диска только `keys` секции `section` (диск главнее памяти).

        Для ключей, которые пишут несколько процессов и каждый — сразу на диск (см.
        `runner._AUTO_STATE_KEYS`). Нет файла, нет секции, нет ключа — память не трогается.
        """
        try:
            data = json.loads(Path(self.path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        block = data.get(section) if isinstance(data, dict) else None
        if not isinstance(block, dict):
            return
        target = self.data.setdefault(section, {})
        for key in keys:
            if key in block:
                target[key] = copy.deepcopy(block[key])
                self._baseline[(section, key)] = copy.deepcopy(block[key])

    def save(self) -> None:
        """Атомарная запись; общие ключи (`SHARED_KEYS`) — слиянием с диском."""
        self._merge_shared_from_disk()
        fsutil.atomic_write_text(
            self.path, json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")
        self._baseline = self._shared_snapshot()

    # -- доступ к секциям ---------------------------------------------------------------
    @property
    def patterns(self) -> dict:
        return self.data["patterns"]

    @property
    def releases(self) -> dict:
        return self.data["releases"]

    @property
    def revocations(self) -> dict:
        return self.data["revocations"]

    @property
    def cookbook(self) -> dict:
        return self.data["cookbook"]

    @property
    def hub(self) -> dict:
        return self.data["hub"]

    @property
    def skills(self) -> dict:
        return self.data["skills"]

    @property
    def candidates(self) -> dict:
        return self.data["candidates"]

    def mark(self, section: str, status: str, detail: str = "") -> None:
        """Единая точка записи исхода тика. `status` — `ok`/`skipped`/`error`/`never`."""
        block = self.data[section]
        key = "last_run_at" if section == "patterns" else "last_check_at"
        block[key] = utc_now_iso()
        block["last_status"] = status
        block["last_detail"] = detail or ""
        block["last_error_kind"] = ""   # класс отказа ставит раннер (`_fail`)

    # -- релизы -------------------------------------------------------------------------
    def push_history(self, entry: dict) -> None:
        """Запомнить применённую версию для отката, подрезав хвост.

        Подрезка сознательно НЕ удаляет файлы бэкапов с диска: состояние обязано
        оставаться дешёвой и безопасной операцией. Осиротевшие бэкапы вычищает
        `releases.prune_backups`, у которого это единственная задача.
        """
        history = self.releases.setdefault("history", [])
        history.insert(0, entry)
        del history[RELEASE_HISTORY_KEEP:]

    # -- сводка для UI -------------------------------------------------------------------
    def summary(self, disk_version: Optional[str] = None,
                mcp_processes: Optional[list] = None) -> dict[str, Any]:
        """Плоская карточка состояния для `/api/companion/status` и `self_check` MCP.

        `disk_version` -- версия поставки по `manifest.json` на диске (её пишет
        установщик; в состояние канала она не попадает). Источник «установлено» для окна
        «Обновления» после установки установщиком: у свежеустановленной версии нет ни
        `current.json` канала, ни маркера работающего процесса (MCP ещё не запускали), и окно
        писало «версия неизвестна». Приоритет: запись канала, если она не старее диска;
        версия поставки на диске; версия работающего процесса.

        Тела паттернов сюда НЕ попадают — только счётчики: ответ статуса дёргается
        поллером UI и обязан оставаться маленьким.
        """
        pat = self.patterns
        rel = self.releases
        rev = self.revocations
        cb = self.cookbook
        hub = self.hub
        skl = self.skills
        staged = rel.get("staged") or {}
        current = rel.get("current") or {}
        #: `current_version` пуст (свежая установка/маркер не
        # писался) — подставляем версию РЕАЛЬНО работающего процесса
        # (`running_version`, маркер `mcp_runtime.json`) вместо честного, но
        # бесполезного для человека `None`. Источник помечается ОТДЕЛЬНЫМ
        # полем `current_version_source`: "installed" — обычный случай
        # (маркер канала есть), "running" — приближение, значение подменено.
        current_version = current.get("version") or None
        running_version = rel.get("running_version")
        current_version_source = "installed" if current_version else None
        disk = str(disk_version or "").strip() or None
        if disk and (not current_version or compare_versions(disk, current_version) > 0):
            # установщик поставил версию новее записанной каналом (либо канал ещё ничего не
            # записал): на диске -- факт, маркер работающего процесса отстаёт до перезапуска.
            current_version = disk
            current_version_source = "manifest"
        if not current_version and running_version:
            current_version = running_version
            current_version_source = "running"
        rel_known_latest = rel.get("known_latest")
        rel_staged_version = staged.get("version")
        if (rel_staged_version and current_version
                and compare_versions(rel_staged_version, current_version) <= 0):
            # подготовленная каналом версия уже стоит (её поставил установщик): это не
            # «доступна», и «Установить» её снова не предлагает (клиент 08.12.2026).
            rel_staged_version = None
        # установлена версия новее работающей (установщик поменял файлы, процесс MCP
        # прежний) — та же плашка «перезапустите Claude Desktop», что после подмены каналом.
        restart_required = bool(rel.get("restart_required")) or bool(
            running_version and current_version and current_version_source != "running"
            and compare_versions(current_version, running_version) > 0)
        # живые процессы MCP по маркерам (`mcp_runtime.mcp_processes`). Переданы --
        # перезапуск нужен ТОЛЬКО при живом процессе старой версии: нет процессов -- MCP
        # поднимется новой версией при открытии хоста, маркер умершего процесса не в счёт.
        mcp_runtime = None
        if mcp_processes is not None:
            mcp_runtime = runtime_summary(
                list(mcp_processes),
                current_version if current_version_source != "running" else None,
                compare_versions)
            running_version = mcp_runtime["running_version"]
            restart_required = mcp_runtime["state"] == "stale"
            mcp_runtime["processes"] = [
                {k: item.get(k) for k in ("pid", "version", "started_at", "host",
                                          "host_label", "host_id", "transport")}
                for item in mcp_processes]
        #: подготовленная версия ИЛИ известная более новая, чем
        # действующая (маркер/приближение выше) — сравнивать строкой нельзя
        # ("0.9.0" > "0.10.0" как строки), только посегментно.
        releases_update_available = bool(rel_staged_version) or (
            bool(rel_known_latest) and bool(current_version)
            and compare_versions(rel_known_latest, current_version) > 0
        )
        applied = pat.get("applied") or []
        shipped_count = pat.get("shipped_count")
        total_available = (int(shipped_count) + len(applied)) if shipped_count is not None else None
        return {
            "patterns": {
                "applied_count": len(applied),
                # самая свежая версия среди применённых паттернов — сводка для
                # верхнего уровня статуса канала (см. server.py::_patterns_summary).
                # `None`, если сравнивать не с чем (пусто/поле версии не заполнено).
                "latest_version": _latest_pattern_version(applied),
                "last_run_at": pat.get("last_run_at"),
                "status": pat.get("last_status"),
                "detail": pat.get("last_detail"),
                "root": pat.get("root"),
                "seeded": bool(pat.get("seeded")),
                "cursor": {"since": pat.get("since"), "since_id": pat.get("since_id")},
                # размер поставочной базы (см. `patterns.seed_override_root`) и
                # честная ОЦЕНКА фактически доступной базы (поставочная + применённая
                # дельта). `None` у обоих — размер поставочной базы ещё не посчитан, и
                # выдумывать его нельзя (см. докстринг `_default_state`).
                "shipped_count": shipped_count,
                "total_available": total_available,
                "had_new_last_run": bool(pat.get("had_new_last_run")),
                # библиотека на сервере (тела выдаются онлайн по лицензии) и готовая
                # строка для окна «Обновления» — см. `patterns.stats_line`.
                "server": _server_stats(pat.get("server"), pat.get("index_sync")),
            },
            "releases": {
                "last_check_at": rel.get("last_check_at"),
                "status": rel.get("last_status"),
                "detail": rel.get("last_detail"),
                # класс последнего отказа: `offline` окно перепроверяет само
                "error_kind": rel.get("last_error_kind") or None,
                "known_latest": rel_known_latest,
                "staged_version": rel_staged_version,
                "staged_signed": staged.get("signed"),
                #: с фолбэком на `running_version`, когда маркер
                # канала пуст — см. вычисление `current_version` выше.
                "current_version": current_version,
                "current_version_source": current_version_source,
                "restart_required": restart_required,
                "rollback_available": bool(rel.get("history")),
                "resume_bytes": (rel.get("partial") or {}).get("bytes"),
                # полный размер недокачанного файла — окно «Обновления»
                # пишет «скачано N из M МБ», а не голое число байт.
                "resume_size_bytes": (rel.get("partial") or {}).get("size_bytes"),
                # версия и момент старта РЕАЛЬНО работающего процесса (маркер
                # `mcp_runtime.json`), отдельно от того, что канал считает установленным
                # (`current_version` выше). `None` — маркера не видно.
                "running_version": running_version,
                "running_started_at": (mcp_runtime["running_started_at"] if mcp_runtime
                                       else rel.get("running_started_at")),
                # где работает MCP -- состояние, хосты, процессы (None -- не
                # считали: вызов без списка процессов, прежнее поведение).
                "mcp_runtime": mcp_runtime,
                # состав обновления/известные проблемы, попутный запрос
                # `GET /v1/version/latest` при проверке релиза.
                "release_notes_version": rel.get("release_notes_version"),
                "release_notes": list(rel.get("release_notes") or []),
                "known_issues": list(rel.get("known_issues") or []),
                # `True` — обновление до `release_notes_version` ставится
                # установщиком, канал его не стейджит и не подменяет им бинарь (см.
                # `releases.stage`/`releases.apply_staged`); UI диспетчера не должен
                # предлагать тихую установку в этом состоянии.
                "requires_installer": bool(rel.get("requires_installer")),
                #: подготовленная ЛИБО известная более новая версия —
                # UI прячет кнопку «Установить», когда ставить нечего.
                "update_available": releases_update_available,
                # раскатка известной новой версии и итог автоматики — для окна
                # «Обновления» (предупреждение на паузе) и `self_check` MCP.
                "rollout": _rollout_summary(rel),
                "bad_versions": [str(item) for item in (rel.get("bad_versions") or [])],
                "last_auto_event": (dict(rel["last_auto_event"])
                                    if isinstance(rel.get("last_auto_event"), dict)
                                    else None),
                "last_auto_decision": (dict(rel["last_auto_decision"])
                                       if isinstance(rel.get("last_auto_decision"), dict)
                                       else None),
                "auto_pending_version": ((rel.get("auto") or {}).get("applied_version")
                                         if isinstance(rel.get("auto"), dict)
                                         and not (rel.get("auto") or {}).get("confirmed_at")
                                         else None),
                # с какого момента ждём подтверждения рабочим стартом (для окна).
                "auto_pending_since": ((rel.get("auto") or {}).get("applied_at")
                                       if isinstance(rel.get("auto"), dict)
                                       and not (rel.get("auto") or {}).get("confirmed_at")
                                       else None),
                "auto_failures": ({str(k): v for k, v in rel["auto_failures"].items()}
                                  if isinstance(rel.get("auto_failures"), dict) else {}),
                # установщик закончил и поставка сверена (`verify_delivery`); до этого
                # окно пишет «идёт установка», а не «установлена».
                "auto_pending_verified": _auto_install_verified(rel.get("auto")),
                "auto_repair": (dict(rel["auto_repair"])
                                if isinstance(rel.get("auto_repair"), dict) else None),
            },
            "cookbook": {
                "last_check_at": cb.get("last_check_at"),
                "status": cb.get("last_status"),
                "detail": cb.get("last_detail"),
                "known_latest": cb.get("known_latest"),
                "installed_version": (cb.get("installed") or {}).get("version"),
                "path": (cb.get("installed") or {}).get("path"),
            },
            "revocations": {
                "last_check_at": rev.get("last_check_at"),
                "status": rev.get("last_status"),
                "detail": rev.get("last_detail"),
                "revoked_count": len(rev.get("revoked_ids") or []),
            },
            "hub": {
                "last_check_at": hub.get("last_check_at"),
                "status": hub.get("last_status"),
                "detail": hub.get("last_detail"),
                "known_latest": hub.get("known_latest"),
                "mode": hub.get("mode"),
                "staged_version": (hub.get("staged") or {}).get("version"),
            },
            "skills": {
                "last_check_at": skl.get("last_check_at"),
                "status": skl.get("last_status"),
                "detail": skl.get("last_detail"),
                "known_latest": skl.get("known_latest"),
                "staged_version": (skl.get("staged") or {}).get("version"),
                "installed_version": (skl.get("installed") or {}).get("version"),
            },
        }
