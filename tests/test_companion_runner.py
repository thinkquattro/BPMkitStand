# -*- coding: utf-8 -*-
"""Тесты планировщика канала обновлений: `standkit_companion.runner` и его CLI.

Зачем файл. Планировщик — единственное место канала, где ошибка НИКОГДА не видна сразу:
цикл тикает раз в 30 минут (релизы — раз в сутки), в фоне, без человека рядом. Поэтому
каждое свойство, ради которого он написан именно так, закрыто отдельным регресс-тестом —
иначе его поломка обнаружится не сегодня, а через месяц как «обновления перестали
приезжать»:

* выключенный цикл — не ошибка и НЕ ходит в сеть (иначе «выключил» ничего не значит);
* ручное действие человека сильнее флага расписания, но не сильнее главного рубильника;
* исключение цикла не роняет пробуждение и не роняет поток — соседние циклы отрабатывают;
* не-retriable отказ гасит СВОЙ цикл до вмешательства (повтор 401 каждые 30 минут со
  стороны издателя неотличим от перебора ключа), а `poke()` блокировку снимает;
* порядок пробуждения — отзыв первым: при отозванной лицензии остальные циклы всё равно
  получат 401, и честнее показать причину, а не два невнятных отказа;
* `apply_staged`/`apply_installer` планировщик сам не вызывает: установка без человека
  идёт только через `autoupdate` и только в режиме `auto` (`SECURITY.md` §4.2);
* конверт лицензии не попадает в `status()` (ответ статуса уходит в браузер и в логи);
* джиттер ±10% считается заново на каждый срок (парк клиентов не должен приходить к
  издателю одной секундой), интервал перечитывается из конфига без перезапуска.

Сеть, диск издателя и CLI клиентского MCP не поднимаются: функции циклов подменяются
записывающими заглушками (`Recorder`), время — управляемыми часами, генератор джиттера —
сценарием. Живой поток стартует только там, где предмет теста — сам поток.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from standkit_companion import candidates, cookbook, patterns, releases, revocations, runner
from standkit_companion.errors import ChannelError, ContextUnavailable
from standkit_companion.runner import (
    CompanionRunner,
    available_actions,
    build_runner,
    status_snapshot,
)
from standkit_companion.state import CompanionState
from standkit_hub.config import CompanionCycle, CompanionSettings

ENVELOPE = "BPMKIT1.SEKRETNYJ-KONVERT-LICENZII.podpis"


@pytest.fixture(autouse=True)
def _allow_background_thread(monkeypatch):
    """Снять общий рубильник `STANDKIT_COMPANION_DISABLED` из корневого `conftest.py`.

    Он выключает фоновый планировщик на всём прогоне, чтобы сотня тестов хаба не заводила
    настоящий канал на машине с живой лицензией. Но ЭТОТ файл тестирует сам планировщик —
    здесь поток обязан подниматься. Снимаем переменную точечно, а не убираем из conftest:
    иначе защита исчезнет для всех остальных файлов.
    """
    monkeypatch.delenv(runner.DISABLE_ENV, raising=False)



# --------------------------------------------------------------------------------------
# Подставные соседи
# --------------------------------------------------------------------------------------
class Clock:
    """Управляемые монотонные часы: сроки планировщика обязаны быть проверяемы точно,
    а не «примерно, если тест не тормознул»."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class ScriptedRandom:
    """Генератор джиттера по сценарию: `uniform(a, b)` берёт очередную ДОЛЮ отрезка.

    Возвращать заранее заданное число нельзя: раннер зовёт `uniform` с разными отрезками
    (сдвиг интервала ±10% и разброс первого тика), и доля — единственная форма, годная для
    обоих вызовов.
    """

    def __init__(self, fractions) -> None:
        self.fractions = list(fractions)
        self.calls = 0

    def uniform(self, low: float, high: float) -> float:
        fraction = self.fractions[self.calls % len(self.fractions)]
        self.calls += 1
        return low + (high - low) * fraction


class FakeContext:
    """Лицензионный контекст: каналу нужны только адреса и пути (duck-typing).

    Конверт здесь ЗАВЕДОМО узнаваемая строка — тест «конверта нет в статусе» ищет её
    буквально в сериализованном ответе.
    """

    def __init__(self, tmp_path: Path) -> None:
        self.envelope = ENVELOPE
        self.license_status = "active"
        self.backend_url = "https://backend.example"
        self.mcp_version = "0.305.0"
        self.package_root = str(tmp_path / "mcp")
        self.shipped_patterns_root = str(tmp_path / "mcp" / "references")
        self.override_patterns_root = str(tmp_path / "override")
        self.patterns_env_registered = True
        self.revocations_target = str(tmp_path / "revocations.json")
        self.revocations_env_registered = True
        self.artifact_pubkey = ""
        self.binary_path = str(tmp_path / "mcp" / "bpmkit.exe")
        self.cli = [str(tmp_path / "mcp" / "bpmkit.exe")]
        self.raw = {}


class FakeClient:
    """Транспорт-пустышка: до реальных запросов в этих тестах дело не доходит."""

    def __init__(self) -> None:
        self.calls: list = []


class Recorder:
    """Заглушка функции цикла: журналирует вызовы, при необходимости бросает.

    `raises` — список исходов по порядку вызовов (`None` = успех). Именно список, а не
    один флаг: половина тестов проверяет ВТОРОЙ вызов (после блокировки, после `poke`).
    """

    def __init__(self, name: str, log: list, *, raises=None, result=None) -> None:
        self.name = name
        self.log = log
        self.raises = list(raises or [])
        self.result = result if result is not None else {"cycle": name}
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.log.append(self.name)
        if self.raises:
            exc = self.raises.pop(0)
            if exc is not None:
                raise exc
        return dict(self.result)


def settings_all_on(**overrides) -> CompanionSettings:
    """Настройки со ВСЕМИ включёнными циклами — база большинства тестов.

    Конструктор, а не `from_dict`: тестам нужны короткие интервалы, а `from_dict`
    справедливо поднимает их до минимумов (5 минут / час).
    """
    values = {
        "enabled": True,
        "patterns": CompanionCycle(enabled=True, interval_sec=1800),
        "releases": CompanionCycle(enabled=True, interval_sec=86400),
        "revocations": CompanionCycle(enabled=True, interval_sec=1800),
        "auto_stage_release": False,
        # Режим по умолчанию у тестов этого файла — `notify` (проверка и подготовка, без
        # установки): предмет большинства из них — расписание и разбор исходов, а не
        # автоматическая установка; режим `auto` тесты задают явно.
        "update_mode": "notify",
    }
    values.update(overrides)
    return CompanionSettings(**values)


def make_runner(tmp_path: Path, settings, *, clock=None, rng=None,
                context_resolver=None, client_factory=None,
                wallclock=None) -> CompanionRunner:
    """Раннер на подставных соседях. Настройки читаются из ЯЧЕЙКИ (list), чтобы тест мог
    подменить их на лету — ровно так же, как это делает пользователь в UI."""
    cell = settings if isinstance(settings, list) else [settings]
    return CompanionRunner(
        tmp_path / "standkit-hub.json",
        state_path=tmp_path / "companion-state.json",
        settings_loader=lambda: cell[0],
        context_resolver=context_resolver or (lambda s: FakeContext(tmp_path)),
        client_factory=client_factory or (lambda ctx, s: FakeClient()),
        monotonic=clock or Clock(),
        rng=rng if rng is not None else ScriptedRandom([0.0]),
        wallclock=wallclock,
    )


