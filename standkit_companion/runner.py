# -*- coding: utf-8 -*-
"""Планировщик канала: три цикла (паттерны, релизы, отзыв) в ОДНОМ фоновом потоке.

Устройство повторяет `standkit_hub.poller.StatusPoller` — ожидание на `threading.Condition`
шагами не длиннее `MAX_WAIT_STEP_SEC`, перечитывание настроек перед каждым сном, фоновый
поток без права умереть, `daemon=True`. Отличия от поллера продиктованы предметом, и каждое
ниже объяснено.

**1. Один поток на три цикла, а не три потока.** Тики редкие (30 минут у паттернов, сутки у
релизов), и цена трёх потоков — не память, а поведение: каждый из них независимо дёргал бы
`context.resolve`, то есть ЗАПУСКАЛ CLI клиентского MCP за лицензионным конвертом. Три
запуска процесса подряд на Windows — это ещё и три шанса мигнуть консольным окном. Один
поток резолвит контекст ОДИН раз на пробуждение и отдаёт его всем циклам.

**2. Джиттер ±10% — обязателен, в отличие от поллера.** Поллер опрашивает локальные стенды,
и совпадение тиков у разных машин никого не касается. Здесь на том конце — единственный
синхронный воркер бэкенда издателя: после массового обновления парк клиентов стартует в одну
и ту же секунду и без разброса приходит к издателю ровно одновременно, навсегда (интервал
фиксированный — расхождение не накапливается). Источник разброса — `random.Random`,
засеянный СТАБИЛЬНО ДЛЯ МАШИНЫ (sha256 от пути конфига): клиент должен получать свой сдвиг,
а не новый после каждого перезапуска, иначе фаза сбрасывается вместе с обновлением. Встроенный
`hash()` для этого не годится — он рандомизирован по процессу (PYTHONHASHSEED).

**3. Не-retriable ошибка гасит ТОЛЬКО свой цикл.** `CompanionError.retriable is False`
(битый конверт, отозванная лицензия, недействительная подпись) означает «без действий
человека повтор ничего не изменит». Повторять такой запрос каждые 30 минут не только
бессмысленно: со стороны издателя поток одинаковых 401 с одним ключом выглядит как перебор.
Блокировка живёт В ПАМЯТИ раннера, а не в состоянии на диске — она про «эту сессию канала»,
а не про факт, который надо помнить между запусками; снимается `poke()` (человек нажал
«Проверить сейчас») и любым изменением настроек (человек починил то, на что жаловались).

**4. `enabled` перечитывается перед каждым тиком.** Пользователь включает цикл в UI и ждёт
эффекта без перезапуска хаба. Выключенный цикл — не ошибка, а `status: "disabled"`: красный
значок на том, что человек выключил сам, — худший вид ложной тревоги.

**5. Порядок внутри пробуждения — `revocations` → `patterns` → `releases`.** Отзыв первым
намеренно: если лицензия отозвана, остальные циклы всё равно получат `401 revoked`, и честнее
узнать причину сразу, чем показать пользователю два невнятных отказа и лишь потом настоящую
причину.

**6. Установка без человека — только через `autoupdate` и только в режиме `auto`**
(`companion.update_mode`, `SECURITY.md` §4.2). Планировщик сам `apply_staged`/
`apply_installer` не зовёт: в режиме `auto` цикл релизов передаёт найденную версию
`autoupdate.execute`, который решает по политике (кольцо раскатки, пауза издателя,
плохая версия, установка «для всех пользователей») и ставит подписанный артефакт теми же
fail-closed функциями, что и кнопка. В режиме `notify` автоматика доходит до `stage`, в
`off` цикл релизов не тикает. См. `_run_releases`.

**8. Автооткат проверяется на каждом пробуждении и раз в `HOUSEKEEPING_INTERVAL_SEC`.**
Локальная проверка маркера старта новой версии (`autoupdate.maybe_rollback`) — без сети и
без лицензионного контекста: если только что поставленная версия не стартует, CLI BPMkit,
у которого спрашивается контекст, и есть сломанный файл.

**7. Индекс паттернов обновляется сам.** Плановый тик паттернов и кнопка «Проверить
обновления» сверяют отпечаток индекса клиента с `index_sha256` сервера и при расхождении
докачивают индекс в `dev/patterns_index.server.json` (`patterns.reconcile_index`). Тик
делает это в своём потоке, кнопка — в фоне (`patterns_stats(force=True)`), чтобы UI не ждал
сеть. Статус сверки — `state.patterns["index_sync"]`; «актуален» только при совпадении.

**9. Перезапуск хаба не повторяет недавние тики.** Сроки циклов живут в памяти, и раньше
после каждого старта все циклы считались наступившими — то есть каждый старт хаба запускал
холодный CLI BPMkit за лицензионным контекстом. Теперь исход планового тика (момент, статус,
класс отказа, отпечаток окружения — без контекста и конверта) пишется в `companion-ticks.json`
рядом с состоянием (`tick_memory`), и `start()` при том же окружении ставит первый срок
цикла по прошлому тику. Смена CLI (новая версия BPMkit), версии диспетчера, настроек канала,
отказ контекста или не-retriable отказ — тик сразу после старта, как раньше.
"""
from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from standkit import __version__ as _hub_version

from . import (__version__, autoupdate, candidates, context, cookbook, hub_channel,
              mcp_runtime, patterns, releases, revocations, skills_channel, staging, tick_memory)
from .backend import BackendClient
from .errors import ChannelError, CompanionError, ContextUnavailable, NotModified
from .state import SHARED_KEYS, STATE_FILE_NAME, CompanionState, index_sync_summary

__all__ = [
    "CYCLES",
    "RUN_ORDER",
    "ACTIONS",
    "JITTER_FRACTION",
    "MAX_WAIT_STEP_SEC",
    "CompanionRunner",
    "build_runner",
    "status_snapshot",
    "available_actions",
    "auto_blocked_versions",
]

#: Как часто действие, ждущее замок прогонов, проверяет, не началось ли скачивание.
LOCK_POLL_SEC = 0.2

#: Имена циклов. Совпадают с именами секций состояния (`state.py`) и полей настроек
#: (`CompanionSettings`) — это не совпадение, а контракт: `getattr(settings, cycle)` и
#: `state.mark(cycle, ...)` работают по одному и тому же имени, без таблиц перевода.
CYCLES = ("patterns", "releases", "revocations")

#: Порядок ОДНОГО пробуждения (см. п.5 докстринга модуля) — намеренно не совпадает с
#: порядком объявления.
RUN_ORDER = ("revocations", "patterns", "releases")

#: Явные действия человека. Имена — те же, что у ключей `available_actions`, чтобы UI не
#: переводил «что разрешено» в «что вызвать» через свою таблицу соответствия.
ACTIONS = ("sync_patterns", "check_update", "stage_update", "apply_update",
           "rollback", "refresh_revocations", "stage_installer", "apply_installer",
           # два новых узких потока — диспетчер (kind=hub)
           # и скиллы/плагин (kind=skills). Оба — ТОЛЬКО явные действия человека, ни один
           # не тикает планировщиком (симметрично apply_update/rollback, см. run_action).
           "check_hub", "stage_hub", "apply_hub",
           "check_skills", "stage_skills", "apply_skills",
           # автоматическое обновление (задача Планировщика через CLI BPMkit,
           # ручной запуск CLI). Своей кнопки в окне нет: в режиме `auto` то же делает
           # цикл релизов работающего диспетчера.
           "auto_update",
           # снять запрет автоматики с плохих версий (кнопка окна, CLI
           # `clear-bad-versions`) — локально, без сети и контекста.
           "clear_bad_versions")

#: Доля интервала, на которую срок «гуляет» в обе стороны (см. п.2 докстринга модуля).
JITTER_FRACTION = 0.10

#: Верхняя граница одного шага ожидания. Ровно как `MAX_POLL_STEP_SEC` в поллере хаба и
#: ровно по той же причине: при суточном интервале релизов `stop()` и правка настроек
#: обязаны подхватываться за секунды, а не за сутки.
MAX_WAIT_STEP_SEC = 5.0

#: На сколько секунд разбрасывается ПЕРВЫЙ тик после запуска хаба. Джиттер интервала эту
#: задачу не решает: после массового обновления весь парк стартует одновременно, и первый
#: тик у всех пришёлся бы на одну секунду. Минуты хватает, чтобы не выглядеть наплывом, и
#: она незаметна человеку, только что запустившему хаб.
STARTUP_SPREAD_SEC = 60.0

#: Нижняя граница интервала на случай нуля/мусора в конфиге. Настройки свою границу уже
#: держат (`CompanionCycle.from_dict`), но раннер обязан пережить и конфиг, собранный
#: конструктором в обход неё: без пола фоновый поток превратился бы в busy-loop, долбящий
#: бэкенд издателя.
MIN_INTERVAL_SEC = 60.0

#: Сколько секунд счётчик библиотеки паттернов на сервере считается свежим: окно
#: «Обновления» открывают часто, а строка в нём справочная — дёргать сервер на каждое
#: открытие незачем.
STATS_FRESH_SEC = 300.0

#: Сколько фоновый запрос счётчика ждёт замок прогонов, чтобы сохранить результат на диск.
#: Не дождался (идёт длинный тик) — результат остаётся в памяти, тик сохранит его сам.
STATS_LOCK_WAIT_SEC = 10.0

#: Как часто планировщик проверяет автооткат и подтверждение автоматической установки,
#: даже когда ни один цикл не наступил. Проверка локальная (два маленьких файла), а
#: ждать ближайшего тика паттернов (часы) со сломанной новой версией MCP — слишком долго.
HOUSEKEEPING_INTERVAL_SEC = 300.0

#: Ключи `releases`, которые пишут два процесса (диспетчер и CLI BPMkit из задачи
#: Планировщика): автоматика, установленная версия, стейджинг, запуск установщика. Каждый
#: пишет сразу на диск, поэтому на пробуждении и перед проверкой релиза диск для них
#: главнее памяти, а запись — слияние с диском (`CompanionState.save`): иначе диспетчер
#: затёр бы своей старой копией запись о версии, которую только что поставил CLI.
_AUTO_STATE_KEYS = SHARED_KEYS["releases"]


def _update_mode(settings) -> str:
    """Действующий режим обновлений (импорт хаба отложен — см. `_load_settings_from_config`)."""
    from standkit_hub.config import effective_update_mode

    return effective_update_mode(settings)