def patch_cycles(monkeypatch, log, *, patterns_stub=None, releases_check=None,
                 releases_stage=None, revocations_stub=None, cookbook_stub=None,
                 candidates_stub=None):
    """Подмена всех функций циклов сразу.

    Подменяются АТРИБУТЫ модулей (`patterns.sync` и т.д.), потому что раннер зовёт их
    именно так — через модуль, а не по сохранённой ссылке. Это же и проверяется: сохрани
    он ссылку при импорте, ни один из этих тестов не увидел бы своей заглушки.
    """
    stubs = {
        "patterns_sync": patterns_stub or Recorder("patterns", log),
        "releases_check": releases_check or Recorder(
            "releases", log, result={"available": False, "target": "latest"}),
        "releases_stage": releases_stage or Recorder("stage", log),
        "revocations_refresh": revocations_stub or Recorder("revocations", log),
        # GAP-361: кукбук едет пассажиром на паттернах и на проверке релиза, поэтому
        # его заглушка нужна ВЕЗДЕ, где подменяются циклы, — иначе раннер пошёл бы
        # за документом настоящим клиентом, которого в этих тестах нет.
        # В `log` НЕ пишет: порядок несущих циклов — предмет проверок ниже, и
        # попутчик не должен его загромождать.
        "cookbook_sync": cookbook_stub or Recorder(
            "cookbook", [], result={"applied": False, "reason": "up_to_date"}),
        # GAP-260: обратный проход — такой же попутчик, как кукбук, и заглушка
        # ему нужна по той же причине, ПЛЮС по более жёсткой: без неё раннер
        # уходит РЕЗОЛВИТЬ И ЗАПУСКАТЬ настоящий CLI поставки, а это внешний
        # процесс — тик перестаёт укладываться в таймаут `stop()`.
        # В `log` не пишет: порядок несущих циклов — предмет проверок ниже.
        "candidates_flush": candidates_stub or Recorder(
            "candidates", [], result={"flushed": False, "reason": "flushed", "sent": 0}),
    }
    monkeypatch.setattr(patterns, "sync", stubs["patterns_sync"])
    monkeypatch.setattr(releases, "check", stubs["releases_check"])
    monkeypatch.setattr(releases, "stage", stubs["releases_stage"])
    monkeypatch.setattr(revocations, "refresh", stubs["revocations_refresh"])
    monkeypatch.setattr(cookbook, "sync", stubs["cookbook_sync"])
    monkeypatch.setattr(candidates, "flush", stubs["candidates_flush"])
    # проверка диспетчера едет попутчиком на «Проверить обновления» и плановом
    # тике релизов -- заглушка без записи в `log` (как у кукбука), иначе тест ходил бы
    # в настоящий PyPI/бэкенд.
    stubs["hub_check"] = Recorder("hub", [], result={"available": False, "mode": "exe"})
    stubs["hub_check_pypi"] = Recorder("hub_pypi", [], result={"available": False, "mode": "pip"})
    from standkit_companion import hub_channel as _hub_channel
    monkeypatch.setattr(_hub_channel, "check_hub", stubs["hub_check"])
    monkeypatch.setattr(_hub_channel, "check_hub_pypi", stubs["hub_check_pypi"])
    return stubs


# --------------------------------------------------------------------------------------
# 1. Выключенный цикл
# --------------------------------------------------------------------------------------
def test_disabled_cycle_is_status_disabled_and_makes_no_calls(tmp_path, monkeypatch):
    """Выключенный цикл — не ошибка и НЕ повод ходить в сеть.

    Проверяется не только статус, но и то, что лицензионный контекст даже не резолвился:
    резолв — это ЗАПУСК процесса CLI клиентского MCP, и делать его ради цикла, который
    пользователь выключил, значит платить за выключенную функцию.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    resolved: list = []

    def spy_resolver(settings_arg):
        resolved.append(settings_arg)
        return FakeContext(tmp_path)

    settings = settings_all_on(patterns=CompanionCycle(enabled=False, interval_sec=1800))
    runner_obj = make_runner(tmp_path, settings, context_resolver=spy_resolver)

    outcome = runner_obj.run_cycle("patterns")

    assert outcome["status"] == "disabled", "выключенный цикл обязан быть 'disabled', не ошибкой"
    assert outcome["error"] is None, "выключение пользователем — не отказ канала"
    assert stubs["patterns_sync"].calls == 0, "выключенный цикл не должен работать"
    assert resolved == [], "выключенный цикл не должен запускать CLI за лицензией"


# --------------------------------------------------------------------------------------
# 2. force
# --------------------------------------------------------------------------------------
def test_force_runs_disabled_cycle(tmp_path, monkeypatch):
    """`force=True` прогоняет выключенный цикл: ручное действие сильнее РАСПИСАНИЯ.

    Решение осознанное: `enabled` отвечает на вопрос «ходить ли по таймеру», а не «можно ли
    вообще». Безопасность релизов держится не на этом флаге, а на fail-closed проверке
    подписи внутри `releases.stage`, которую `force` не отключает и отключить не может.
    Без этого кнопка «Синхронизировать сейчас» в UI молча ничего бы не делала у всех, кто
    выключил расписание.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    settings = settings_all_on(patterns=CompanionCycle(enabled=False, interval_sec=1800))
    runner_obj = make_runner(tmp_path, settings)

    outcome = runner_obj.run_cycle("patterns", force=True)

    assert outcome["status"] == "ok", "ручной прогон выключенного цикла обязан выполниться"
    assert stubs["patterns_sync"].calls == 1


def test_force_does_not_override_master_switch(tmp_path, monkeypatch):
    """А вот главный рубильник `enabled=False` `force` НЕ перебивает.

    «Канал выключен» обязано означать ровно это: иначе выключить канал по-настоящему
    нельзя, и любая кнопка UI оставалась бы дырой в решении пользователя.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    settings = settings_all_on(enabled=False)
    runner_obj = make_runner(tmp_path, settings)

    outcome = runner_obj.run_cycle("patterns", force=True)

    assert outcome["status"] == "disabled"
    assert stubs["patterns_sync"].calls == 0, "выключенный целиком канал не работает и по кнопке"


# --------------------------------------------------------------------------------------
# 3. Исключение цикла
# --------------------------------------------------------------------------------------
def test_exception_in_cycle_does_not_break_the_pass(tmp_path, monkeypatch):
    """Незнакомое исключение одного цикла не отменяет остальные и приводится к типу.

    `RuntimeError` из недр цикла (битый диск, чужая библиотека) обязан стать таким же
    типизированным исходом, как отказ бэкенда: у UI один разбор ошибок, а не два.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log, revocations_stub=Recorder(
        "revocations", log, raises=[RuntimeError("диск отвалился")]))
    runner_obj = make_runner(tmp_path, settings_all_on())

    report = runner_obj.run_due()

    assert report["results"]["revocations"]["status"] == "error"
    assert report["results"]["revocations"]["error"]["kind"] == "unknown", (
        "непредвиденный сбой обязан приезжать типизированным, а не голой строкой")
    assert report["results"]["patterns"]["status"] == "ok", (
        "сбой одного цикла не отменяет соседние — они независимы")
    assert stubs["patterns_sync"].calls == 1
    assert stubs["releases_check"].calls == 1


def test_background_thread_survives_failing_cycle(tmp_path, monkeypatch):
    """Тот же случай, но на ЖИВОМ потоке: поток обязан пережить падение тика.

    Здесь используются настоящие часы и нулевой разброс старта (сценарный генератор),
    чтобы первый тик случился сразу; предмет теста — не расписание, а живучесть потока.
    """
    log: list = []
    ticked = threading.Event()

    def boom(*args, **kwargs):
        log.append("revocations")
        ticked.set()
        raise RuntimeError("падаем на каждом тике")

    patch_cycles(monkeypatch, log, revocations_stub=boom)
    runner_obj = CompanionRunner(
        tmp_path / "standkit-hub.json",
        state_path=tmp_path / "companion-state.json",
        settings_loader=lambda: settings_all_on(),
        context_resolver=lambda s: FakeContext(tmp_path),
        client_factory=lambda ctx, s: FakeClient(),
        rng=ScriptedRandom([0.0]),
    )
    runner_obj.start()
    try:
        assert ticked.wait(3.0), "фоновый поток не выполнил ни одного тика"
        time.sleep(0.05)
        assert runner_obj.is_running(), "поток умер от исключения внутри цикла"
        assert runner_obj.status()["cycles"]["revocations"]["last_status"] == "error"
    finally:
        runner_obj.stop(timeout=2.0)


# --------------------------------------------------------------------------------------
# 4. Не-retriable отказ
# --------------------------------------------------------------------------------------
def test_non_retriable_error_halts_only_its_cycle_until_poke(tmp_path, monkeypatch):
    """Отзыв лицензии гасит СВОЙ цикл до вмешательства; `poke()` блокировку снимает.

    Повторять запрос с отозванным ключом каждые 30 минут бессмысленно (без действий
    человека ответ не изменится) и вредно: со стороны издателя поток одинаковых 401 с
    одним ключом неотличим от перебора. При этом соседние циклы обязаны продолжать
    работать — блокировка персональная.
    """
    log: list = []
    revoked = ChannelError("лицензия отозвана", kind="revoked")
    stubs = patch_cycles(monkeypatch, log, patterns_stub=Recorder(
        "patterns", log, raises=[revoked]))
    clock = Clock()
    runner_obj = make_runner(tmp_path, settings_all_on(), clock=clock)

    first = runner_obj.run_due()
    assert first["results"]["patterns"]["status"] == "error"
    assert first["results"]["patterns"]["halted"] is True, "не-retriable отказ обязан гасить цикл"
    assert first["results"]["revocations"]["status"] == "ok", "гаснет только свой цикл"

    clock.advance(100_000)  # заведомо больше любого интервала
    second = runner_obj.run_due()
    assert second["results"]["patterns"]["status"] == "halted"
    assert stubs["patterns_sync"].calls == 1, "заблокированный цикл не должен повторять запрос"
    assert stubs["revocations_refresh"].calls == 2, "соседний цикл продолжает тикать"

    runner_obj.poke("patterns")
    third = runner_obj.run_due()
    assert third["results"]["patterns"]["status"] == "ok", "poke() обязан снимать блокировку"
    assert stubs["patterns_sync"].calls == 2


def test_retriable_error_does_not_halt_cycle(tmp_path, monkeypatch):
    """Retriable-отказ (бэкенд недоступен) блокировку НЕ ставит — просто ждёт срока.

    Обратная половина предыдущего правила: спутать эти два случая значит либо навсегда
    погасить канал из-за минутного обрыва связи, либо вечно долбить издателя отозванным
    ключом.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log, patterns_stub=Recorder(
        "patterns", log, raises=[ChannelError("нет связи", kind="offline")]))
    clock = Clock()
    runner_obj = make_runner(tmp_path, settings_all_on(), clock=clock)

    first = runner_obj.run_due()
    assert first["results"]["patterns"]["status"] == "error"
    assert first["results"]["patterns"]["halted"] is False

    clock.advance(100_000)
    second = runner_obj.run_due()
    assert second["results"]["patterns"]["status"] == "ok"
    assert stubs["patterns_sync"].calls == 2, (
        "retriable-отказ обязан повториться на следующем сроке")


def test_settings_change_clears_halt(tmp_path, monkeypatch):
    """Правка настроек снимает блокировку: человек чинил ровно то, на что жаловались.

    Без этого пользователь, вписавший новый лицензионный ключ, ждал бы эффекта до
    перезапуска хаба — то есть «ввёл ключ, и ничего не поменялось».
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log, patterns_stub=Recorder(
        "patterns", log, raises=[ChannelError("лицензия отозвана", kind="revoked")]))
    clock = Clock()
    cell = [settings_all_on()]
    runner_obj = make_runner(tmp_path, cell, clock=clock)

    runner_obj.run_due()
    assert runner_obj.status()["cycles"]["patterns"]["halted"] is True

    cell[0] = settings_all_on(mcp_cli=r"C:\BPMkit\server\bpmkit.exe")
    clock.advance(100_000)
    report = runner_obj.run_due()

    assert report["results"]["patterns"]["status"] == "ok"
    assert stubs["patterns_sync"].calls == 2


# --------------------------------------------------------------------------------------
# 5. Порядок пробуждения
# --------------------------------------------------------------------------------------
def test_cycle_order_in_one_wakeup(tmp_path, monkeypatch):
    """Отзыв → паттерны → релизы, именно в этом порядке.

    Отзыв первым намеренно: если лицензия отозвана, два других цикла всё равно получат
    401, и пользователю честнее увидеть настоящую причину, а не два невнятных отказа
    перед ней.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    runner_obj = make_runner(tmp_path, settings_all_on())

    report = runner_obj.run_due()

    assert log == ["revocations", "patterns", "releases"], (
        "порядок циклов в одном пробуждении изменился — отзыв обязан идти первым")
    assert report["order"] == ["revocations", "patterns", "releases"]
    assert list(report["results"]) == ["revocations", "patterns", "releases"]


# --------------------------------------------------------------------------------------
# 6-7. Релизы: поведение по режиму обновлений; установка — только через autoupdate в auto
# --------------------------------------------------------------------------------------
def test_update_mode_off_releases_cycle_does_not_tick(tmp_path, monkeypatch):
    """`update_mode=off` — проверки новых версий нет: ни check, ни stage.

    Флажок цикла релизов в настройках, собранных конструктором, при этом включён —
    режим главнее (`effective_update_mode`): «выключить обновления» обязано выключать.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3"}))
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="off"))

    report = runner_obj.run_due()

    assert report["results"]["releases"]["status"] == "disabled"
    assert stubs["releases_check"].calls == 0
    assert stubs["releases_stage"].calls == 0


def test_update_mode_notify_downloads_but_does_not_apply(tmp_path, monkeypatch):
    """`notify` — качает и проверяет в фоне, но останавливается перед установкой."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3"}))
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="notify"))

    outcome = runner_obj.run_cycle("releases")

    assert stubs["releases_stage"].calls == 1, "в notify канал обязан подготовить обновление"
    assert outcome["result"]["staged"] is not None
    assert outcome["result"]["auto"] is None, "в notify автоматика не участвует"
    assert log == ["releases", "stage"], "стейджинг идёт ПОСЛЕ проверки, а не вместо неё"


def test_legacy_auto_stage_flag_no_longer_decides_staging(tmp_path, monkeypatch):
    """Прежний `auto_stage_release` только читается: подготовку решает режим."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3"}))
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="notify",
                                                       auto_stage_release=False))

    runner_obj.run_cycle("releases")

    assert stubs["releases_stage"].calls == 1


def _guard_apply(monkeypatch, calls: list):
    """Подменить `apply_staged`/`apply_installer` гардом: вызов разрешён ТОЛЬКО из
    `standkit_companion/autoupdate.py` (по стеку вызова), иначе — провал прогона.

    Проверяется не «по счётчику», а самим фактом вызова: любое новое прямое обращение
    планировщика к установке уронит тест сразу, в каком бы режиме оно ни случилось.
    """
    import inspect

    def guarded(name):
        def _call(*args, **kwargs):
            frames = [Path(info.filename).name for info in inspect.stack()[1:]]
            if "autoupdate.py" not in frames:
                raise AssertionError(
                    f"{name} вызван мимо autoupdate — установка без человека разрешена "
                    f"только через автоматическое обновление в режиме auto")
            calls.append((name, kwargs))
            return {"launched": True, "applied": True, "pid": 4242, "backup": None}
        return _call

    monkeypatch.setattr(releases, "apply_staged", guarded("apply_staged"))
    monkeypatch.setattr(releases, "apply_installer", guarded("apply_installer"))


@pytest.mark.parametrize("mode", ["notify", "off"])
def test_scheduler_never_applies_update_outside_auto_mode(tmp_path, monkeypatch, mode):
    """ЗАПРЕТ: вне режима `auto` планировщик не ставит ничего — ни бинарь, ни установщик.

    `SECURITY.md` §4.2: установка без человека — только в режиме `auto`. Гард из
    `_guard_apply` дополнительно требует, чтобы и в `auto` вызов шёл через autoupdate.
    """
    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3", "latest": "1.2.3"}))
    calls: list = []
    _guard_apply(monkeypatch, calls)
    monkeypatch.setattr(releases, "stage_installer", Recorder(
        "stage_installer", log, result={"version": "1.2.3", "filename": "x"}))
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode=mode))

    runner_obj.run_due()

    assert calls == [], f"в режиме {mode} планировщик вызвал установку: {calls}"