#: Статусы, которые пишут в состояние сами модули циклов. Всё, чего здесь нет (например
#: `never` у ни разу не запускавшегося цикла), раннер трактует как успех: до сюда
#: выполнение доходит только тогда, когда функция цикла вернулась без исключения.
_KNOWN_STATUSES = frozenset({"ok", "skipped", "error"})


# ======================================================================================
# Служебные структуры
# ======================================================================================
@dataclass
class _CycleRuntime:
    """Память раннера об одном цикле. На диск не попадает НИЧЕГО из этого (переживает
    перезапуск только факт тика — `tick_memory`, см. п.9 модуля).

    `deadline` — момент следующего запуска по `monotonic`-часам (не по календарным:
    перевод часов и синхронизация времени не должны ни задерживать тик на часы, ни
    устраивать шквал догоняющих запусков).
    """

    deadline: float = 0.0
    delay: float = 0.0
    interval: float = 0.0
    halted: bool = False
    halt_reason: str = ""

    def clear_halt(self) -> None:
        self.halted = False
        self.halt_reason = ""


@dataclass
class _Session:
    """Лицензионный контекст и транспорт, общие на одно пробуждение (см. п.1 модуля)."""

    ctx: object
    client: object


def _outcome(cycle: str, status: str, detail: str, *, result: Optional[dict] = None,
             error: Optional[dict] = None, halted: bool = False) -> dict:
    """Единая форма исхода одного цикла — и для планировщика, и для ручного вызова.

    `error` — это `CompanionError.to_dict()` (машинный `kind`, `retriable`, `user_visible`),
    а не строка: решение «показывать ли это пользователю» принимает UI, и отнимать у него
    поля, по которым оно принимается, нельзя.
    """
    return {
        "cycle": cycle,
        "status": status,
        "detail": detail or "",
        "result": result,
        "error": error,
        "halted": bool(halted),
    }


def _stable_seed(config_path) -> int:
    """Зерно генератора джиттера, стабильное для машины и разное между машинами.

    Берётся от пути конфига: он у каждой установки свой (имя пользователя в `%APPDATA%`),
    но не меняется от перезапуска к перезапуску. Именно постоянство здесь и нужно — иначе
    после каждого рестарта клиент получал бы новую фазу и разброс парка сбрасывался бы
    ровно в тот момент, когда он важнее всего (массовое обновление = массовый рестарт).
    """
    raw = str(config_path or "").encode("utf-8", "replace")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def auto_blocked_versions(rel: dict) -> list:
    """Версии, которые автоматика не ставит: плохие (откат автоматикой или человеком) и
    исчерпавшие `autoupdate.INSTALL_FAILURES_LIMIT` неудачных запусков установщика.
    Одна-две неудачи — ещё не запрет (автоматика попробует снова), их здесь нет."""
    blocked = [str(item) for item in (rel.get("bad_versions") or [])]
    failures = rel.get("auto_failures") or {}
    if isinstance(failures, dict):
        for version, count in failures.items():
            try:
                exhausted = int(count or 0) >= autoupdate.INSTALL_FAILURES_LIMIT
            except (TypeError, ValueError):
                exhausted = False
            if exhausted and str(version) not in blocked:
                blocked.append(str(version))
    return blocked


def available_actions(settings, state: Optional[CompanionState] = None) -> dict:
    """Что сейчас разрешено дёрнуть руками — для кнопок UI и для `status()`.

    `state` необязателен намеренно: вызвать `available_actions(settings)` должно быть можно
    там, где состояния под рукой нет (форма настроек). Без состояния `apply_update` и
    `rollback` считаются НЕдоступными — «не знаю» здесь обязано означать «не предлагать»:
    кнопка, которая гарантированно упадёт, хуже отсутствующей.

    Всё гасится главным рубильником `settings.enabled`: выключенный канал не предлагает
    ничего, включая локальные операции, — иначе «канал выключен» переставало бы быть
    правдой.

    Наличие подготовленного обновления проверяется `releases.staged_info` (то есть ФАЙЛОМ
    на диске, а не записью в состоянии): антивирус мог унести `.exe` в карантин, и запись
    без файла — это «нечего применять».

    `apply_update` дополнительно гасится, когда подготовленный файл — это именно ТА
    версия, которую издатель объявил ставящейся установщиком (гонка описана в
    докстринге `releases.apply_staged`): кнопка не должна обещать действие, которое
    `run_action` всё равно honest-но отклонит. `stage_update` НЕ гасится здесь заранее —
    в отличие от `apply_update` он не привязан к одной версии (им адресуются к конкретной
    произвольной версии, включая версии СТАРШЕ или младше флагового latest), и решение
    принимает сама `releases.stage` в момент вызова, когда версия уже известна.
    """
    enabled = bool(getattr(settings, "enabled", False))
    staged = False
    history = False
    staged_requires_installer = False
    installer_staged = False
    hub_staged = False
    skills_staged = False
    blocked_versions = False
    if state is not None:
        try:
            blocked_versions = bool(auto_blocked_versions(state.releases))
        except (AttributeError, TypeError):
            blocked_versions = False
        try:
            # «Установить обновление» установщиком — только когда подготовленный
            # и проверенный установщик ЛЕЖИТ на диске (та же логика «запись без файла —
            # нечего применять», что у `apply_update`).
            installer_staged = releases.installer_status(state)["staged"] is not None
        except (OSError, AttributeError, TypeError, KeyError):
            installer_staged = False
        try:
            staged = releases.staged_info(state) is not None
            history = bool(state.releases.get("history"))
            staged_requires_installer = staged and releases.staged_requires_installer(state)
        except (OSError, AttributeError, TypeError):
            # Недоступный/непрочитанный диск не имеет права уронить ответ статуса: в этом
            # случае честно «действие недоступно».
            staged = False
            history = False
            staged_requires_installer = False
        try:
            # кнопка «Установить обновление диспетчера» — только когда
            # подготовленный exe ЛЕЖИТ на диске (та же логика «запись без файла —
            # нечего применять», что у apply_update/apply_installer выше).
            hub_staged = hub_channel.staged_hub_info(state) is not None
        except (OSError, AttributeError, TypeError, KeyError):
            hub_staged = False
        try:
            skills_staged = skills_channel.staged_skills_info(state) is not None
        except (OSError, AttributeError, TypeError, KeyError):
            skills_staged = False
    return {
        "sync_patterns": enabled,
        "check_update": enabled,
        "stage_update": enabled,
        "apply_update": enabled and staged and not staged_requires_installer,
        "rollback": enabled and history,
        "refresh_revocations": enabled,
        "stage_installer": enabled,
        "apply_installer": enabled and installer_staged,
        # «Проверить»/«Скачать» доступны всегда при включённом канале
        # (frozen-only отказ — честный typed-отказ из stage_hub/apply_self_update,
        # а не заранее погашенная кнопка: pip-режим тоже имеет право нажать
        # «Проверить», просто получит карточку PyPI, а не exe-стейджинг).
        "check_hub": enabled,
        "stage_hub": enabled,
        "apply_hub": enabled and hub_staged,
        "check_skills": enabled,
        "stage_skills": enabled,
        "apply_skills": enabled and skills_staged,
        # не кнопка: автоматика зовёт его сама; ключ — для полноты «что разрешено».
        "auto_update": enabled and _update_mode(settings) != "off",
        "clear_bad_versions": enabled and blocked_versions,
    }


# ======================================================================================
# Планировщик
# ======================================================================================
# Переменная окружения-рубильник для автотестов и CI (см. `CompanionRunner.start`).
DISABLE_ENV = "STANDKIT_COMPANION_DISABLED"