def test_scheduler_applies_only_through_autoupdate_in_auto_mode(tmp_path, monkeypatch):
    """В режиме `auto` установка идёт, и идёт ТОЛЬКО через `autoupdate.execute`
    (установщик целевой версии; сервер не запущен — без `/SWAPBUSY`)."""
    from standkit_companion import autoupdate

    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3", "latest": "1.2.3",
                                 "current": "1.2.2"}))
    calls: list = []
    _guard_apply(monkeypatch, calls)
    monkeypatch.setattr(releases, "stage_installer", Recorder(
        "stage_installer", log, result={"version": "1.2.3",
                                        "filename": "bpmkit-setup-1.2.3.exe"}))
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda binary: True)
    # Мьютекс машины прогона (живой BPMkit у разработчика) тесту не виден.
    monkeypatch.setattr(autoupdate.mcp_mutex, "server_mutex_exists", lambda *a, **k: False)
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto",
                                                       update_ring="early"))
    runner_obj._state.releases["rollout"] = {"paused": False, "published_at": None,
                                             "stable_after": None}
    runner_obj._state.releases["rollout_version"] = "1.2.3"

    outcome = runner_obj.run_cycle("releases")

    assert outcome["status"] == "ok"
    auto = outcome["result"]["auto"]
    assert auto["decision"] == "applied", auto
    assert calls == [("apply_installer", {"target": "1.2.3", "swap_busy": False})]


def test_auto_mode_waits_while_mcp_server_runs(tmp_path, monkeypatch):
    """Работающий MCP-сервер без самопереноса — `waiting / mcp_running`, установки нет."""
    from standkit_companion import autoupdate

    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3", "latest": "1.2.3"}))
    calls: list = []
    _guard_apply(monkeypatch, calls)
    monkeypatch.setattr(releases, "stage_installer", Recorder(
        "stage_installer", log, result={"version": "1.2.3",
                                        "filename": "bpmkit-setup-1.2.3.exe"}))
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda binary: True)
    monkeypatch.setattr(autoupdate.mcp_mutex, "server_mutex_exists", lambda *a, **k: True)
    monkeypatch.setattr(releases, "read_runtime_marker", lambda: None)
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto",
                                                       update_ring="early"))
    runner_obj._state.releases["rollout"] = {"paused": False}
    runner_obj._state.releases["rollout_version"] = "1.2.3"

    outcome = runner_obj.run_cycle("releases")

    auto = outcome["result"]["auto"]
    assert (auto["decision"], auto["reason"]) == ("waiting", "mcp_running")
    assert calls == []
    assert outcome["result"]["staged"] is None, "в auto мимо autoupdate ничего не готовится"


def test_auto_mode_stage_failure_does_not_fail_the_check(tmp_path, monkeypatch):
    """Неудачная подготовка в `auto` — исход автоматики, а не ошибка цикла проверки."""
    from standkit_companion import autoupdate

    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3", "latest": "1.2.3"}))
    monkeypatch.setattr(releases, "stage_installer", Recorder(
        "stage_installer", log, raises=[ChannelError("обрыв", kind="offline")]))
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda binary: True)
    monkeypatch.setattr(autoupdate.mcp_mutex, "server_mutex_exists", lambda *a, **k: False)
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto",
                                                       update_ring="early"))
    runner_obj._state.releases["rollout"] = {"paused": False}
    runner_obj._state.releases["rollout_version"] = "1.2.3"

    outcome = runner_obj.run_cycle("releases")

    assert outcome["status"] == "ok"
    assert outcome["halted"] is False
    assert outcome["result"]["auto"]["decision"] == "waiting"
    assert outcome["result"]["auto"]["reason"] == "offline"


def test_run_action_auto_update_returns_payload_and_keeps_old_calls(tmp_path, monkeypatch):
    """`run_action("auto_update", trigger=…)` — исход-словарь; прежние вызовы
    `run_action(action, version=…)` работают как раньше."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log)  # проверка: обновления нет
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto"))

    payload = runner_obj.run_action("auto_update", trigger="schedule")

    assert payload["decision"] == "skipped"
    assert payload["reason"] == "no_update"
    assert payload["trigger"] == "schedule"
    assert set(payload) >= {"ok", "decision", "reason", "version", "current", "artifact"}

    runner_obj.run_action("stage_update", version="0.307.0")
    assert stubs["releases_stage"].calls == 1


def test_run_action_auto_update_off_mode_makes_no_network_calls(tmp_path, monkeypatch):
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    resolved: list = []
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="off"),
                             context_resolver=lambda s: resolved.append(1) or FakeContext(tmp_path))

    payload = runner_obj.run_action("auto_update", trigger="logon")

    assert (payload["decision"], payload["reason"]) == ("skipped", "mode_off")
    assert resolved == [] and stubs["releases_check"].calls == 0


def test_run_action_auto_update_context_failure_is_a_payload(tmp_path, monkeypatch):
    """Нет лицензии / нет CLI — исход для задачи Планировщика, не исключение."""
    patch_cycles(monkeypatch, [])

    def no_license(settings_arg):
        raise ChannelError("ключа нет", kind="no_license")

    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto"),
                             context_resolver=no_license)

    payload = runner_obj.run_action("auto_update")

    assert payload["ok"] is False
    assert payload["reason"] == "no_license"
    assert payload["trigger"] == "manual"


def test_actions_include_auto_update():
    assert "auto_update" in runner.ACTIONS


def test_hub_cycle_sees_bad_version_written_by_other_process(tmp_path, monkeypatch):
    """Два процесса: CLI пометил версию плохой на диске, у диспетчера в памяти — старая
    копия. Цикл релизов в `auto` решает по диску (не ставит) и не затирает запись CLI."""
    from standkit_companion import autoupdate

    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "1.2.3", "latest": "1.2.3",
                                 "current": "1.2.2"}))
    applied: list = []
    monkeypatch.setattr(releases, "apply_installer",
                        lambda st, c, *, target=None, swap_busy=False:
                        applied.append(target) or {"launched": True, "pid": 1})
    monkeypatch.setattr(releases, "stage_installer", Recorder(
        "stage_installer", log, result={"version": "1.2.3",
                                        "filename": "bpmkit-setup-1.2.3.exe"}))
    monkeypatch.setattr(autoupdate, "install_dir_writable", lambda b: True)
    monkeypatch.setattr(autoupdate.mcp_mutex, "server_mutex_exists", lambda *a, **k: False)
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto",
                                                       update_ring="early"))
    runner_obj._state.releases["rollout"] = {"paused": False}
    runner_obj._state.releases["rollout_version"] = "1.2.3"
    runner_obj._state.save()

    other = CompanionState.load(tmp_path / "companion-state.json")
    other.releases["bad_versions"] = ["1.2.3"]
    other.save()

    outcome = runner_obj.run_cycle("releases")

    auto = outcome["result"]["auto"]
    assert (auto["decision"], auto["reason"]) == ("skipped", "bad_version")
    assert applied == []
    disk = json.loads((tmp_path / "companion-state.json").read_text(encoding="utf-8"))
    assert disk["releases"]["bad_versions"] == ["1.2.3"], "запись другого процесса цела"


def test_clear_bad_versions_action_and_status(tmp_path, monkeypatch):
    patch_cycles(monkeypatch, [])
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto"))
    runner_obj._state.releases["bad_versions"] = ["1.2.3"]
    runner_obj._state.save()
    assert runner_obj.status()["actions"]["clear_bad_versions"] is True

    result = runner_obj.run_action("clear_bad_versions")

    assert result["cleared"] == ["1.2.3"]
    status = runner_obj.status()
    assert status["actions"]["clear_bad_versions"] is False
    assert status["state"]["releases"]["bad_versions"] == []
    assert "clear_bad_versions" in runner.ACTIONS


def test_status_reports_unreadable_settings(tmp_path, monkeypatch):
    """Битый конфиг: статус называет причину, автоматика ведёт себя как `notify`."""
    patch_cycles(monkeypatch, [])
    config = tmp_path / "standkit-hub.json"
    config.write_text("{битый", encoding="utf-8")
    runner_obj = runner.build_runner(config, state_path=tmp_path / "companion-state.json")

    status = runner_obj.status()

    assert status["settings_problem"] == "settings_unreadable"
    assert status["settings"]["update_mode"] == "notify", "не прочитали — не auto"


def test_status_lists_only_versions_automation_really_skips(tmp_path, monkeypatch):
    """«Автоматически не ставятся» — плохие версии и исчерпавшие лимит неудач; одна-две
    неудачи установщика — ещё не запрет."""
    from standkit_companion import autoupdate

    patch_cycles(monkeypatch, [])
    runner_obj = make_runner(tmp_path, settings_all_on(update_mode="auto"))
    runner_obj._state.releases["bad_versions"] = ["1.2.1"]
    runner_obj._state.releases["auto_failures"] = {
        "1.2.2": 1, "1.2.3": autoupdate.INSTALL_FAILURES_LIMIT}
    runner_obj._state.save()

    status = runner_obj.status()

    assert status["state"]["releases"]["auto_blocked_versions"] == ["1.2.1", "1.2.3"]
    runner_obj._state.releases["bad_versions"] = []
    runner_obj._state.releases["auto_failures"] = {"1.2.2": 1}
    runner_obj._state.save()
    assert runner_obj.status()["actions"]["clear_bad_versions"] is False


def test_cli_clear_bad_versions(tmp_path, capsys):
    from standkit_companion import __main__ as cli

    config = tmp_path / "standkit-hub.json"
    config.write_text(json.dumps({"companion": {"update_mode": "auto"}}), encoding="utf-8")
    state_file = tmp_path / "companion-state.json"
    state = CompanionState.load(state_file)
    state.releases["bad_versions"] = ["1.2.3", "1.2.4"]
    state.save()

    rc = cli.main(["clear-bad-versions", "--version", "1.2.3", "--json",
                   "--config", str(config)])

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["cleared"] == ["1.2.3"]
    assert CompanionState.load(state_file).releases["bad_versions"] == ["1.2.4"]


# --------------------------------------------------------------------------------------
# 8. Конверт в статусе
# --------------------------------------------------------------------------------------
def test_status_never_contains_license_envelope(tmp_path, monkeypatch):
    """Конверта лицензии в `status()` нет ни в каком виде.

    Проверка буквальная — поиск подстроки в сериализованном ответе: статус уходит по HTTP
    в браузер и оседает в логах хаба, и «случайно попавшее» поле контекста утащило бы туда
    лицензионный ключ. Заодно убеждаемся, что путь к CLI в ответе ЕСТЬ: он нужен для
    диагностики и секретом не является.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    runner_obj = make_runner(tmp_path, settings_all_on())
    runner_obj.run_due()  # контекст резолвится и запоминается — самый опасный момент

    snapshot = runner_obj.status()
    serialized = json.dumps(snapshot, ensure_ascii=False)

    assert ENVELOPE not in serialized, "конверт лицензии просочился в статус канала"
    assert "SEKRETNYJ" not in serialized, "фрагмент конверта просочился в статус канала"
    assert snapshot["context"]["ok"] is True
    assert snapshot["context"]["cli"], "путь к CLI в статусе нужен для диагностики"
    assert snapshot["edition"] == "companion"
    assert set(snapshot["cycles"]) == set(runner.CYCLES)


def test_status_reports_context_failure_without_killing_cycles(tmp_path, monkeypatch):
    """Нет CLI рядом — каждый цикл честно помечен `context_unavailable`, поток жив.

    Это retriable-отказ: пользователь может поставить MCP в любой момент, и гасить канал
    навсегда из-за его отсутствия нельзя.
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log)

    def no_cli(settings):
        raise ContextUnavailable("рядом нет CLI", kind="context_unavailable")

    runner_obj = make_runner(tmp_path, settings_all_on(), context_resolver=no_cli)
    report = runner_obj.run_due()

    for cycle in runner.CYCLES:
        assert report["results"][cycle]["error"]["kind"] == "context_unavailable"
        assert report["results"][cycle]["halted"] is False, "отсутствие CLI — поправимо"
    assert stubs["patterns_sync"].calls == 0
    assert runner_obj.status()["context"]["ok"] is False


# --------------------------------------------------------------------------------------
# 9. Жизненный цикл потока
# --------------------------------------------------------------------------------------
def test_start_is_idempotent_and_stop_is_quick(tmp_path, monkeypatch):
    """Поток стартует, повторный `start()` — no-op, `stop()` укладывается в таймаут.

    Ожидание в потоке — на `Condition` шагами не длиннее `MAX_WAIT_STEP_SEC`: со
    `sleep(interval)` на сутки этот тест ждал бы сутки, а закрытие хаба висло бы.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    runner_obj = CompanionRunner(
        tmp_path / "standkit-hub.json",
        state_path=tmp_path / "companion-state.json",
        settings_loader=lambda: settings_all_on(),
        context_resolver=lambda s: FakeContext(tmp_path),
        client_factory=lambda ctx, s: FakeClient(),
        rng=ScriptedRandom([0.0]),
    )
    assert runner_obj.is_running() is False

    runner_obj.start()
    first_thread = runner_obj._thread
    runner_obj.start()
    try:
        assert runner_obj.is_running() is True
        assert runner_obj._thread is first_thread, "повторный start() поднял второй поток"
        assert first_thread.daemon is True, "поток обязан быть daemon: он не держит процесс"
        assert runner_obj.status()["running"] is True
    finally:
        started = time.perf_counter()
        runner_obj.stop(timeout=2.0)
        elapsed = time.perf_counter() - started

    assert runner_obj.is_running() is False
    assert elapsed < 2.0, (
        f"stop() не уложился в таймаут ({elapsed:.2f} с) — значит поток спит длинными шагами")


def test_stop_without_start_is_safe(tmp_path):
    """`stop()` на неподнятом раннере — no-op: `server_close()` хаба зовёт его безусловно."""
    runner_obj = make_runner(tmp_path, settings_all_on())
    runner_obj.stop(timeout=0.1)
    assert runner_obj.is_running() is False


# --------------------------------------------------------------------------------------
# 10. Джиттер
# --------------------------------------------------------------------------------------
def test_jitter_is_within_ten_percent_and_changes_between_ticks(tmp_path, monkeypatch):
    """Срок гуляет в пределах ±10% и пересчитывается на КАЖДОМ тике.

    Джиттер нужен не «для красоты»: без него парк клиентов, обновлённый разом, приходит к
    единственному синхронному воркеру бэкенда издателя в одну и ту же секунду — и делает
    это вечно, потому что интервал фиксированный и расхождение не накапливается. Один
    сдвиг, вычисленный при старте, задачу не решает: он лишь переставит одинаковые тики на
    одинаковое новое место, поэтому проверяется именно РАЗЛИЧИЕ между тиками.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    clock = Clock()
    # Доли отрезка (-10%..+10%): 0.0 → -10%, 1.0 → +10%, 0.5 → номинал.
    runner_obj = make_runner(tmp_path, settings_all_on(), clock=clock,
                             rng=ScriptedRandom([0.0, 1.0, 0.5]))
    interval = 1800

    delays = []
    for _ in range(3):
        # Именно `run_cycle`, а не `run_due`: пробуждение планирует ВСЕ три цикла, и доли
        # сценарного генератора разошлись бы между ними, а тест — про сроки одного цикла.
        runner_obj.run_cycle("patterns")
        delays.append(runner_obj._runtime["patterns"].delay)
        clock.advance(100_000)

    for delay in delays:
        assert abs(delay - interval) <= interval * runner.JITTER_FRACTION + 1e-6, (
            f"сдвиг {delay} вышел за ±10% от интервала {interval}")
    assert len(set(delays)) > 1, "джиттер обязан пересчитываться на каждый срок, а не один раз"
    assert delays[0] < interval < delays[1], "сдвиг обязан работать в обе стороны"


def test_default_jitter_seed_is_stable_for_the_machine(tmp_path):
    """Зерно генератора стабильно между запусками и различается между машинами.

    Стабильность здесь — суть механизма: если бы фаза сбрасывалась при каждом старте,
    разброс парка обнулялся бы ровно в момент массового обновления, ради которого он и
    заведён. Встроенный `hash()` для этого не годится (рандомизирован по процессу), и тест
    поймает возврат к нему.
    """
    first = [runner._stable_seed(tmp_path / "standkit-hub.json") for _ in range(2)]
    other = runner._stable_seed(tmp_path / "other" / "standkit-hub.json")

    assert first[0] == first[1], "зерно джиттера обязано быть одинаковым при каждом расчёте"
    assert first[0] != other, "разные установки обязаны получать разную фазу"


# --------------------------------------------------------------------------------------
# 11. Перечитывание настроек
# --------------------------------------------------------------------------------------
def test_interval_change_is_picked_up_without_restart(tmp_path, monkeypatch):
    """Правка `interval_sec` в конфиге подхватывается со следующего тика.

    Настройки читаются ПЕРЕД каждым тиком, а не запоминаются при старте: пользователь
    меняет период в UI и ждёт эффекта, а не перезапуска хаба. Тест намеренно ходит через
    НАСТОЯЩИЙ загрузчик конфига (файл на диске) — подставной вернул бы что угодно и ничего
    бы не доказал.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    config_path = tmp_path / "standkit-hub.json"

    def write_config(interval: int) -> None:
        config_path.write_text(json.dumps({
            "companion": {"enabled": True,
                          "patterns": {"enabled": True, "interval_sec": interval}},
        }, ensure_ascii=False), encoding="utf-8")

    write_config(1800)
    clock = Clock()
    runner_obj = CompanionRunner(config_path, state_path=tmp_path / "companion-state.json",
                                 context_resolver=lambda s: FakeContext(tmp_path),
                                 client_factory=lambda ctx, s: FakeClient(),
                                 monotonic=clock, rng=ScriptedRandom([0.5]))

    runner_obj.run_due()
    assert runner_obj._runtime["patterns"].interval == 1800

    write_config(600)
    clock.advance(100_000)
    runner_obj.run_due()

    assert runner_obj._runtime["patterns"].interval == 600, (
        "новый интервал не подхвачен — настройки запомнились при старте")
    assert runner_obj.status()["cycles"]["patterns"]["interval_sec"] == 600