def environment_disabled() -> bool:
    """Запрещён ли старт фонового планировщика переменной окружения.

    Пустая строка и `0`/`false`/`no` считаются «не запрещён» — иначе случайно
    выставленная пустая переменная тихо выключила бы канал у пользователя.
    """
    raw = (os.environ.get(DISABLE_ENV) or "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


class CompanionRunner:
    """Фоновый планировщик трёх циклов канала.

    Все внешние зависимости передаются callable'ами, как в `StatusPoller`: раннер не знает
    ни про HTTP-слой хаба, ни про реальную сеть, и целиком тестируется подставными
    объектами.

    :param config_path: путь к конфигу хаба (`standkit-hub.json`) — источник настроек
        канала. Читается ПЕРЕД каждым тиком, а не запоминается при старте.
    :param state_path: файл состояния; по умолчанию `companion-state.json` рядом с
        конфигом (см. докстринг `state.py`).
    :param settings_loader: `() -> CompanionSettings`. По умолчанию — секция `companion`
        из конфига хаба.
    :param client_factory: `(ctx, settings) -> BackendClient`.
    :param context_resolver: `(settings) -> LicenseContext`.
    :param monotonic: источник монотонного времени (в тестах — управляемые часы).
    :param rng: генератор джиттера; по умолчанию — `random.Random` со стабильным для
        машины зерном. Подменяется в тестах, чтобы срок был воспроизводим.
    """

    def __init__(self, config_path, *, state_path=None, settings_loader=None,
                 client_factory=None, context_resolver=None, monotonic=None,
                 rng=None, wallclock=None) -> None:
        self.config_path = Path(config_path)
        self.state_path = (Path(state_path) if state_path is not None
                           else self.config_path.parent / STATE_FILE_NAME)
        self._settings_loader = settings_loader or self._load_settings_from_config
        self._client_factory = client_factory or self._default_client
        self._context_resolver = context_resolver or context.resolve
        self._monotonic = monotonic or time.monotonic
        # Календарные часы — ТОЛЬКО для памяти о тиках между запусками
        # (`tick_memory`): монотонные часы перезапуск процесса не переживают.
        self._wallclock = wallclock or time.time
        self._ticks_path = self.state_path.with_name(tick_memory.FILE_NAME)
        self._rng = rng if rng is not None else random.Random(_stable_seed(self.config_path))

        self._state = CompanionState.load(self.state_path)

        self._cond = threading.Condition()
        self._stopping = False
        self._poked = False
        self._thread: Optional[threading.Thread] = None

        # Прогоны циклов сериализуются: состояние на диске одно, а звать раннер могут
        # одновременно фоновый поток и HTTP-обработчик хаба (кнопка «Синхронизировать»).
        # `status()` этот замок НЕ берёт намеренно — см. его докстринг.
        self._run_lock = threading.Lock()

        now = self._monotonic()
        # Стартовые сроки — «прямо сейчас»: раннер, поднятый ради одного прогона
        # (`python -m standkit_companion run --once`), обязан выполнить работу, а не
        # ждать. Разброс первого тика добавляет `start()` — он про фоновый режим.
        self._runtime = {cycle: _CycleRuntime(deadline=now) for cycle in CYCLES}

        self._settings = None
        self._settings_key = ""
        # Последний известный исход резолва лицензионного контекста. Хранится, чтобы
        # `status()` мог отвечать про контекст, НЕ запуская CLI на каждый опрос UI.
        self._context_ok = False
        self._context_detail = ""
        self._context_cli: list = []
        # Отказ, случившийся вне отдельного цикла (нечитаемый конфиг, сбой самого
        # планировщика). Наружу уходит только через `status()`.
        self._last_error = ""
        # Обратный проход очереди находок — ОДИН на пробуждение. Метка
        # пробуждения и исход первого прохода: второй несущий цикл того же
        # пробуждения берёт исход отсюда, а не зовёт поставку повторно.
        self._wake_token = 0
        self._candidates_wake_token = -1
        self._candidates_outcome: Optional[dict] = None
        # Срок следующей проверки автоотката (см. HOUSEKEEPING_INTERVAL_SEC) — по тем же
        # монотонным часам, что и сроки циклов. «Сейчас»: первое пробуждение проверяет.
        self._housekeeping_at = now
        # Фоновый запрос счётчика паттернов на сервере (окно «Обновления»): не больше
        # одного одновременно, свежесть — по монотонным часам.
        self._stats_guard = threading.Lock()
        self._stats_thread: Optional[threading.Thread] = None
        self._stats_at: Optional[float] = None
        # Сверка индекса паттернов с сервером (и докачка) — не больше одной одновременно:
        # фоновый поток окна и плановый тик пишут один и тот же файл индекса.
        self._index_lock = threading.Lock()

    # -- настройки ---------------------------------------------------------------------
    def _load_settings_from_config(self):
        """Секция `companion` конфига хаба.

        Импорт `standkit_hub` отложен внутрь функции сознательно: пакет хаба импортирует
        канал МЯГКО (`try/except ImportError`), и встречный импорт на уровне модуля замкнул
        бы кольцо при старте хаба.
        """
        from standkit_hub.config import HubConfig

        return HubConfig.load(self.config_path).companion

    def settings(self):
        """Свежие настройки канала. Битый конфиг не роняет тик — берутся дефолты.

        Дефолты вместо нечитаемого конфига — режим `notify` и признак `load_problem`
        (`standkit_hub.config.SETTINGS_UNREADABLE`): автоматическая установка без
        прочитанного выбора человека не идёт.

        Побочный эффект: смена настроек СНИМАЕТ блокировки циклов. Человек, который правит
        настройки, тем самым сообщает, что чинил ровно то, на что канал жаловался, — и
        новую попытку он ждёт немедленно, а не после перезапуска хаба.
        """
        try:
            fresh = self._settings_loader()
        except Exception as exc:  # noqa: BLE001 - фоновый поток не имеет права умереть
            self._last_error = f"настройки канала не прочитаны: {exc}"
            if self._settings is not None:
                return self._settings
            from standkit_hub.config import SETTINGS_UNREADABLE, CompanionSettings

            fresh = CompanionSettings(update_mode="notify", load_problem=SETTINGS_UNREADABLE)
        key = repr(fresh.to_dict()) if hasattr(fresh, "to_dict") else repr(fresh)
        if self._settings is not None and key != self._settings_key:
            for runtime in self._runtime.values():
                runtime.clear_halt()
        self._settings = fresh
        self._settings_key = key
        return fresh

    # -- расписание --------------------------------------------------------------------
    def _interval_of(self, settings, cycle: str) -> float:
        # у отзыва больше нет своего интервала в настройках — он идёт с той же
        # частотой, что и паттерны (см. CompanionSettings.revocations и докстринг класса).
        source_cycle = "patterns" if cycle == "revocations" else cycle
        cycle_settings = getattr(settings, source_cycle, None)
        try:
            value = float(getattr(cycle_settings, "interval_sec", 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        return max(MIN_INTERVAL_SEC, value)

    def _enabled(self, settings, cycle: str) -> bool:
        """Включён ли цикл: главный рубильник И флаг самого цикла.

        отзыв (``revocations``) — ИСКЛЮЧЕНИЕ. Собственный флаг цикла
        (``settings.revocations.enabled``) больше не спрашивается: отзыв обязан
        тикать вместе с главным рубильником канала БЕЗ отдельной настройки — риск
        того, что человек выключит именно его и продолжит применять паттерны без
        проверки списка отзыва, перевешивает любую пользу от отдельного тумблера.
        """
        if not bool(getattr(settings, "enabled", False)):
            return False
        if cycle == "revocations":
            return True
        if cycle == "releases" and _update_mode(settings) == "off":
            # режим `off` — проверки новых версий нет вовсе, даже если флажок цикла
            # в настройках, собранных в обход `from_dict`, остался включён.
            return False
        return bool(getattr(getattr(settings, cycle, None), "enabled", False))

    def _jittered(self, interval: float) -> float:
        """Интервал со сдвигом ±`JITTER_FRACTION`, посчитанным ЗАНОВО на каждый срок.

        Один сдвиг, вычисленный при старте, задачу не решает: он бы просто переставил
        одинаковые для всего парка тики на одинаковое же новое место.
        """
        factor = 1.0 + self._rng.uniform(-JITTER_FRACTION, JITTER_FRACTION)
        return max(1.0, interval * factor)

    def _schedule(self, cycle: str, settings, now: float) -> None:
        runtime = self._runtime[cycle]
        interval = self._interval_of(settings, cycle)
        delay = self._jittered(interval)
        runtime.interval = interval
        runtime.delay = delay
        runtime.deadline = now + delay

    def _next_wait(self, now: float) -> float:
        """Сколько осталось до ближайшего срока среди всех циклов."""
        return min(runtime.deadline - now for runtime in self._runtime.values())

    # -- сессия ------------------------------------------------------------------------
    def _default_client(self, ctx, settings) -> BackendClient:
        base_url = str(getattr(ctx, "backend_url", "") or "").strip()
        if not base_url:
            raise ContextUnavailable(
                "CLI BPMkit не сообщил адрес бэкенда издателя — канал не знает, куда "
                "обращаться; задайте его в настройках хаба (companion.backend_url)",
                kind="context_unavailable",
                detail="пустой backend_url в лицензионном контексте")
        # Схему адреса здесь НЕ проверяем: fail-closed политика транспорта («только
        # https», исключение — локальный бэкенд) живёт в самом `BackendClient` и
        # срабатывает в его конструкторе. Отказ приезжает сюда как
        # `ChannelError(kind="insecure_transport")` и разбирается общим
        # `except CompanionError` вокруг `_session`: цикл встаёт с названной причиной,
        # а не уходит в сеть по открытому каналу.
        return BackendClient(base_url, getattr(ctx, "envelope", "") or "")

    def _session(self, settings) -> _Session:
        """Контекст + транспорт на одно пробуждение. Отказ поднимается наверх типизированным.

        Резолв контекста запускает CLI клиентского MCP, поэтому делается ОДИН раз и
        переиспользуется всеми циклами. На кэш внутри `context.resolve` при этом не
        полагаемся: он про экономию запусков процесса, а нам нужно, чтобы все три цикла
        одного пробуждения видели ОДНУ И ТУ ЖЕ картину лицензии, а не две по разные
        стороны истечения TTL.
        """
        ctx = self._context_resolver(settings)
        client = self._client_factory(ctx, settings)
        self._context_ok = True
        self._context_detail = "лицензионный контекст получен от CLI BPMkit"
        self._context_cli = [str(item) for item in (getattr(ctx, "cli", None) or [])]
        return _Session(ctx=ctx, client=client)

    # -- выполнение --------------------------------------------------------------------
    def _sync_cookbook(self, session) -> Optional[dict]:
        """Доставка кукбука попутно с любым обновлением (требование
        владельца 17.09.2026: «при ЛЮБОМ обновлении — MCP, диспетчера,
        паттернов — если у издателя есть более новая версия кукбука, она
        доставляется»).

        НЕ отдельный цикл планировщика: у документа нет собственного расписания,
        он едет пассажиром на уже состоявшемся пробуждении канала. Отдельный
        цикл означал бы ещё один тик, ещё одну строку в UI и ещё один повод
        разбудить машину — ради файла, который меняется реже всех остальных
        артефактов.

        Отказ здесь НЕ роняет несущую операцию: не приехала инструкция — это не
        повод объявить неудачей синхронизацию паттернов или проверку релиза,
        которые уже отработали. Исход оседает в `state.cookbook` и виден в UI.
        Тихое применение здесь законно в любом режиме обновлений: документ ничего
        не подменяет в поставке и не требует перезапуска (правило SECURITY.md §4.2
        «исполняемый код без человека — только в режиме `auto`» касается кода).
        """
        try:
            return cookbook.sync(session.client, self._state, session.ctx)
        except Exception as exc:  # noqa: BLE001
            # Ловим ШИРОКО сознательно. Несущая операция (синхронизация паттернов,
            # проверка релиза) к этому моменту УЖЕ отработала и её результат уже
            # в руках у вызывающего; уронить его из-за попутчика значило бы
            # превратить «не приехала инструкция» в «не синхронизировались
            # паттерны». Сюда попадает не только `CompanionError`/`OSError`, но и
            # любой отказ транспорта, который канал не предвидел.
            self._state.mark("cookbook", "error", str(exc))
            self._state.save()
            return {"applied": False, "reason": "error", "detail": str(exc)}

    def _begin_wake(self) -> None:
        """Новое пробуждение планировщика — сбрасывает счётчик попутчиков.

        Ограничение «один проход очереди находок» относится к ПРОБУЖДЕНИЮ, а не к
        жизни процесса: иначе диспетчер, проживший неделю, разгрузил бы очередь
        ровно один раз. Зовётся под `self._run_lock` — и `run_due`, и `run_cycle`
        берут его до любой работы.
        """
        self._wake_token += 1

    def _sync_candidates(self, settings) -> Optional[dict]:
        """Обратный проход: разгрузка локальной очереди находок вендору («автоматический flush очереди сабмишенов»).

        Тем же попутчиком, что кукбук, и по той же причине: у очереди нет
        собственного расписания, она едет на уже состоявшемся пробуждении
        канала. Отдельный цикл означал бы ещё один тик, ещё одну строку в UI и
        ещё один повод разбудить машину — ради очереди, которая чаще всего
        пуста.

        Направление при этом ПРОТИВОПОЛОЖНОЕ всему остальному каналу, и это
        единственное место, где Companion что-то ОТПРАВЛЯЕТ. Сеть трогает не
        он: он просит поставку (`bpmkit setup outbox-flush`) разгрузить
        очередь, которой она владеет, — см. докстринг `candidates.py`, почему
        читать `~/.bpmkit/outbox/` отсюда своими руками нельзя.

        Отказ здесь НЕ роняет несущую операцию — ровно как у кукбука: не
        уехали находки — не повод объявить неудачей синхронизацию паттернов
        или проверку релиза, которые уже отработали.

        ОДИН ПРОХОД ЗА ПРОБУЖДЕНИЕ. Попутчик висит на ДВУХ несущих
        циклах — паттернах и релизах, — и когда сроки обоих наступают в одну
        секунду (после старта диспетчера это ровно так: первый тик общий),
        поставку просили разгрузить очередь ДВАЖДЫ. Цена двойного прохода не
        косметическая: это два запуска внешнего процесса CLI и две серии
        сетевых попыток по ОДНИМ И ТЕМ ЖЕ письмам — с точки зрения приёмника
        неотличимо от повтора, с точки зрения пользователя — лишняя минута
        тика. Второй вызов в пределах пробуждения возвращает исход первого с
        пометкой `reused`: вернуть `None` или пустой словарь было бы хуже
        дефекта — в состоянии и в UI появился бы «пустой» результат цикла,
        неотличимый от «очередь не разгружалась вовсе».
        """
        if self._candidates_wake_token == self._wake_token:
            previous = dict(self._candidates_outcome or {})
            previous["reused"] = True
            return previous

        self._candidates_wake_token = self._wake_token
        try:
            outcome = candidates.flush(self._state, settings)
        except Exception as exc:  # noqa: BLE001
            # Широко и сознательно, по той же причине, что в `_sync_cookbook`.
            self._state.mark("candidates", "error", str(exc))
            self._save_state()
            outcome = {"flushed": False, "reason": "error", "detail": str(exc)}
        self._candidates_outcome = dict(outcome) if isinstance(outcome, dict) else outcome
        return outcome

    # -- счётчик библиотеки паттернов на сервере ---------------------------------------
    def _reconcile_index(self, session, stats: dict) -> dict:
        """Сверка индекса паттернов с сервером (и докачка при расхождении).

        Не больше одной сверки одновременно (`_index_lock`); исключения не выходят —
        `patterns.reconcile_index` сама превращает любой отказ в статус.
        """
        with self._index_lock:
            try:
                return patterns.reconcile_index(
                    session.client, session.ctx, stats,
                    previous=self._state.patterns.get("index_sync"))
            except Exception as exc:  # noqa: BLE001 - страховка: сверка best-effort
                return patterns.index_status_from_error(
                    exc, self._state.patterns.get("index_sync"))

    def _stats_with_session(self, session) -> dict:
        """Счётчик библиотеки на сервере и сверка индекса попутно с тиком/действием,
        уже под замком прогонов.

        Сбой счётчика или сверки не роняет ни тик, ни действие: отказ превращается в
        статус («нет связи»/«лицензия не активна»/«устарел»/«не опубликован»).
        Возвращается счётчик с вложенным статусом сверки (`index`).
        """
        try:
            stats = patterns.fetch_stats(session.client)
        except Exception as exc:  # noqa: BLE001 - попутный запрос, best-effort
            stats = patterns.stats_from_error(exc)
        index = self._reconcile_index(session, stats)
        self._state.patterns["server"] = stats
        self._state.patterns["index_sync"] = index
        self._stats_at = self._monotonic()
        self._save_state()
        return dict(stats, index=index_sync_summary(index))

    def _fetch_stats_unlocked(self) -> tuple:
        """Резолв контекста, запрос счётчика и сверка индекса БЕЗ замка прогонов
        (фоновый поток). → `(stats, index_sync)`."""
        try:
            settings = self.settings()
            if not bool(getattr(settings, "enabled", False)):
                stats = {"status": "disabled", "detail": "канал обновлений выключен",
                         "checked_at": None}
                return stats, {"status": "disabled", "detail": stats["detail"]}
            session = self._session(settings)
        except Exception as exc:  # noqa: BLE001 - фоновый поток не имеет права умереть
            return (patterns.stats_from_error(exc),
                    patterns.index_status_from_error(
                        exc, self._state.patterns.get("index_sync")))
        try:
            stats = patterns.fetch_stats(session.client)
        except Exception as exc:  # noqa: BLE001
            stats = patterns.stats_from_error(exc)
        return stats, self._reconcile_index(session, stats)

    def _refresh_stats_background(self) -> None:
        stats, index = self._fetch_stats_unlocked()
        self._stats_at = self._monotonic()
        if self._run_lock.acquire(timeout=STATS_LOCK_WAIT_SEC):
            try:
                self._state.patterns["server"] = stats
                self._state.patterns["index_sync"] = index
                self._save_state()
            finally:
                self._run_lock.release()
        else:
            # Замок занят длинным тиком: ключи уже существуют, замена значения атомарна;
            # на диск результат попадёт с ближайшим сохранением состояния.
            self._state.patterns["server"] = stats
            self._state.patterns["index_sync"] = index

    def patterns_stats(self, *, refresh: bool = True, force: bool = False,
                       wait: float = 0.0) -> dict:
        """Счётчик библиотеки паттернов на сервере и статус сверки индекса для окна
        «Обновления» — без ожидания сети.

        Отдаёт последнее известное значение (с готовой строкой `line` и статусом сверки
        индекса `index`) и, если оно устарело, запускает в фоновом потоке запрос счётчика
        и сверку индекса с докачкой (не больше одного потока одновременно).
        `refreshing` — фоновый запрос ещё идёт; UI перечитает значение чуть позже.
        `wait` — сколько секунд подождать фоновый запрос (CLI и тесты; UI передаёт 0).
        """
        with self._stats_guard:
            thread = self._stats_thread
            inflight = thread is not None and thread.is_alive()
            stale = (force or self._stats_at is None
                     or self._monotonic() - self._stats_at > STATS_FRESH_SEC)
            if refresh and stale and not inflight:
                thread = threading.Thread(target=self._refresh_stats_background,
                                          name="companion-patterns-stats", daemon=True)
                self._stats_thread = thread
                thread.start()
                inflight = True
        if inflight and wait > 0 and thread is not None:
            thread.join(wait)
            inflight = thread.is_alive()
        block = dict(self._state.patterns.get("server") or {})
        block["line"] = patterns.stats_line(block)
        block["index"] = index_sync_summary(self._state.patterns.get("index_sync"))
        block["refreshing"] = bool(inflight)
        return block

    def _run_patterns(self, session, settings) -> dict:
        result = patterns.sync(session.client, self._state, session.ctx, settings)
        if isinstance(result, dict):
            result["stats"] = self._stats_with_session(session)
            result["cookbook"] = self._sync_cookbook(session)
            result["candidates"] = self._sync_candidates(settings)
        return result

    def _run_releases(self, session, settings) -> dict:
        """Проверка релиза и дальше — по режиму обновлений (`companion.update_mode`).

        * `auto` — найденная версия уходит в `autoupdate.execute`: политика (кольцо,
          пауза издателя, плохая версия, установка «для всех пользователей»), подготовка
          подписанного артефакта и его установка. Это ЕДИНСТВЕННЫЙ путь, которым
          планировщик доходит до `releases.apply_installer`/`releases.apply_staged`;
          прямых вызовов отсюда нет и быть не должно (регресс-тест подменяет обе функции
          и проверяет, что их зовёт только `autoupdate` и только в режиме `auto`).
          Ошибки подготовки и установки исход цикла не роняют — они в `result["auto"]`.
        * `notify` — проверка и подготовка в фоне; установка — кнопкой человека.
          Подготовленный файл лежит в стейджинге, ничего в поставке не тронуто.
        * `off` — сюда не доходит: цикл выключен (`_enabled`).

        `requires_installer` гасит подготовку бинаря ТЕМ ЖЕ способом, что и
        `available` — условием, а не исключением. `releases.stage` и сама отказала бы
        typed-ошибкой, но она НЕ retriable (`errors.KIND_TITLES`), и просочись это
        исключение сюда, `_execute` пометил бы весь цикл `releases` остановленным
        (`runtime.halted`) — то есть заодно заглушил бы и саму ПРОВЕРКУ обновлений,
        которая тут ни при чём и обязана продолжать тикать (мало ли, издатель снимет
        флаг с этой версии или выпустит другую, без него).
        """
        try:
            releases.prune_stale_installer_staged(self._state, session.ctx)
        except Exception:  # noqa: BLE001 - уборка записи не должна ронять цикл
            pass
        mode = _update_mode(settings)
        # CLI из задачи Планировщика мог уже поставить версию или пометить её плохой:
        # проверка считает «есть ли обновление» по свежему состоянию, а не по памяти.
        self._sync_auto_state()
        check = releases.check(session.client, self._state, session.ctx)
        staged = None
        installer = None
        auto = None
        if mode == "auto":
            auto = autoupdate.execute(self._state, session, settings, trigger="hub",
                                      check=check)
        elif mode == "notify" and check.get("available"):
            wanted = str(check.get("latest") or check.get("target") or "")
            if not check.get("requires_installer"):
                with self._tracking("release", wanted) as settle:
                    staged = releases.stage(session.client, self._state, session.ctx,
                                            check.get("target") or "latest")
                    settle(staged)
            else:
                # версия ставится установщиком — заранее скачиваем и проверяем ЕГО
                # (не запускаем: в режиме `notify` запуск — только кнопкой человека).
                with self._tracking("installer", wanted) as settle:
                    installer = self._stage_installer_quietly(session, check)
                    settle(installer)
        return {"check": check, "staged": staged, "installer": installer, "auto": auto,
                "hub": self._check_hub_quietly(session),
                "cookbook": self._sync_cookbook(session),
                "candidates": self._sync_candidates(settings)}

    def _check_hub_quietly(self, session) -> dict:
        """проверка новой версии диспетчера попутно с проверкой MCP.

        Раньше канал диспетчера проверялся ТОЛЬКО отдельным действием `check_hub`,
        которого ни «Проверить обновления», ни плановый тик не вызывали: у клиента
        диспетчер оставался версией первой установки, а окно писало «последняя».
        Только проверка (без скачивания): exe -- `/meta` канала hub, pip -- PyPI.
        Сбой не роняет проверку MCP -- он записывается в состояние канала hub."""
        try:
            if hub_channel.is_frozen_hub():
                return hub_channel.check_hub(session.client, self._state, "latest")
            return hub_channel.check_hub_pypi(self._state)
        except Exception as exc:  # noqa: BLE001 - попутная проверка не роняет основную
            try:
                self._state.mark("hub", "error", str(exc))
                self._state.save()
            except Exception:  # noqa: BLE001
                pass
            return {"error": str(exc)}

    # -- фоновая подготовка найденной версии -------------------------
    def background_stage(self) -> Optional[dict]:
        """Снимок идущего (или последнего) скачивания либо `None` (см. `staging`).

        Замка прогонов не берёт: статус обязан отвечать мгновенно, пока идёт скачивание."""
        return staging.snapshot(self.state_path)

    def _tracking(self, kind: str, version: str):
        return staging.tracking(self.state_path, kind, version, self._wallclock)

    def _staging_reply(self) -> Optional[dict]:
        running = staging.snapshot(self.state_path)
        if running and running.get("running"):
            return {"reason": "staging_in_progress", "staging": running}
        return None

    def wait_background_stage(self, timeout: float = 30.0) -> Optional[dict]:
        """Дождаться конца фоновой подготовки (CLI и тесты; окно не ждёт)."""
        thread = getattr(self, "_bg_stage_thread", None)
        if thread is not None:
            thread.join(timeout)
        return self.background_stage()

    def _start_background_stage(self, session, check: dict) -> dict:
        wanted = str(check.get("latest") or check.get("target") or "")
        kind = "installer" if check.get("requires_installer") else "release"
        info = staging.begin(self.state_path, kind, wanted, self._wallclock())
        if info is None:
            return staging.snapshot(self.state_path)
        thread = threading.Thread(target=self._background_stage_job,
                                  args=(session, check, info, kind),
                                  name="companion-bg-stage", daemon=True)
        self._bg_stage_thread = thread
        thread.start()
        return dict(info)

    def _start_background_download(self, action: str, version: Optional[str]) -> dict:
        """Ручное «Скачать»/«Скачать установщик» в фоновом потоке: запрос отвечает сразу,
        ход и исход -- в `status()["staging"]`, как у скачивания после проверки."""
        kind = "installer" if action == "stage_installer" else "release"
        wanted = version if version and version != "latest" else str(
            self._state.releases.get("known_latest") or "")
        info = staging.begin(self.state_path, kind, wanted, self._wallclock())
        if info is None:
            return {"reason": "staging_in_progress",
                    "staging": staging.snapshot(self.state_path)}
        thread = threading.Thread(target=self._background_download_job,
                                  args=(action, version, info),
                                  name="companion-bg-stage", daemon=True)
        self._bg_stage_thread = thread
        thread.start()
        return {"reason": "staging_started", "staging": dict(info)}

    def _background_download_job(self, action: str, version: Optional[str], info: dict) -> None:
        error = None
        try:
            with self._run_lock:
                outcome = self._run_action_locked(action, self.settings(), version=version,
                                                  trigger=None)
            if isinstance(outcome, dict):
                info["reason"] = outcome.get("reason")
                info["version"] = str(outcome.get("version") or info["version"])
        except CompanionError as exc:
            error = exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - фоновый поток не имеет права умереть молча
            error = {"kind": "unknown", "detail": f"{type(exc).__name__}: {exc}"}
        finally:
            info["error"] = error
            staging.finish(self.state_path, info, self._wallclock())

    def _background_stage_job(self, session, check: dict, info: dict, kind: str) -> None:
        error = None
        try:
            # Замок прогонов: тот же порядок, что у прежней подготовки внутри запроса, —
            # состояние на диске одно. Ждёт, пока `run_action("check_update")` вернёт ответ.
            with self._run_lock:
                self._sync_auto_state()
                if kind == "installer":
                    outcome = self._stage_installer_quietly(session, check)
                    if isinstance(outcome, dict) and outcome.get("error"):
                        error = outcome["error"]
                else:
                    releases.stage(session.client, self._state, session.ctx,
                                   check.get("target") or "latest")
        except CompanionError as exc:
            error = exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - фоновый поток не имеет права умереть молча
            error = {"kind": "unknown", "detail": f"{type(exc).__name__}: {exc}"}
        finally:
            info["error"] = error
            staging.finish(self.state_path, info, self._wallclock())
            self._save_state()

    def _stage_installer_quietly(self, session, check: dict) -> Optional[dict]:
        """Попутная подготовка установщика без права уронить проверку.

        Проверка релиза — главное: её результат (номер новой версии) обязан дойти до
        человека, даже если установщик не опубликован или не скачался. Поэтому любой
        отказ канала здесь превращается в запись в результате, а не в исключение (то же
        рассуждение, что у пропуска `requires_installer` в `_run_releases`)."""
        wanted = str(check.get("latest") or "")
        # Установщик — строго той версии, о которой сказала проверка релиза: «latest»
        # канала установщика мог уйти вперёд/отстать, и предпросмотр «MCP A→B» врал бы.
        target = wanted or check.get("target") or "latest"
        existing = releases.installer_status(self._state)["staged"]
        if existing is not None and wanted and str(existing.get("version") or "") == wanted:
            return dict(existing, reason="installer_already_staged")
        try:
            return releases.stage_installer(session.client, self._state, session.ctx,
                                            target)
        except CompanionError as exc:
            return {"error": exc.to_dict(), "reason": exc.kind}
        except Exception as exc:  # noqa: BLE001 - попутный шаг не роняет проверку релиза
            return {"error": {"kind": "unknown", "detail": f"{type(exc).__name__}: {exc}"},
                    "reason": "unknown"}

    def _run_revocations(self, session, settings) -> dict:
        return revocations.refresh(session.client, self._state, session.ctx)

    def _dispatch(self, cycle: str, session: _Session, settings) -> dict:
        if cycle == "patterns":
            return self._run_patterns(session, settings)
        if cycle == "releases":
            return self._run_releases(session, settings)
        return self._run_revocations(session, settings)

    def _status_from_state(self, cycle: str) -> tuple:
        block = self._state.data.get(cycle) or {}
        status = str(block.get("last_status") or "")
        detail = str(block.get("last_detail") or "")
        # `never` (и любое неизвестное значение) до сюда доходит только если функция цикла
        # вернулась успешно, но состояние не пометила — считаем это успехом, а не сбоем.
        return (status if status in _KNOWN_STATUSES else "ok"), detail

    def _state_stamp(self, cycle: str) -> tuple:
        """Отпечаток последнего исхода цикла в состоянии.

        Нужен, чтобы отличить «цикл пометил состояние сам» от «не пометил». Метка времени
        в состоянии секундной точности, поэтому одного её сравнения мало — в отпечаток
        входят ещё статус и текст.
        """
        block = self._state.data.get(cycle) or {}
        key = "last_run_at" if cycle == "patterns" else "last_check_at"
        return (block.get(key), block.get("last_status"), block.get("last_detail"))

    def _save_state(self) -> None:
        """Сохранение состояния, которое не может стать второй ошибкой поверх первой."""
        try:
            self._state.save()
        except OSError as exc:
            self._last_error = f"состояние канала не сохранено: {exc}"

    def _fail(self, cycle: str, exc: CompanionError) -> dict:
        """Отказ цикла → запись в состояние (+ блокировка, если повтор бессмыслен).

        Исключение наружу не поднимается: тик, который умеет упасть, однажды уронит поток,
        и канал молча перестанет работать целиком. Наружу — только `status()`.
        """
        detail = exc.detail or str(exc)
        self._state.mark(cycle, "error", f"{exc.title()}: {detail}" if detail else exc.title())
        self._state.data[cycle]["last_error_kind"] = exc.kind
        self._save_state()
        runtime = self._runtime[cycle]
        if not exc.retriable:
            runtime.halted = True
            runtime.halt_reason = exc.title()
        _, state_detail = self._status_from_state(cycle)
        return _outcome(cycle, "error", state_detail, error=exc.to_dict(),
                        halted=runtime.halted)

    def _execute(self, cycle: str, session: _Session, settings) -> dict:
        """Один прогон цикла с полным разбором исходов. Не бросает наружу ничего."""
        before = self._state_stamp(cycle)
        try:
            result = self._dispatch(cycle, session, settings)
        except NotModified as exc:
            # 304 — штатное «у вас уже актуальная версия». Модули циклов ловят его сами,
            # но `NotModified` — не-retriable по таблице `KIND_TITLES`, и просочись он
            # сюда как обычная ошибка, цикл встал бы намертво из-за УСПЕШНОГО исхода.
            self._state.mark(cycle, "ok", exc.title())
            self._save_state()
            return _outcome(cycle, "ok", exc.title())
        except CompanionError as exc:
            return self._fail(cycle, exc)
        except Exception as exc:  # noqa: BLE001 - см. докстринг `_fail`
            # Незнакомое исключение (битый диск, чужая библиотека) приводится к тому же
            # типизированному виду: у UI один разбор исходов, а не два.
            return self._fail(cycle, ChannelError(
                f"Непредвиденный сбой цикла «{cycle}»", kind="unknown",
                detail=f"{type(exc).__name__}: {exc}"))
        if self._state_stamp(cycle) == before and before[1] != "ok":
            # Цикл вернулся успешно, но состояние не пометил (штатные модули помечают
            # всегда — это страховка от будущего цикла, который забудет). Снять прошлый
            # отказ обязаны мы: иначе UI показывал бы ошибку ПОСЛЕ успешного тика, и
            # пользователь чинил бы то, что уже починилось.
            self._state.mark(cycle, "ok", "")
            self._save_state()
        status, detail = self._status_from_state(cycle)
        return _outcome(cycle, status, detail, result=result)

    # -- публичные прогоны --------------------------------------------------------------
    def run_cycle(self, cycle: str, *, force: bool = False) -> dict:
        """Прогнать один цикл немедленно.

        `force=True` — ручное действие человека из UI: оно сильнее флага `enabled` самого
        цикла и снимает блокировку. Обоснование: `enabled` — это про РАСПИСАНИЕ («ходить ли
        по таймеру»), а не про запрет операции; безопасность релизов держится не на нём, а
        на fail-closed проверке подписи внутри `releases.stage`, которую force не отключает
        и отключить не может. А вот главный рубильник `settings.enabled` force НЕ
        перебивает: «канал выключен» обязано означать ровно это, иначе выключить его
        по-настоящему нельзя.
        """
        cycle = self._require_cycle(cycle)
        settings = self.settings()
        with self._run_lock:
            now = self._monotonic()
            # Срок сдвигается в любом случае, включая отказ: иначе ручной прогон оставил бы
            # цикл «просроченным», и фоновый поток немедленно повторил бы ту же работу.
            self._begin_wake()
            self._schedule(cycle, settings, now)
            return self._run_one(cycle, settings, session=None, force=force)

    def _tick_fingerprint(self, settings) -> str:
        """Отпечаток окружения для `tick_memory`: CLI (путь, размер, mtime файла),
        версии диспетчера и канала, настройки канала. Без запуска процессов."""
        try:
            cli = context.find_cli(settings) or []
        except Exception:  # noqa: BLE001 - отпечаток не вправе ронять старт/тик
            cli = []
        return tick_memory.fingerprint(cli, self._settings_key,
                                       versions=(_hub_version, __version__))

    def _remember_ticks(self, settings, results: dict) -> None:
        """Запомнить исходы плановых тиков (см. `tick_memory`). Best-effort."""
        if not results:
            return
        try:
            fingerprint = self._tick_fingerprint(settings)
            at = self._wallclock()
            for cycle, outcome in results.items():
                tick_memory.record(self._ticks_path, cycle, at=at, outcome=outcome,
                                   fingerprint_value=fingerprint)
        except Exception as exc:  # noqa: BLE001 - память о тике не вправе ронять тик
            self._last_error = f"память о тиках не сохранена: {type(exc).__name__}: {exc}"

    def run_due(self) -> dict:
        """Прогнать все циклы, у которых наступил срок, в порядке `RUN_ORDER`.

        Возвращает `{"order": [...], "results": {cycle: <исход>}, "context": {...}}`.
        Контекст резолвится ОДИН раз и только если есть кому его использовать: при всех
        выключенных циклах пробуждение не должно запускать CLI впустую.

        Перед циклами — проверка автоотката (не чаще `HOUSEKEEPING_INTERVAL_SEC`): если
        она откатила версию, исход лежит в `report["housekeeping"]`.
        """
        settings = self.settings()
        with self._run_lock:
            self._begin_wake()
            now = self._monotonic()
            housekeeping = None
            if now >= self._housekeeping_at:
                self._housekeeping_at = now + HOUSEKEEPING_INTERVAL_SEC
                housekeeping = self._auto_housekeeping(trigger="hub")
            due = [cycle for cycle in RUN_ORDER if self._runtime[cycle].deadline <= now]
            for cycle in due:
                self._schedule(cycle, settings, now)

            runnable = [cycle for cycle in due
                        if self._enabled(settings, cycle) and not self._runtime[cycle].halted]
            session = None
            session_error: Optional[CompanionError] = None
            if runnable:
                try:
                    session = self._session(settings)
                except CompanionError as exc:
                    # Контекста нет — это НЕ смерть пробуждения: каждый цикл честно
                    # помечается своей причиной (`context_unavailable`/`no_license`), а
                    # поток продолжает жить.
                    session_error = exc
                    self._context_ok = False
                    self._context_detail = exc.title()
                except Exception as exc:  # noqa: BLE001 - поток не имеет права умереть
                    session_error = ChannelError(
                        "Лицензионный контекст не получен", kind="context_unavailable",
                        detail=f"{type(exc).__name__}: {exc}")
                    self._context_ok = False
                    self._context_detail = session_error.title()

            results = {}
            for cycle in due:
                results[cycle] = self._run_one(cycle, settings, session=session,
                                               session_error=session_error)
            self._remember_ticks(settings, results)
            report = {
                "order": list(due),
                "results": results,
                "context": {"ok": self._context_ok, "detail": self._context_detail},
            }
            if housekeeping is not None:
                report["housekeeping"] = housekeeping
            return report

    # -- автоматическое обновление ---------------------------------------------------------
    def _sync_auto_state(self) -> None:
        """Общие ключи — с диска (см. `_AUTO_STATE_KEYS`)."""
        try:
            self._state.refresh_shared()
        except Exception:  # noqa: BLE001 - чтение состояния best-effort
            pass

    def _auto_housekeeping(self, *, trigger: str = "") -> Optional[dict]:
        """Автооткат и подтверждение автоматической установки. Без сети, без контекста.

        Возвращает исход отката (`rolled_back`/`waiting`/`skipped`) или `None`. Сбой здесь
        не роняет пробуждение — он уходит в `last_error` статуса.
        """
        self._sync_auto_state()
        try:
            rolled = autoupdate.maybe_rollback(self._state, trigger=trigger)
            if rolled is not None:
                return rolled
            autoupdate.reconcile_pending(self._state)
        except Exception as exc:  # noqa: BLE001 - фоновый поток не имеет права умереть
            self._last_error = f"проверка автоотката: {type(exc).__name__}: {exc}"
        return None

    def _auto_update(self, settings, *, trigger: str) -> dict:
        """`run_action("auto_update")`: автооткат → настройки → контекст → `autoupdate.execute`.

        Исход — всегда словарь `{ok, decision, reason, version, current, artifact}`:
        вызывающий — задача Планировщика без человека рядом, и типизированное исключение
        ей показать некому. Отказ контекста (нет лицензии, нет CLI) — тоже исход.
        """
        try:
            self._state.reload()
        except Exception:  # noqa: BLE001 - чтение состояния best-effort
            pass
        rolled = self._auto_housekeeping(trigger=trigger)
        if rolled is not None:
            return rolled
        # Второй запуск при идущем (жив установщик или замок у другого процесса) — выйти
        # сразу, до лицензионного контекста и сети: «уже идёт».
        try:
            busy = autoupdate.busy_payload(self._state, trigger=trigger)
        except Exception:  # noqa: BLE001 - проверка занятости best-effort
            busy = None
        if busy is not None:
            return busy
        pre = autoupdate.precheck(settings, trigger=trigger)
        if pre is not None:
            return pre
        try:
            session = self._session(settings)
        except CompanionError as exc:
            self._context_ok = False
            self._context_detail = exc.title()
            return autoupdate.error_payload(exc, trigger=trigger)
        except Exception as exc:  # noqa: BLE001 - исход, а не исключение
            self._context_ok = False
            return autoupdate.error_payload(ChannelError(
                "Лицензионный контекст не получен", kind="context_unavailable",
                detail=f"{type(exc).__name__}: {exc}"), trigger=trigger)
        try:
            return autoupdate.execute(self._state, session, settings, trigger=trigger)
        except CompanionError as exc:
            return autoupdate.error_payload(exc, trigger=trigger)
        except Exception as exc:  # noqa: BLE001 - исход, а не исключение
            return autoupdate.error_payload(ChannelError(
                "Непредвиденный сбой автоматического обновления", kind="unknown",
                detail=f"{type(exc).__name__}: {exc}"), trigger=trigger)

    def _run_one(self, cycle: str, settings, *, session: Optional[_Session],
                 session_error: Optional[CompanionError] = None,
                 force: bool = False) -> dict:
        """Общая часть `run_cycle` и `run_due`: проверки, затем выполнение."""
        runtime = self._runtime[cycle]
        if not bool(getattr(settings, "enabled", False)):
            return _outcome(cycle, "disabled", "Канал обновлений выключен в настройках")
        if not self._enabled(settings, cycle) and not force:
            return _outcome(cycle, "disabled", "Цикл выключен в настройках")
        if force:
            runtime.clear_halt()
        if runtime.halted:
            return _outcome(cycle, "halted", runtime.halt_reason, halted=True)
        if session_error is not None:
            return self._fail(cycle, session_error)
        if session is None:
            try:
                session = self._session(settings)
            except CompanionError as exc:
                self._context_ok = False
                self._context_detail = exc.title()
                return self._fail(cycle, exc)
            except Exception as exc:  # noqa: BLE001 - см. докстринг `_fail`
                self._context_ok = False
                self._context_detail = "лицензионный контекст не получен"
                return self._fail(cycle, ChannelError(
                    "Лицензионный контекст не получен", kind="context_unavailable",
                    detail=f"{type(exc).__name__}: {exc}"))
        return self._execute(cycle, session, settings)

    def run_action(self, action: str, *, version: Optional[str] = None,
                   trigger: Optional[str] = None, background: bool = False) -> dict:
        """Явное действие человека (кнопка UI, команда CLI) или автоматическое обновление.

        Отдельный вход, а не `run_cycle`, потому что `apply_update`, `rollback` и прочие
        `apply_*` планировщик напрямую не зовёт — без человека их вызывает только
        `autoupdate` в режиме `auto` (`SECURITY.md` §4.2, «Тихое применение»), — а
        `stage_update` умеет адресоваться к конкретной версии. `clear_bad_versions` —
        снять запрет автоматики с плохих версий (локально, без контекста).

        `auto_update` (`trigger` — `logon`/`schedule`/`manual`/`hub`/`exit`, по умолчанию
        `manual`) — вход задачи Планировщика через CLI BPMkit: тот же путь, что у цикла
        релизов в режиме `auto` (`autoupdate.execute`), плюс автооткат. Он единственный не
        бросает исключений — исход всегда словарь (см. `_auto_update`); `trigger` прочим
        действиям не нужен и ими игнорируется. Ошибки отсюда, в отличие от
        тика, поднимаются наверх типизированным `CompanionError`: их читает человек,
        который прямо сейчас смотрит на результат своей команды.

        Порядок проверок у локальных действий обратный привычному: сперва «есть ли что
        применять/куда откатываться» и только потом резолв контекста. Иначе человек без
        подготовленного обновления получал бы жалобу на отсутствие CLI BPMkit — правдивую,
        но не имеющую отношения к его вопросу.

        `background` — только для `stage_update` и `stage_installer`: скачивание идёт в
        фоновом потоке, ответ сразу (`staging_started`), отказ — в `status()["staging"]`.
        Без него (CLI) действие ждёт конца скачивания и бросает отказ наверх.

        Главный рубильник `settings.enabled` здесь НЕ проверяется, в отличие от
        `run_cycle`. Он гасит расписание и кнопки UI (`available_actions`), но не должен
        запрещать ручной запуск из CLI: выключенный канал обязан оставаться диагностируемым
        — иначе на вопрос «почему не работает» нельзя ответить, не включив его сначала.
        """
        if action not in ACTIONS:
            raise ValueError(f"неизвестное действие канала: {action!r}")
        # Идёт скачивание (фон, плановый цикл, `auto`, кнопка «Скачать») — оно держит замок
        # прогонов, поэтому действие отвечает сразу, а окно показывает ход. `auto_update` —
        # вход задачи Планировщика без человека: он по-прежнему ждёт своей очереди.
        if background and action in ("stage_update", "stage_installer"):
            return self._start_background_download(action, version)
        settings = self.settings()
        if action == "auto_update":
            self._run_lock.acquire()
        else:
            while True:
                reply = self._staging_reply()
                if reply is not None:
                    return reply
                if self._run_lock.acquire(timeout=LOCK_POLL_SEC):
                    break
        try:
            return self._run_action_locked(action, settings, version=version, trigger=trigger)
        finally:
            self._run_lock.release()

    def _run_action_locked(self, action: str, settings, *, version: Optional[str],
                           trigger: Optional[str]) -> dict:
        # Общие ключи состояния — с диска: действие человека (откат, установка) должно
        # видеть, что уже сделал CLI из задачи Планировщика.
        self._sync_auto_state()
        if action == "auto_update":
            return self._auto_update(settings, trigger=str(trigger or "manual"))
        if action == "clear_bad_versions":
            return autoupdate.clear_bad_versions(self._state, version=version)
        if action == "apply_update":
            if releases.staged_info(self._state) is None:
                raise ChannelError(
                    "Подготовленного обновления нет — сначала выполните подготовку",
                    kind="nothing_staged")
            return releases.apply_staged(self._state, self._session(settings).ctx)
        if action == "rollback":
            if not (self._state.releases.get("history") or []):
                raise ChannelError(
                    "Откатываться не на что: канал ещё не применял обновлений",
                    kind="nothing_to_rollback")
            return releases.rollback(self._state, self._session(settings).ctx,
                                     version=version)
        if action == "apply_installer":
            # «Установить обновление» — ЗАПУСК подготовленного установщика
            #. Сперва «есть ли что ставить», потом контекст — тот
            # же порядок, что у `apply_update`.
            if releases.installer_status(self._state)["staged"] is None:
                raise ChannelError(
                    "Подготовленного установщика нет — сначала нажмите «Проверить "
                    "обновления» (или «Скачать установщик»)",
                    kind="nothing_staged")
            return releases.apply_installer(self._state, self._session(settings).ctx,
                                            target=version)
        if action == "apply_hub":
            # тот же порядок, что apply_installer — «есть ли что
            # применять» раньше контекста лицензии.
            if hub_channel.staged_hub_info(self._state) is None:
                raise ChannelError(
                    "Подготовленного диспетчера нет — сначала нажмите «Проверить "
                    "обновления диспетчера»",
                    kind="nothing_staged")
            return hub_channel.apply_self_update(self._state, self._session(settings).ctx)
        if action == "apply_skills":
            if skills_channel.staged_skills_info(self._state) is None:
                raise ChannelError(
                    "Подготовленных скиллов/плагина нет — сначала нажмите "
                    "«Проверить обновления скиллов»",
                    kind="nothing_staged")
            return skills_channel.apply_skills(self._state, self._session(settings).ctx)
        if action == "check_hub" and not hub_channel.is_frozen_hub():
            # pip-режим проверяется через PyPI, БЕЗ лицензионного
            # конверта — резолв контекста (запуск CLI) здесь только лишний
            # процесс. exe-режим по-прежнему идёт общим путём ниже (сессия).
            return hub_channel.check_hub_pypi(self._state)
        session = self._session(settings)
        if action == "check_hub":
            return hub_channel.check_hub(session.client, self._state, version or "latest")
        if action == "stage_hub":
            with self._tracking("hub", "" if not version or version == "latest" else version):
                return hub_channel.stage_hub(session.client, self._state, session.ctx,
                                             version or "latest")
        if action == "check_skills":
            result = skills_channel.check_skills(session.client, self._state, session.ctx,
                                                 version or "latest")
            # Полный детект клиентов (CLI `setup detect-clients`) — только по
            # ЭТОМУ явному действию, не по пассивному опросу status() (см.
            # докстринг `skills_channel.install_summary_lite`).
            try:
                result["install"] = skills_channel.install_summary(session.ctx)
            except Exception:  # noqa: BLE001 - проверка не должна упасть из-за детекта
                result["install"] = None
            return result
        if action == "stage_skills":
            with self._tracking("skills", "" if not version or version == "latest" else version):
                return skills_channel.stage_skills(session.client, self._state, session.ctx,
                                                   version or "latest")
        if action == "stage_installer":
            with self._tracking("installer", "" if not version or version == "latest" else version) as settle:
                record = releases.stage_installer(session.client, self._state, session.ctx,
                                                  version or "latest")
                settle(record)
                return record
        if action == "sync_patterns":
            result = patterns.sync(session.client, self._state, session.ctx, settings)
            if isinstance(result, dict):
                result["stats"] = self._stats_with_session(session)
                result["cookbook"] = self._sync_cookbook(session)
            return result
        if action == "check_update":
            # «Проверить обновление» = проверка И подготовка найденного.
            # Два раздельных нажатия («проверить», потом «подготовить») были чистой
            # церемонией: ни одно из них не подменяет бинарь — скачанный файл лежит в
            # стейджинге до явного «Применить» (SECURITY.md §4.1). Отдельное действие
            # `stage_update` остаётся рабочим: им адресуются к КОНКРЕТНОЙ версии.
            #
            # найденную версию с `requires_installer` эта опортунистическая
            # подготовка тоже пропускает — БЕЗ исключения, тем же способом, что и
            # планировщик (`_run_releases`). Причина та же: «Проверить обновление» —
            # это в первую очередь ПРОВЕРКА, и её результат (номер новой версии, нотсы)
            # обязан дойти до человека, а не потеряться за отказом попутного стейджа.
            # Явное `stage_update`/`apply_update` эту же версию по-прежнему отклонит
            # typed-ошибкой — см. `releases.stage`/`releases.apply_staged`.
            #
            # подготовка найденной версии (релиз или установщик, до
            # сотен МБ) идёт в ФОНОВОМ потоке, а не внутри этого запроса. Запрос
            # возвращает итог проверки сразу; ход и исход скачивания — в `staging`
            # результата и в `status()["staging"]`, окно показывает их и не держит
            # кнопки. Версия, которую ставит установщик, готовит ЕГО (кнопка
            # «Установить обновление» становится доступна без второго нажатия).
            check = releases.check(session.client, self._state, session.ctx)
            started = None
            if check.get("available"):
                started = self._start_background_stage(session, check)
            result = dict(check)
            result["staged"] = None
            result["installer"] = None
            result["staging"] = started
            result["cookbook"] = self._sync_cookbook(session)
            result["hub"] = self._check_hub_quietly(session)
            # «Проверить» в окне «Обновления» заодно сверяет индекс паттернов с
            # сервером (и докачивает его при расхождении) и обновляет счётчик. Это
            # делается в ФОНЕ (`patterns_stats(force=True)`): докачка индекса не
            # должна держать кнопку; окно перечитывает статус по `refreshing`.
            result["patterns"] = self.patterns_stats(force=True)
            return result
        if action == "stage_update":
            with self._tracking("release", "" if not version or version == "latest" else version):
                return releases.stage(session.client, self._state, session.ctx,
                                      version or "latest")
        return revocations.refresh(session.client, self._state, session.ctx)

    @staticmethod
    def _require_cycle(cycle: str) -> str:
        if cycle not in CYCLES:
            raise ValueError(f"неизвестный цикл канала: {cycle!r} (ожидалось {CYCLES})")
        return cycle

    # -- статус ---------------------------------------------------------------------------
    def _state_summary(self) -> dict:
        """Сводка состояния + версии, которые автоматика не ставит (для окна «Обновления»)."""
        try:
            # живые процессы MCP по маркерам -- окно «Обновления» и чип шапки.
            processes = mcp_runtime.live_processes()
        except Exception:  # noqa: BLE001 - статус не вправе падать из-за маркеров
            processes = None
        summary = self._state.summary(disk_version=self._disk_version(),
                                      mcp_processes=processes)
        block = summary.get("releases")
        if isinstance(block, dict):
            try:
                block["auto_blocked_versions"] = auto_blocked_versions(self._state.releases)
            except (AttributeError, TypeError):
                block["auto_blocked_versions"] = []
        return summary

    def _disk_version(self) -> Optional[str]:
        """Версия поставки по `manifest.json` рядом с найденным CLI либо `None`.

        Дёшево и без запуска процесса: берётся тот же путь, что и в `_context_status` (последний
        известный из контекста либо автодетект), читается один небольшой файл. Не бросает --
        статус не вправе падать из-за диска."""
        try:
            cli = list(self._context_cli)
            if not cli:
                cli = [str(item) for item in (context.find_cli(self.settings()) or [])]
            for item in cli:
                text = str(item or "").strip()
                if not text:
                    continue
                version = releases.manifest_version(text)
                if version and releases.is_numeric_version(version):
                    return version
        except Exception:  # noqa: BLE001
            return None
        return None

    def status(self) -> dict:
        """Карточка канала для `/api/companion/status`, UI и CLI.

        ЗАПРЕТ: Лицензионный конверт сюда не попадает НИКОГДА — ни целиком, ни фрагментом.
        Ответ статуса ходит по HTTP в браузер и оседает в логах; конверт живёт в
        secretstore MCP и наружу не выходит вовсе (регресс-тест проверяет это буквально,
        поиском подстроки в сериализованном ответе).

        Контекст здесь НЕ резолвится: `status()` дёргает поллер UI раз в несколько секунд, а
        резолв — это ЗАПУСК процесса CLI с таймаутом до 30 секунд. Отдаётся последний
        известный исход; пока тиков не было — честное «ещё не запрашивался» плюс дешёвая
        файловая проверка, есть ли вообще рядом CLI.

        Замок прогонов тоже не берётся: статус обязан отвечать мгновенно и во время
        длинного сетевого тика, а чтение состояния под GIL безопасно (только `.get`, без
        итерирования по изменяемым словарям).
        """
        # Настройки читаются СВЕЖИМИ, а не берутся с последнего тика: иначе UI после
        # правки формы до получаса показывал бы старые «включён/интервал», то есть врал бы
        # человеку про его же только что сохранённое решение.
        settings = self.settings()
        running = self.is_running()
        now = self._monotonic()

        cycles = {}
        for cycle in CYCLES:
            runtime = self._runtime[cycle]
            last_status, last_detail = self._status_from_state(cycle)
            block = self._state.data.get(cycle) or {}
            cycles[cycle] = {
                "enabled": self._enabled(settings, cycle),
                "interval_sec": int(self._interval_of(settings, cycle)),
                # Пока планировщик не поднят, следующего запуска не существует — `None`
                # честнее нуля, который читался бы как «прямо сейчас».
                "next_run_in_sec": (max(0.0, round(runtime.deadline - now, 1))
                                    if running else None),
                "last_status": str(block.get("last_status") or "never"),
                "last_detail": last_detail,
                "halted": bool(runtime.halted),
                "halt_reason": runtime.halt_reason,
            }

        return {
            "running": running,
            # Явный признак «выключено средой, а не пользователем»: иначе `running: false`
            # в CI читается как поломка, хотя это осознанный рубильник conftest.py.
            "environment_disabled": environment_disabled(),
            "edition": "companion",
            "companion_version": __version__,
            "settings": settings.to_dict(),
            # настройки канала не прочитаны (битый конфиг, незнакомый режим) —
            # автоматика ведёт себя как `notify`; окно «Обновления» говорит почему.
            "settings_problem": str(getattr(settings, "load_problem", "") or "") or None,
            "state": self._state_summary(),
            "cycles": cycles,
            "context": self._context_status(settings),
            "actions": available_actions(settings, self._state),
            # подготовленный/запущенный установщик — для предпросмотра «MCP A→B,
            # диспетчер C→D» и для страницы, ждущей перезапуска диспетчера установщиком.
            "installer": self._installer_status(),
            # карточки «Диспетчер стендов» и «Скиллы и плагин».
            "hub": self._hub_status(),
            "skills": self._skills_status(),
            "install": self._install_summary(),
            # фоновое скачивание найденной версии: `running`, `kind`, `version`, `error`.
            "staging": self.background_stage(),
            # Сбой вне отдельного цикла (нечитаемый конфиг, отказ диска). Ключ есть всегда
            # и пуст в норме: единственный способ узнать о таком отказе снаружи — статус,
            # потому что фоновый поток не имеет права упасть с ним наружу.
            "last_error": self._last_error,
        }

    def _installer_status(self) -> dict:
        try:
            return releases.installer_status(self._state)
        except Exception:  # noqa: BLE001 - статус не имеет права упасть из-за диска
            return {"staged": None, "launched": None}

    def _hub_status(self) -> dict:
        try:
            return hub_channel.hub_status(self._state)
        except Exception:  # noqa: BLE001 - статус не имеет права упасть из-за диска
            return {"mode": None, "frozen": hub_channel.is_frozen_hub(), "staged": None}

    def self_update_outcome_by_ticket(self, ticket: Optional[str]) -> Optional[dict]:
        """Исход самообновления диспетчера или запуска установщика по билету вкладки
        (`hub_channel.outcome_by_ticket`, `releases.installer_outcome_by_ticket`)."""
        return (hub_channel.outcome_by_ticket(self._state, ticket)
                or releases.installer_outcome_by_ticket(self._state, ticket))

    def _skills_status(self) -> dict:
        try:
            return skills_channel.skills_status(self._state)
        except Exception:  # noqa: BLE001 - статус не имеет права упасть из-за диска
            return {"installed": None, "known_latest": None, "staged": None}

    def _install_summary(self) -> dict:
        """`{app_dir, plugin_dir, clients}` для карточки скиллов — дешёвая версия
        (`skills_channel.install_summary_lite`, БЕЗ резолва лицензии и БЕЗ
        запуска CLI), она же единственная, которую вызывает частый опрос
        `status()`. Полную версию с детектом клиентов через CLI
        (`skills_channel.install_summary`) явное действие получает как часть
        своего собственного отчёта — не отсюда."""
        try:
            return skills_channel.install_summary_lite()
        except Exception:  # noqa: BLE001 - статус не имеет права упасть из-за диска
            return {"app_dir": None, "plugin_dir": None, "clients": []}

    def _context_status(self, settings) -> dict:
        cli = list(self._context_cli)
        if not cli:
            try:
                cli = [str(item) for item in (context.find_cli(settings) or [])]
            except Exception:  # noqa: BLE001 - статус не имеет права упасть из-за путей
                cli = []
        detail = self._context_detail
        if not detail:
            detail = ("лицензионный контекст ещё не запрашивался" if cli else
                      "рядом не найден CLI BPMkit — укажите путь в настройках канала")
        return {"ok": bool(self._context_ok), "detail": detail, "cli": cli}

    # -- жизненный цикл ------------------------------------------------------------------
    def is_running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self) -> None:
        """Поднять фоновый поток (daemon). Повторный вызов — no-op, как у поллера хаба.

        Переменная окружения `STANDKIT_COMPANION_DISABLED` полностью запрещает старт. Она
        нужна не пользователю, а автотестам и CI: конфиг по умолчанию включает цикл
        паттернов, поэтому КАЖДЫЙ хаб, поднятый тестом на машине с установленной платной
        редакцией и живой лицензией, иначе завёл бы настоящий планировщик — и при неудачном
        жребии разброса реально сходил бы к бэкенду издателя посреди прогона тестов.
        Гасить это правкой конфига в каждом тестовом помощнике — договорённость, которую
        забудут; переменная окружения выключает канал одним местом (корневой `conftest.py`).
        """
        if environment_disabled():
            return
        if self.is_running():
            return
        try:
            hub_channel.prune_stale_staged_hub(self._state)
        except Exception:  # noqa: BLE001 - уборка записи не должна ронять старт
            pass
        settings = self.settings()
        now = self._monotonic()
        # Память о тиках прошлых запусков (`tick_memory`): цикл, отработавший недавно
        # при том же окружении, не повторяется сразу после старта — иначе каждый
        # перезапуск хаба платил холодным запуском CLI BPMkit за лицензионный контекст.
        memory = tick_memory.load(self._ticks_path)
        fingerprint = self._tick_fingerprint(settings) if memory else ""
        wall_now = self._wallclock()
        for cycle in CYCLES:
            runtime = self._runtime[cycle]
            interval = self._interval_of(settings, cycle)
            # Разброс ПЕРВОГО тика (см. `STARTUP_SPREAD_SEC`): парк, обновившийся разом,
            # стартует разом, и без этого пришёл бы к издателю одной секундой.
            spread = self._rng.uniform(0.0, min(interval, STARTUP_SPREAD_SEC))
            left = (tick_memory.remaining(memory.get(cycle), fingerprint, interval, wall_now)
                    if memory else None)
            runtime.interval = interval
            runtime.delay = spread + (left or 0.0)
            runtime.deadline = now + runtime.delay
        with self._cond:
            self._stopping = False
            self._poked = False
        self._thread = threading.Thread(target=self._loop, name="bpmkit-companion",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Попросить поток остановиться и подождать его не дольше `timeout`.

        Зовётся из `server_close()` хаба. Поток daemon, поэтому даже застрявший на сетевом
        таймауте тик не удержит процесс — но ждём мы его честно, чтобы не оборвать запись
        состояния на середине.
        """
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def poke(self, cycle: Optional[str] = None) -> None:
        """Не досыпать интервал: прогнать цикл (или все) на ближайшем обороте.

        Заодно СНИМАЕТ блокировку не-retriable отказа — это и есть штатный выход из неё:
        человек нажал «Проверить сейчас», значит он вмешался в то, на что канал жаловался
        (ввёл ключ, поправил путь), и ждёт новой попытки.
        """
        targets = (self._require_cycle(cycle),) if cycle else CYCLES
        now = self._monotonic()
        for name in targets:
            runtime = self._runtime[name]
            runtime.clear_halt()
            runtime.deadline = now
        with self._cond:
            self._poked = True
            self._cond.notify_all()

    def _safe_run_due(self) -> None:
        """`run_due` под страховкой: фоновый поток не имеет права умереть ни от чего.

        Внутренние отказы циклов `run_due` разбирает сам; сюда доходит только то, что
        сломалось вокруг них (чтение конфига, отказ диска при сохранении состояния). Такой
        отказ становится строкой `last_error` в статусе — молчать о нём нельзя, падать
        из-за него тоже.
        """
        try:
            self.run_due()
        except Exception as exc:  # noqa: BLE001 - см. докстринг
            self._last_error = f"{type(exc).__name__}: {exc}"

    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
            self._safe_run_due()
            with self._cond:
                while True:
                    if self._stopping:
                        return
                    if self._poked:
                        self._poked = False
                        break
                    now = self._monotonic()
                    left = self._next_wait(now)
                    if left <= 0:
                        break
                    # Проверка автоотката живёт своим сроком (см. HOUSEKEEPING_INTERVAL_SEC):
                    # наступил — пробуждение без циклов, только локальная проверка.
                    housekeeping_left = self._housekeeping_at - now
                    if housekeeping_left <= 0:
                        break
                    # Шаг ожидания ограничен сверху, чтобы поток замечал остановку и
                    # правку интервала даже при суточном периоде цикла релизов.
                    self._cond.wait(min(MAX_WAIT_STEP_SEC, left, housekeeping_left))


# ======================================================================================
# Фасады
# ======================================================================================
def build_runner(config_path, **kwargs) -> CompanionRunner:
    """Собрать (но НЕ запускать) планировщик канала.

    Отдельная функция нужна вызывающим, которые импортируют пакет мягко: хабу и CLI
    достаточно знать одно имя, а не класс с семью точками расширения. Запуск оставлен
    вызывающему намеренно — хаб поднимает поток только после успешного bind, чтобы при
    неудачном старте не оставить висящий фоновый поток.
    """
    return CompanionRunner(config_path, **kwargs)


def status_snapshot(config_path, *, state_path=None) -> dict:
    """Карточка канала БЕЗ поднятого планировщика — та же форма, что у `status()`.

    Нужна двум вызывающим: хабу, когда канал выключен настройкой (UI обязан показать
    почему, а не пустоту), и CLI `status`, который живёт ровно один вызов. Состояние
    читается с диска, `running` — всегда `False`, сроков следующего запуска нет (их некому
    соблюдать). Отсутствие конфига и состояния — штатная ситуация первого запуска, а не
    ошибка: обе загрузки best-effort.
    """
    return CompanionRunner(config_path, state_path=state_path).status()