def test_broken_config_does_not_stop_the_channel(tmp_path, monkeypatch):
    """Битый конфиг не роняет тик: берутся дефолты, отказ виден в `status()`.

    `HubConfig.load` сам откатывается на дефолты при неразобранном JSON — раннер обязан
    это пережить, а не остановиться: конфиг правят руками, и одна лишняя запятая не должна
    выключать канал молча.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    config_path = tmp_path / "standkit-hub.json"
    config_path.write_text("{ это не json", encoding="utf-8")
    runner_obj = CompanionRunner(config_path, state_path=tmp_path / "companion-state.json",
                                 context_resolver=lambda s: FakeContext(tmp_path),
                                 client_factory=lambda ctx, s: FakeClient(),
                                 monotonic=Clock(), rng=ScriptedRandom([0.5]))

    report = runner_obj.run_due()

    assert report["results"]["patterns"]["status"] == "ok", (
        "дефолты конфига включают паттерны — тик обязан состояться")
    assert report["results"]["releases"]["status"] == "ok", (
        "GAP-241: релизы включены по умолчанию — дефолты битого конфига тоже их включают")
    assert report["results"]["revocations"]["status"] == "ok", (
        "отзыв тикает всегда, даже когда настроек прочитать не удалось")


# --------------------------------------------------------------------------------------
# 12. Снимок без раннера
# --------------------------------------------------------------------------------------
def test_status_snapshot_on_empty_directory(tmp_path):
    """`status_snapshot` на пустом каталоге не падает и честно говорит `running: False`.

    Это состояние первого запуска и состояние «канал выключен настройкой»: UI обязан
    показать в них картину, а не пустой экран или ошибку.
    """
    snapshot = status_snapshot(tmp_path / "net-takogo-fajla.json")

    assert snapshot["running"] is False
    assert snapshot["edition"] == "companion"
    assert set(snapshot["cycles"]) == set(runner.CYCLES)
    for info in snapshot["cycles"].values():
        assert info["next_run_in_sec"] is None, (
            "у неподнятого планировщика нет следующего запуска — ноль читался бы как "
            "«прямо сейчас»")
        assert info["last_status"] == "never"
    assert snapshot["actions"]["apply_update"] is False
    assert snapshot["actions"]["rollback"] is False
    assert json.dumps(snapshot, ensure_ascii=False)  # снимок обязан быть сериализуем


def test_available_actions_follow_state_and_master_switch(tmp_path):
    """Кнопка предлагается, только если действие ВОЗМОЖНО, и только при включённом канале.

    `apply_update` проверяется по ФАЙЛУ на диске: запись о подготовленном обновлении без
    файла (антивирус унёс `.exe` в карантин) — это «нечего применять», и кнопка, которая
    гарантированно упадёт, хуже отсутствующей.
    """
    state = CompanionState(tmp_path / "companion-state.json")
    assert available_actions(settings_all_on(), state)["apply_update"] is False

    binary = tmp_path / "bpmkit-1.2.3.exe"
    binary.write_bytes(b"MZ")
    state.releases["staged"] = {"version": "1.2.3", "path": str(binary)}
    state.push_history({"version": "1.2.3", "previous_version": "1.2.2",
                        "backup": str(tmp_path / "backup.exe")})

    allowed = available_actions(settings_all_on(), state)
    assert allowed["apply_update"] is True
    assert allowed["rollback"] is True

    binary.unlink()
    assert available_actions(settings_all_on(), state)["apply_update"] is False, (
        "исчезнувший файл обязан убирать кнопку применения")

    off = available_actions(settings_all_on(enabled=False), state)
    assert not any(off.values()), "выключенный канал не предлагает ничего"

    assert available_actions(settings_all_on())["apply_update"] is False, (
        "без состояния «не знаю» обязано означать «не предлагать»")


def test_build_runner_does_not_start_thread(tmp_path):
    """`build_runner` собирает, но не запускает: хаб поднимает поток только после bind."""
    runner_obj = build_runner(tmp_path / "standkit-hub.json")
    assert isinstance(runner_obj, CompanionRunner)
    assert runner_obj.is_running() is False


def test_unknown_cycle_is_a_programming_error(tmp_path):
    """Опечатка в имени цикла — `ValueError`, а не тихий пропуск.

    Имена циклов совпадают с секциями состояния и полями настроек; молча проигнорированное
    имя означало бы цикл, который «включён», но не тикает никогда.
    """
    runner_obj = make_runner(tmp_path, settings_all_on())
    with pytest.raises(ValueError):
        runner_obj.run_cycle("patternz")


# --------------------------------------------------------------------------------------
# 13. CLI
# --------------------------------------------------------------------------------------
def test_cli_status_json_is_machine_readable(tmp_path, capsys):
    """`status --json` печатает валидный JSON и возвращает 0."""
    from standkit_companion.__main__ import main

    rc = main(["status", "--json", "--config", str(tmp_path / "standkit-hub.json")])
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["running"] is False
    assert payload["edition"] == "companion"
    assert set(payload["cycles"]) == set(runner.CYCLES)


def test_cli_status_human_output(tmp_path, capsys):
    """Человеческий вывод — по умолчанию, на русском и без конверта."""
    from standkit_companion.__main__ import main

    rc = main(["status", "--config", str(tmp_path / "standkit-hub.json")])
    out = capsys.readouterr().out

    assert rc == 0
    assert "Канал обновлений издателя BPMkit" in out
    assert "Циклы:" in out
    assert ENVELOPE not in out


def test_cli_unknown_command_returns_two(tmp_path, capsys):
    """Неизвестная команда — код 2 (ошибка использования), а не исключение наружу.

    `main` обязана ВОЗВРАЩАТЬ код: её зовут и как функцию, а argparse «выходит»
    исключением `SystemExit`.
    """
    from standkit_companion.__main__ import main

    assert main(["nesuschestvuyuschaya-komanda"]) == 2
    assert main([]) == 2, "без команды печатается справка и возвращается код использования"


def test_cli_apply_update_without_staged_returns_one(tmp_path, capsys):
    """`apply-update` без подготовленного обновления — код 1 и человеческий текст.

    Именно 1, а не 2: канал отработал и отвечает по существу («применять нечего»). И
    именно эта причина, а не «рядом нет CLI BPMkit»: локальная проверка идёт ДО резолва
    лицензионного контекста, иначе человек получал бы правдивую, но не относящуюся к делу
    жалобу.
    """
    from standkit_companion.__main__ import main

    rc = main(["apply-update", "--config", str(tmp_path / "standkit-hub.json")])
    err = capsys.readouterr().err

    assert rc == 1
    assert err.startswith("ОШИБКА: ")
    assert "Подготовленного обновления нет" in err
    assert "Что делать:" in err
    assert "Traceback" not in err, "стек-трейс наружу не летит никогда"


def test_cli_reports_missing_cli_as_environment_error(tmp_path, capsys, monkeypatch):
    """Нет CLI BPMkit рядом — код 2 (окружение), с подсказкой, что делать.

    Разводить 1 и 2 обязательно: в скриптах установки они ведут к разным действиям, а
    слипшись в «ненулевой код» превращают диагностику в гадание.
    """
    from standkit_companion import __main__ as cli
    from standkit_companion import context as context_module

    def no_cli(settings, **kwargs):
        raise ContextUnavailable("рядом нет CLI BPMkit", kind="context_unavailable",
                                 detail="автодетект не дал результата")

    monkeypatch.setattr(context_module, "resolve", no_cli)
    rc = cli.main(["sync", "--config", str(tmp_path / "standkit-hub.json")])
    err = capsys.readouterr().err

    assert rc == 2
    assert "ОШИБКА: Лицензионный контекст недоступен" in err
    assert "companion.mcp_cli" in err, "подсказка обязана называть то, что человек чинит"


def test_cli_auto_update_prints_decision_and_never_raises(tmp_path, capsys, monkeypatch):
    """`auto-update` — исход политики печатается всегда; нет CLI BPMkit — исход с
    `ok: false` и код 1, а не исключение (так его зовёт задача Планировщика)."""
    from standkit_companion import __main__ as cli
    from standkit_companion import context as context_module

    def no_cli(settings, **kwargs):
        raise ContextUnavailable("рядом нет CLI BPMkit", kind="context_unavailable")

    monkeypatch.setattr(context_module, "resolve", no_cli)
    config = tmp_path / "standkit-hub.json"
    config.write_text(json.dumps({"companion": {"update_mode": "auto"}}), encoding="utf-8")

    rc = cli.main(["auto-update", "--json", "--trigger", "schedule", "--config", str(config)])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["trigger"] == "schedule"

    rc = cli.main(["auto-update", "--json", "--trigger", "exit", "--config", str(config)])
    payload = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert (payload["ok"], payload["reason"], payload["trigger"]) == (
        False, "context_unavailable", "exit")

    config.write_text(json.dumps({"companion": {"update_mode": "off"}}), encoding="utf-8")
    rc = cli.main(["auto-update", "--config", str(config)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "skipped (mode_off)" in out


def test_cli_run_once_makes_single_pass(tmp_path, capsys, monkeypatch):
    """`run --once` делает один проход и выходит, не поднимая фонового потока."""
    from standkit_companion import __main__ as cli
    from standkit_companion import context as context_module

    log: list = []
    patch_cycles(monkeypatch, log)
    monkeypatch.setattr(context_module, "resolve", lambda s, **kw: FakeContext(tmp_path))

    config_path = tmp_path / "standkit-hub.json"
    config_path.write_text(json.dumps({"companion": {"enabled": True}}), encoding="utf-8")
    rc = cli.main(["run", "--once", "--config", str(config_path)])
    out = capsys.readouterr().out

    assert rc == 0
    # GAP-241: релизы включены по умолчанию, поэтому в проходе участвуют все три
    # цикла. Порядок — RUN_ORDER: отзыв первым (см. докстринг runner.RUN_ORDER).
    assert log == ["revocations", "patterns", "releases"]
    assert "отзыв лицензий" in out


def test_environment_switch_blocks_background_thread(tmp_path, monkeypatch):
    """Рубильник среды не даёт планировщику стартовать вообще.

    Это защита прогона тестов и CI: конфиг по умолчанию включает цикл паттернов, и без
    рубильника каждый поднятый тестом хаб на машине с живой лицензией заводил бы настоящий
    фоновый канал. Проверяем и то, что «выключено средой» видно в статусе явно, — иначе
    `running: false` в CI читалось бы как поломка.
    """
    monkeypatch.setenv(runner.DISABLE_ENV, "1")
    r = CompanionRunner(tmp_path / "standkit-hub.json", state_path=tmp_path / "state.json")
    r.start()
    try:
        assert not r.is_running(), (
            "при выставленном STANDKIT_COMPANION_DISABLED фоновый поток подниматься не "
            "должен — иначе рубильник бесполезен")
        status = r.status()
        assert status["environment_disabled"] is True, (
            "статус обязан честно отличать «выключено средой» от «выключено пользователем»")
    finally:
        r.stop(timeout=1.0)


def test_environment_switch_ignores_empty_and_falsy_values(tmp_path, monkeypatch):
    """Пустая или явно ложная переменная НЕ выключает канал.

    Случайно выставленная пустая переменная окружения не должна тихо лишить пользователя
    обновлений — молчаливое выключение платной функции хуже лишнего потока.
    """
    for value in ("", "0", "false", "NO", "off"):
        monkeypatch.setenv(runner.DISABLE_ENV, value)
        assert runner.environment_disabled() is False, (
            f"значение {value!r} не должно трактоваться как запрет")
    for value in ("1", "true", "yes", "on", "да"):
        monkeypatch.setenv(runner.DISABLE_ENV, value)
        assert runner.environment_disabled() is True, (
            f"значение {value!r} должно запрещать старт")


# --------------------------------------------------------------------------------------
# «Проверить обновление» = проверка И подготовка (GAP-241)
# --------------------------------------------------------------------------------------
def test_check_update_stages_available_release(tmp_path, monkeypatch):
    """Одна кнопка вместо двух: найденный релиз сразу уезжает в стейджинг.

    Подмену бинаря это не приближает ни на шаг — `apply_staged` отсюда не зовётся
    (SECURITY.md §4.1): скачанный файл лежит в стейджинге до явного «Применить».
    """
    log: list = []
    stubs = patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, result={"available": True, "target": "0.310.0"}))
    r = make_runner(tmp_path, settings_all_on())

    result = r.run_action("check_update")
    # GAP-1444: подготовка идёт в фоне, а не внутри запроса проверки.
    assert result["staging"]["running"] is True
    done = r.wait_background_stage(10.0)

    assert log == ["releases", "stage"], "подготовка обязана идти сразу за проверкой"
    assert stubs["releases_stage"].calls == 1
    assert result["available"] is True
    assert done["running"] is False and done["error"] is None


def test_check_update_does_not_stage_when_nothing_new(tmp_path, monkeypatch):
    log: list = []
    stubs = patch_cycles(monkeypatch, log)  # дефолт заглушки: available=False
    r = make_runner(tmp_path, settings_all_on())

    result = r.run_action("check_update")

    assert log == ["releases"]
    assert stubs["releases_stage"].calls == 0
    assert result["staged"] is None


def test_stage_update_still_addresses_a_concrete_version(tmp_path, monkeypatch):
    """Отдельное действие подготовки осталось: им выбирают КОНКРЕТНУЮ версию."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    r = make_runner(tmp_path, settings_all_on())

    r.run_action("stage_update", version="0.307.0")

    assert stubs["releases_stage"].calls == 1
    assert log == ["stage"]


def test_revocations_cycle_ignores_its_own_enabled_flag(tmp_path, monkeypatch):
    """GAP-241: отзыв тикает вместе с главным рубильником, без своего тумблера.

    Отдельный выключатель означал бы «применяю паттерны, но список отзыва не
    смотрю» — ровно тот сценарий, ради которого список и существует.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    settings = settings_all_on(revocations=CompanionCycle(enabled=False, interval_sec=1800))
    r = make_runner(tmp_path, settings)

    report = r.run_due()

    assert report["results"]["revocations"]["status"] != "disabled"
    assert "revocations" in log


def test_revocations_interval_follows_patterns(tmp_path):
    """Своего интервала у отзыва больше нет — он идёт с частотой паттернов."""
    settings = settings_all_on(patterns=CompanionCycle(enabled=True, interval_sec=21600),
                               revocations=CompanionCycle(enabled=True, interval_sec=900))
    r = make_runner(tmp_path, settings)

    cycles = r.status()["cycles"]

    assert cycles["revocations"]["interval_sec"] == cycles["patterns"]["interval_sec"] == 21600

# --------------------------------------------------------------------------------------
# GAP-361: кукбук — попутчик обновлений
# --------------------------------------------------------------------------------------
def test_cookbook_rides_along_with_patterns_sync(tmp_path, monkeypatch):
    """Требование владельца 17.09.2026: при ЛЮБОМ обновлении свежая инструкция
    доставляется. Синхронизация паттернов — самый частый тик канала."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    r = make_runner(tmp_path, settings_all_on())

    result = r.run_action("sync_patterns")

    assert stubs["cookbook_sync"].calls == 1
    assert "cookbook" in result


def test_cookbook_rides_along_with_check_update(tmp_path, monkeypatch):
    log: list = []
    stubs = patch_cycles(monkeypatch, log)
    r = make_runner(tmp_path, settings_all_on())

    result = r.run_action("check_update")

    assert stubs["cookbook_sync"].calls == 1
    assert "cookbook" in result


def test_cookbook_failure_does_not_break_the_carrying_operation(tmp_path, monkeypatch):
    """Не приехала инструкция — это НЕ повод объявить неудачей синхронизацию
    паттернов, которая уже отработала. Исход оседает в состоянии."""
    log: list = []
    stubs = patch_cycles(monkeypatch, log, cookbook_stub=Recorder(
        "cookbook", [], raises=[ChannelError("бэкенд недоступен", kind="http_error")]))
    r = make_runner(tmp_path, settings_all_on())

    result = r.run_action("sync_patterns")

    assert stubs["cookbook_sync"].calls == 1
    assert result["cookbook"]["reason"] == "error"
    assert r._state.cookbook["last_status"] == "error"


# --------------------------------------------------------------------------------------
# Перезапуск хаба: память о прошлых тиках (tick_memory)
# --------------------------------------------------------------------------------------
WALL_T0 = 1_800_000_000.0


def _restarted(tmp_path, settings, *, wall: float, resolver=None):
    """Второй «запуск хаба» на тех же файлах: start() без фонового потока (сроки
    проверяются как есть, а не после того, как поток их пересчитал)."""
    calls: list = []

    def counting(settings_arg):
        calls.append(1)
        return (resolver or (lambda s: FakeContext(tmp_path)))(settings_arg)

    clock = Clock(5000.0)
    second = make_runner(tmp_path, settings, clock=clock, context_resolver=counting,
                         wallclock=lambda: wall)
    second._loop = lambda: None
    assert not runner.environment_disabled(), "start() выключен переменной -- тест невалиден"
    second.start()
    assert second._thread is not None, "start() не отработал -- сроки не проверены"
    second.stop(timeout=1.0)
    delays = {cycle: second._runtime[cycle].deadline - clock() for cycle in runner.CYCLES}
    return delays, calls


def test_restart_does_not_repeat_recent_ticks_without_launching_cli(tmp_path, monkeypatch):
    """Перезапуск хаба вскоре после тика не повторяет тик и не спрашивает контекст.

    Раньше сроки циклов жили только в памяти, и каждый старт хаба считал все циклы
    наступившими — то есть запускал холодный CLI BPMkit за лицензионным контекстом
    (`setup companion-context --json`, ~15 с на госте приёмки). Retriable-отказ бэкенда
    (офлайн) откладывается так же, как успех: работающий хаб тоже ждёт полный интервал.
    Лицензионного конверта в памяти о тиках нет.
    """
    log: list = []
    patch_cycles(monkeypatch, log, releases_check=Recorder(
        "releases", log, raises=[ChannelError("Бэкенд недоступен", kind="offline")]))
    first = make_runner(tmp_path, settings_all_on(), wallclock=lambda: WALL_T0)
    first.run_due()
    memo = (tmp_path / "companion-ticks.json").read_text(encoding="utf-8")
    assert ENVELOPE not in memo, "конверт лицензии не должен попадать на диск"

    delays, calls = _restarted(tmp_path, settings_all_on(), wall=WALL_T0 + 600)

    assert calls == [], "старт хаба после недавнего тика не должен запускать CLI за контекстом"
    assert delays["patterns"] == pytest.approx(1800 - 600)
    assert delays["revocations"] == pytest.approx(1800 - 600)
    assert delays["releases"] == pytest.approx(86400 - 600), "офлайн-отказ — тот же срок"

    # Срок прошёл — цикл тикает сразу после старта, как раньше.
    late, _ = _restarted(tmp_path, settings_all_on(), wall=WALL_T0 + 1800 + 1)
    assert late["patterns"] == pytest.approx(0.0)
    assert late["releases"] == pytest.approx(86400 - 1801)


@pytest.mark.parametrize("change", ["cli_file", "hub_version", "settings", "clock_back",
                                    "nan_moment"])
def test_restart_ticks_at_once_when_environment_changed_or_memory_untrusted(tmp_path,
                                                                           monkeypatch, change):
    """Смена окружения или недостоверная запись отменяют память о тиках: тик сразу.

    Новая версия BPMkit (тот же путь, другой размер/mtime файла CLI), новая версия
    диспетчера и правка настроек канала (адрес бэкенда) могут поменять лицензионную
    картину и пути поставки -- откладывать тик по записи другого окружения нельзя. Запись
    «из будущего» (часы перевели назад) и нечисловой момент (NaN в файле) -- не верим:
    иначе цикл ждал бы часами или не наступил бы никогда.
    """
    log: list = []
    patch_cycles(monkeypatch, log)
    cli = tmp_path / "server" / "BPMkit.exe"
    cli.parent.mkdir()
    cli.write_bytes(b"MZ-1.5.110")
    settings = settings_all_on(mcp_cli=str(cli))
    make_runner(tmp_path, settings, wallclock=lambda: WALL_T0).run_due()

    # Контроль: при том же окружении тик отложен -- иначе проверка ниже ничего не доказывает.
    same, _ = _restarted(tmp_path, settings, wall=WALL_T0 + 60)
    assert same["patterns"] == pytest.approx(1800 - 60)

    wall = WALL_T0 + 60
    if change == "cli_file":
        cli.write_bytes(b"MZ-1.5.111 (new build)")
    elif change == "hub_version":
        monkeypatch.setattr(runner, "_hub_version", "99.0.0")
    elif change == "settings":
        settings = settings_all_on(mcp_cli=str(cli), backend_url="https://other.example")
    elif change == "clock_back":
        wall = WALL_T0 - 3600
    else:
        memo_path = tmp_path / "companion-ticks.json"
        memo = json.loads(memo_path.read_text(encoding="utf-8"))
        for entry in memo["cycles"].values():
            entry["at"] = float("nan")
        memo_path.write_text(json.dumps(memo), encoding="utf-8")

    delays, calls = _restarted(tmp_path, settings, wall=wall)
    assert all(delay == pytest.approx(0.0) for delay in delays.values()), (change, delays)
    assert calls == [], "сам старт контекст не резолвит -- только первый тик"


def test_restart_retries_at_once_after_context_or_non_retriable_failure(tmp_path,
                                                                       monkeypatch):
    """После отказа контекста (нет ключа, нет CLI) и не-retriable отказа старт тикает сразу.

    Ключ или поставку могли установить вне диспетчера, а блокировка не-retriable отказа
    по замыслу живёт только в памяти сессии — перезапуск остаётся штатной новой попыткой.
    """
    log: list = []
    patch_cycles(monkeypatch, log, revocations_stub=Recorder(
        "revocations", log, raises=[ChannelError("Отозвана", kind="revoked")]))

    def no_license(_settings):
        raise ChannelError("Ключа нет", kind="no_license")

    make_runner(tmp_path, settings_all_on(), context_resolver=no_license,
                wallclock=lambda: WALL_T0).run_due()
    after_context, _ = _restarted(tmp_path, settings_all_on(), wall=WALL_T0 + 60)
    assert all(delay == pytest.approx(0.0) for delay in after_context.values()), after_context

    make_runner(tmp_path, settings_all_on(), wallclock=lambda: WALL_T0).run_due()
    after_revoked, _ = _restarted(tmp_path, settings_all_on(), wall=WALL_T0 + 60)
    assert after_revoked["revocations"] == pytest.approx(0.0)
    assert after_revoked["patterns"] == pytest.approx(1800 - 60)
