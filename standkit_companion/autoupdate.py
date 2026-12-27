# -*- coding: utf-8 -*-
"""Автоматическое обновление MCP: политика, исполнитель, автооткат.

Режим обновлений `auto` (`companion.update_mode`, по умолчанию) означает: найденный
релиз скачивается, проверяется и ставится БЕЗ человека. Граница автоматики проходит не
по «кто нажал кнопку», а по трём неизменным правилам:

1. **Подпись и применимость — fail-closed, как у ручной установки.** Модуль не проверяет
   ничего сам и не умеет ничего пропустить: он зовёт те же `releases.stage_installer` /
   `releases.apply_installer` / `releases.stage` / `releases.apply_staged`, что и кнопки
   окна «Обновления». У этих функций нет ни `force`, ни `skip_signature`; здесь их тоже нет.
2. **Установка — только в режиме `auto`.** Решение принимает чистая функция `decide`
   (тестируется без сети); любой другой режим доходит максимум до подготовки (`notify`)
   или не проверяет вовсе (`off`).
3. **Сеть и занятость — не отказ, а «подождём».** Обрыв связи, занятый файл, уже идущий
   установщик, второй процесс автообновления — исход `waiting`, цикл проверки не
   останавливается и повторит попытку сам.
4. **Работающий MCP-сервер — окно простоя.** Живой процесс onefile-сборки после подмены
   своего `bpmkit.exe` ломается: модули, не импортированные до подмены, PyInstaller читает
   уже из ЧУЖОГО файла («Error -3 while decompressing», ложное «лицензия invalid»).
   Поэтому при видимом мьютексе сервера автоматика только готовит файл и отвечает
   `waiting / mcp_running`; ставит — когда сервер не запущен (задача Планировщика, выход
   из хоста). Исключение — самоперенос: поставка объявляет `self_relocate` в
   `manifest.json` (`_meta["pro.bpmkit"]["features"]`), а работающий процесс —
   `relocated: true` в `mcp_runtime.json` (он исполняется из копии в кэше версий, и
   `bpmkit.exe` никто не держит); тогда установщик
   получает `/SWAPBUSY` (путь «только exe» — `apply_staged(swap_busy=True)`). Без
   самопереноса `/SWAPBUSY` не передаётся никогда.

Исход любого вызова — один словарь `{ok, decision, reason, version, current, artifact}`:

* `applied` — установщик запущен (или бинарь подменён путём «только exe»);
* `staged` — артефакт скачан и проверен, установка ждёт перезапуска хоста после
  предыдущего автоматического обновления (ставить вторую версию поверх неподтверждённой
  нельзя: копия прежнего бинаря — единственная точка отката);
* `waiting` — кольцо раскатки ещё не наступило, раскатка не известна, файл/установщик
  заняты, сервер запущен без самопереноса, сеть недоступна;
* `skipped` — режим, пауза, установка «для всех пользователей», настройки канала не
  прочитаны (`settings_unreadable`), номер версии не известен (`version_unknown`),
  плохая версия, нет обновления;
* `rolled_back` — новая версия дважды не дошла до рабочего старта и откачена.

**Два процесса.** Файл состояния пишут диспетчер (цикл релизов) и CLI BPMkit из задачи
Планировщика. Под замком машины (`autoupdate.lock`, владелец — pid) общие ключи
перечитываются с диска, политика и установленная версия считаются заново, а запись
сливается с диском (`state.SHARED_KEYS`): решение «ставить» принимается по тому, что
уже сделал другой процесс, и не затирает его записи. Установленная версия — из
состояния или из `manifest.json` поставки, если там новее (установщик пишет туда, а не в
состояние); подтверждение установки установщиком записывает её и в состояние.

**Кольца раскатки.** `early` ставит сразу после публикации, `stable` — не раньше
`stable_after` из поля `rollout` ответа `GET /v1/version/latest` (нет срока — сразу).
Пауза издателя (`rollout.paused`) останавливает автоматику для этой версии. Раскатка, о
которой в ЭТОЙ проверке узнать не удалось (запрос не прошёл, сведения о другой версии),
— не «паузы нет», а «не знаю»: `waiting`.

**Установка «для всех пользователей».** Каталог поставки, недоступный на запись без
повышения прав, означает, что тихий установщик попросит UAC, показать который фоновому
процессу нечем. Режим в этом случае ведёт себя как `notify` (причина `machine_scope`).

**Автооткат.** Сервер BPMkit пишет маркер старта `mcp_startup.json`
(`{version, attempts, ok, first_attempt_at, last_attempt_at, ok_at}`) рядом с
`mcp_runtime.json`. Установку подтверждает только явный `ok` маркера этой версии, позже
автоустановки (`applied_at`); живость процесса — нет (он мог повиснуть до рабочего
старта). Маркер ТОЙ ЖЕ версии, оставшийся до установки (сервер `ok` для той же версии не
сбрасывает), автоустановка переносит в `mcp_startup.json.prev`: счёт начинается с нуля. Если версия маркера — последняя поставленная автоматикой, попыток старта сверх
счётчика маркера в момент установки (маркер этой версии мог остаться от смоука того же
exe) не меньше двух, последняя — после установки, рабочего старта (`ok`) не было и с
последней попытки прошло не меньше двух минут (нет метки — отсчёт от последней записи
маркера), `bpmkit.exe` переименовывается в `bpmkit.exe.bad`, а на место возвращается
копия, снятая ЭТОЙ установкой; `bpmkit.exe.old` — только если копии нет, а установка шла с
подменой занятого файла (иначе `.old` остался от прежней подмены, и откат на него вернул
бы не ту версию). Пока жив процесс поставленной версии (маркер `mcp_runtime.json` этой
версии, запущенный после установки, и живой `pid`), откат откладывается: файл держит он,
а вердикт выносит его завершение. Откат — под замком машины. Версия попадает в
`releases.bad_versions` и больше автоматически не ставится (снять — `clear_bad_versions`:
кнопка окна и команда CLI). Для отката не нужен лицензионный
контекст: сломанный бинарь — это и есть CLI, у которого контекст спрашивается, поэтому
всё нужное для отката запоминается в момент установки.

**Проверка результата установки и ремонт.** Установщик работает в фоне, поэтому запуск
установщика — ещё не установка: событие `install_started`, запись `releases.auto` без
`verified_at`. Когда установщик закончил, `reconcile_pending` сверяет поставку на диске
(`verify_delivery`): версия `manifest.json` = поставленная, sha256 `bpmkit.exe` = сумма
релиза этой версии (если она известна по проверке), exe не остался прежним файлом
(сумма до установки), эталон `<exe>.sha256` = фактическая сумма, а в журнале установщика
нет метки незавершённого копирования `BPMKIT_PARTIAL`. Сошлось — событие
`applied` и `verified_at`; не сошлось — `install_partial`: смешанная поставка (например,
`manifest.json` новый, а `bpmkit.exe` прежний, потому что его держал другой процесс и
установщик ушёл в Abort посреди копирования). Это неудача версии (счётчик), а в
`releases.auto_repair` остаётся «чинить версию X»: следующий проход автоматики ставит ту
же версию заново, хотя `manifest.json` уже говорит, что она стоит (ремонт повтором
установщика, до `INSTALL_FAILURES_LIMIT` раз).

**Второй запуск при идущем.** Пока жив запущенный автоматикой установщик или замок
машины держит живой другой процесс, `busy_reason` отвечает причиной, и `execute`
выходит `waiting` сразу, до сети и подготовки (`installer_running` /
`busy_other_process`). Короткий CLI-процесс не должен держать образ `bpmkit.exe`, пока
установщик его заменяет: сервер BPMkit запускает фоновые `setup auto-update` из копии в
кэше версий, а установщик перед заменой exe ждёт его освобождения.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from standkit.platform import is_alive
from standkit.tempfiles import EXCLUSIVE_ATTEMPTS, create_exclusive

from . import fsutil, mcp_mutex, releases, staging
from .errors import ChannelError, CompanionError
from .state import utc_now_iso

__all__ = [
    "DECISIONS",
    "TRIGGERS",
    "STARTUP_MARKER_FILENAME",
    "decide",
    "rollout_for",
    "install_dir_writable",
    "self_relocate_active",
    "SELF_RELOCATE_FEATURE",
    "startup_marker_path",
    "read_startup_marker",
    "pending_record",
    "reconcile_pending",
    "verify_delivery",
    "busy_reason",
    "busy_payload",
    "repair_target",
    "maybe_rollback",
    "clear_bad_versions",
    "precheck",
    "execute",
    "error_payload",
]

DECISION_APPLIED = "applied"
DECISION_STAGED = "staged"
DECISION_WAITING = "waiting"
DECISION_SKIPPED = "skipped"
DECISION_ROLLED_BACK = "rolled_back"
DECISIONS = (DECISION_APPLIED, DECISION_STAGED, DECISION_WAITING, DECISION_SKIPPED,
             DECISION_ROLLED_BACK)

#: Кто позвал: вход пользователя и повтор по расписанию (задача Планировщика),
#: ручной запуск CLI, цикл релизов работающего диспетчера, выход из хоста (сервер BPMkit,
#: получив конец stdin, запускает `setup auto-update --trigger exit`; ожидание
#: исчезновения мьютекса — забота самой подкоманды, здесь это обычный проход политики).
TRIGGERS = ("logon", "schedule", "manual", "hub", "exit")

#: Признак поставки «сервер умеет самоперенос» — элемент `features` в `manifest.json`.
SELF_RELOCATE_FEATURE = "self_relocate"

#: Маркер старта новой версии — контракт с сервером BPMkit (тот же каталог, что у
#: `mcp_runtime.json`, см. `releases._runtime_marker_path`).
STARTUP_MARKER_FILENAME = "mcp_startup.json"

#: Сколько неудачных стартов подряд считается «версия не работает». Одна неудача — это
#: ещё и «пользователь закрыл хост посреди старта»; две подряд — уже закономерность.
ROLLBACK_MIN_ATTEMPTS = 2

#: Сколько секунд после последней попытки старта ждать, прежде чем решить, что она
#: неудачна: вторая попытка, возможно, ещё идёт (холодный старт onefile-exe под
#: антивирусом — десятки секунд).
ROLLBACK_GRACE_SEC = 120

#: Сколько плохих версий помнить (общая константа канала — её же использует ручной откат).
BAD_VERSIONS_KEEP = releases.BAD_VERSIONS_KEEP

#: После скольких неудачных автоматических запусков установщика одной и той же версии
#: автоматика перестаёт пробовать её снова (ручная кнопка по-прежнему доступна).
INSTALL_FAILURES_LIMIT = 3

#: Замок «одно автообновление на машину»: диспетчер и CLI, запущенный задачей
#: Планировщика, — разные процессы, и замок процесса (`runner._run_lock`) их не разводит.
LOCK_FILENAME = "autoupdate.lock"

#: Через сколько секунд замок считается брошенным (процесс-владелец умер, не убрав его).
LOCK_STALE_SEC = 900

#: Подкаталог копии бинаря, снятой перед автоматическим запуском установщика. Отдельный
#: подкаталог, а не `backups/`: уборка бэкапов (`releases.prune_backups`) удаляет там
#: всё, на что не ссылается история подмен «только exe».
AUTO_BACKUP_DIRNAME = "auto"

#: Причины, по которым режим ведёт себя как `notify`: подготовка в фоне продолжается.
_NOTIFY_LIKE = frozenset({"mode_notify", "machine_scope", "settings_unreadable"})

#: Сколько секунд после автоматического запуска установщика ждать, прежде чем
#: признать установку «не подтверждаемой», если версию поставки на диске прочитать
#: нельзя (`manifest.json` нет или он битый): ожидание подтверждения не вечное.
PENDING_UNVERIFIED_SEC = 6 * 3600

#: Суффикс эталона суммы рядом с бинарём (как у сборки: `<exe>.sha256`).
SHA256_SIDECAR_SUFFIX = releases.SHA256_SIDECAR_SUFFIX


# ======================================================================================
# Время
# ======================================================================================
def _aware(now) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, str):
        parsed = parse_iso(now)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> Optional[datetime]:
    """ISO-8601 (в том числе с `Z`) → aware datetime в UTC; мусор → `None`."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _same_version(a, b) -> bool:
    if not str(a or "").strip() or not str(b or "").strip():
        return False
    return releases.compare_versions(a, b) == 0


# ======================================================================================
# Политика (чистая функция)
# ======================================================================================
def _policy(decision: str, reason: str, *, stage: bool, apply: bool = False) -> dict:
    return {"decision": decision, "reason": reason, "stage": bool(stage), "apply": bool(apply)}


def decide(*, update_mode: str, available: bool, version: Optional[str],
           bad_versions=(), rollout: Optional[dict] = None, ring: str = "stable",
           now=None, install_writable: bool = True, pending_restart: bool = False,
           channel_enabled: bool = True, install_failures: int = 0,
           server_running: bool = False, self_relocate: bool = False,
           settings_readable: bool = True) -> dict:
    """Что делать с найденным релизом: `{decision, reason, stage, apply}`.

    Без сети, без диска, без часов (кроме переданных) — весь выбор здесь, исполнитель
    только выполняет. Порядок проверок — от «нечего обсуждать» к «можно ставить»:

    1. канал выключен / режим `off` / нет обновления — `skipped`, ничего не качаем;
    1а. номер новой версии не известен (не числовой) — `skipped / version_unknown`: без
       номера не проверить ни плохую версию, ни раскатку, ни что поставилось;
    2. версия помечена плохой или издатель поставил её раскатку на паузу — `skipped`, и
       скачивать её тоже незачем;
    3. настройки канала не прочитаны (`settings_unreadable`), режим `notify` или
       установка «для всех пользователей» — `skipped`, но подготовка в фоне идёт, как в
       `notify`;
    4. автоматический запуск установщика этой версии уже не удался `INSTALL_FAILURES_LIMIT`
       раз — `skipped` (не жжём установщик каждые два часа);
    5. раскатка не известна или кольцо `stable` ещё не наступило — `waiting` с подготовкой
       заранее (ко сроку файл уже проверен);
    6. предыдущая автоматическая установка ещё не подтверждена рабочим стартом — `staged`;
    7. MCP-сервер запущен, а самопереноса нет — `waiting / mcp_running` с подготовкой
       (поставим в окно простоя: выход из хоста, задача Планировщика);
    8. иначе — ставить.
    """
    mode = str(update_mode or "").strip().lower()
    if not channel_enabled:
        return _policy(DECISION_SKIPPED, "channel_disabled", stage=False)
    if mode == "off":
        return _policy(DECISION_SKIPPED, "mode_off", stage=False)
    if not available:
        return _policy(DECISION_SKIPPED, "no_update", stage=False)
    if not releases.is_numeric_version(version):
        return _policy(DECISION_SKIPPED, "version_unknown", stage=False)
    if any(_same_version(version, bad) for bad in (bad_versions or ())):
        return _policy(DECISION_SKIPPED, "bad_version", stage=False)
    if isinstance(rollout, dict) and rollout.get("paused") is True:
        return _policy(DECISION_SKIPPED, "paused", stage=False)
    if not settings_readable:
        return _policy(DECISION_SKIPPED, "settings_unreadable", stage=True)
    if mode != "auto":
        return _policy(DECISION_SKIPPED, "mode_notify", stage=True)
    if not install_writable:
        return _policy(DECISION_SKIPPED, "machine_scope", stage=True)
    if install_failures >= INSTALL_FAILURES_LIMIT:
        return _policy(DECISION_SKIPPED, "install_failed", stage=False)
    if not isinstance(rollout, dict):
        return _policy(DECISION_WAITING, "rollout_unknown", stage=True)
    if str(ring or "").strip().lower() != "early":
        stable_after = parse_iso(rollout.get("stable_after"))
        if stable_after is not None and _aware(now) < stable_after:
            return _policy(DECISION_WAITING, "ring", stage=True)
    if pending_restart:
        return _policy(DECISION_STAGED, "pending_restart", stage=True)
    if server_running and not self_relocate:
        return _policy(DECISION_WAITING, "mcp_running", stage=True)
    return _policy(DECISION_APPLIED, "policy_ok", stage=True, apply=True)


def rollout_for(rel: dict, version: Optional[str]) -> Optional[dict]:
    """Раскатка ИМЕННО этой версии из состояния или `None`, если её не знаем.

    Сведения в состоянии — про `latest` эндпоинта версий (`rollout_version`). Если
    проверка релиза нашла другую версию (издатель выложил файл, но ещё не обновил
    сведения о версии), это сведения не о ней — «не знаю», а не «паузы нет».
    """
    rollout = rel.get("rollout")
    if not isinstance(rollout, dict) or not str(version or "").strip():
        return None
    known = str(rel.get("rollout_version") or "").strip()
    if known and not _same_version(known, version):
        return None
    return dict(rollout)


#: Пространство имён BPMkit в `_meta` манифеста поставки: верхнеуровневые ключи схема
#: манифеста MCPB не допускает (упаковка падает), поэтому признаки поставки — здесь.
MANIFEST_META_NAMESPACE = "pro.bpmkit"


def _feature_list(value) -> Optional[set]:
    """Список строк → множество признаков; всё, что не список, — `None` («признаков нет»)."""
    if not isinstance(value, list):
        return None
    return {item.strip() for item in value if isinstance(item, str)}


def _manifest_features(binary: Path) -> set:
    """Признаки поставки из `manifest.json`: рядом с бинарём или в корне установки.

    Основной путь — `_meta["pro.bpmkit"]["features"]` (список строк); запасной —
    верхнеуровневый `features` (прежние сборки). Не список, нет ключа, не читается —
    признаков нет: самоперенос — разрешение подменять работающий файл, и «не понял формат»
    обязано означать «не разрешено».
    """
    for candidate in (binary.parent / "manifest.json",
                      releases._install_root_for(binary) / "manifest.json"):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            return set()
        meta = data.get("_meta")
        ours = meta.get(MANIFEST_META_NAMESPACE) if isinstance(meta, dict) else None
        found = set()
        primary = _feature_list(ours.get("features")) if isinstance(ours, dict) else None
        if primary:
            found |= primary
        fallback = _feature_list(data.get("features"))
        if fallback:
            found |= fallback
        return found
    return set()


def _pid_alive(pid) -> bool:
    """Жив ли процесс `pid` (мусор и неположительные — «нет»)."""
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    try:
        return bool(is_alive(number))
    except Exception:  # noqa: BLE001 - «не знаю» = «не доказано»
        return False


def _same_file(a, b) -> bool:
    """Один и тот же путь (без учёта регистра на Windows, с разрешением `..`)."""
    def norm(value) -> str:
        text = os.path.normcase(os.path.abspath(str(value)))
        return text
    try:
        return norm(a) == norm(b)
    except (TypeError, ValueError, OSError):
        return False


def _is_within(path, root) -> bool:
    """`path` лежит внутри каталога `root` (без учёта регистра на Windows)."""
    try:
        target = os.path.normcase(os.path.abspath(str(path)))
        base = os.path.normcase(os.path.abspath(str(root)))
        return os.path.commonpath([target, base]) == base
    except (TypeError, ValueError, OSError):
        return False


def self_relocate_active(binary_path) -> bool:
    """Работающий сервер исполняется из копии (самоперенос) — `bpmkit.exe` никто не держит.

    Все признаки обязательны:

    * поставка умеет самоперенос (`manifest.json`: `_meta["pro.bpmkit"]["features"]`,
      запасной путь — верхний `features`, содержит `self_relocate`);
    * работающий процесс это сделал: `mcp_runtime.json` — `relocated: true`, а
      `relocated_binary` (путь копии; `binary` у копии — установленный exe) существует и
      лежит НЕ в каталоге установки;
    * процесс маркера жив (`pid`) — маркер умершего процесса ничего не говорит о том,
      кто держит файл сейчас;
    * не виден мьютекс `BPMkitMcpServerPinned` — его держит сервер, работающий НЕ из
      копии (самоперенос выключен, откатился, проиграл гонку): второй хост с таким
      сервером держит сам `bpmkit.exe` (строгий детект: «нет» — только
      `ERROR_FILE_NOT_FOUND`).

    Одного «умеет» мало — процесс, запущенный из исходников или до обновления, исполняется
    из самого `bpmkit.exe`.
    """
    text = str(binary_path or "").strip()
    if not text:
        return False
    if SELF_RELOCATE_FEATURE not in _manifest_features(Path(text)):
        return False
    runtime = releases.read_runtime_marker()
    if not runtime or runtime.get("relocated") is not True:
        return False
    copy = str(runtime.get("relocated_binary") or "").strip()
    if not copy or _same_file(copy, text):
        return False
    if _is_within(copy, releases._install_root_for(Path(text))):
        return False
    try:
        if not Path(copy).is_file():
            return False
    except OSError:
        return False
    if not _pid_alive(runtime.get("pid")):
        return False
    return not mcp_mutex.pinned_server_running()


#: Сколько имён пробует проба записи каталога установки (`standkit.tempfiles`): повтор — только
#: при совпадении имени; отказ в доступе — сразу «нет».
WRITE_PROBE_ATTEMPTS = EXCLUSIVE_ATTEMPTS
WRITE_PROBE_PREFIX = ".bpmkit-write-probe-"


def install_dir_writable(binary_path) -> bool:
    """Доступен ли каталог бинаря MCP на запись БЕЗ повышения прав.

    Проверяется созданием файла, а не `os.access`: на Windows права решают ACL каталога,
    которые `os.access` не читает. Каталога нет — «нет».

    НЕ через `tempfile.mkstemp`: на Windows он принимает `PermissionError` за «имя занято
    каталогом» и перебирает имена до `os.TMP_MAX` (2 147 483 647 у UCRT) — в каталоге без
    права записи (установка «для всех пользователей» в Program Files) это бесконечный цикл
    на 100 % ядра. Здесь — `standkit.tempfiles.create_exclusive`: не больше
    `WRITE_PROBE_ATTEMPTS` попыток `O_CREAT|O_EXCL`; любой отказ, кроме совпадения имени, —
    сразу «нет».
    """
    text = str(binary_path or "").strip()
    if not text:
        return False
    directory = Path(text).parent
    try:
        if not directory.is_dir():
            return False
    except OSError:
        return False
    try:
        fd, name = create_exclusive(directory, prefix=WRITE_PROBE_PREFIX,
                                    attempts=WRITE_PROBE_ATTEMPTS)
    except OSError:
        return False
    try:
        os.close(fd)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    return True


# ======================================================================================
# Маркер старта и ожидающая подтверждения установка
# ======================================================================================
def startup_marker_path() -> Path:
    """`mcp_startup.json` — тот же каталог, что у `mcp_runtime.json`."""
    return releases._runtime_marker_path().parent / STARTUP_MARKER_FILENAME


def read_startup_marker() -> Optional[dict]:
    """Маркер старта новой версии, best-effort. `None` — нет, не читается, без версии.

    `mtime` — время последней записи файла (UTC ISO): запасная метка последней попытки
    старта, если `last_attempt_at` в маркере нет или она не разбирается.
    """
    path = startup_marker_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        mtime = _iso(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))
    except (OSError, ValueError, OverflowError):
        return None
    if not isinstance(data, dict):
        return None
    version = str(data.get("version") or "").strip()
    if not version:
        return None
    try:
        attempts = int(data.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    return {
        "version": version,
        "attempts": attempts,
        "ok": data.get("ok") is True,
        "first_attempt_at": data.get("first_attempt_at"),
        "last_attempt_at": data.get("last_attempt_at"),
        "ok_at": data.get("ok_at"),
        "mtime": mtime,
    }


def _after_install(record: dict, moment) -> bool:
    """Метка маркера старта позже автоустановки (`applied_at` записи `releases.auto`).

    Маркер ЭТОЙ версии мог появиться раньше установки (смоук или VM на машине кольца
    `early` запускали тот же exe до неё) — такая метка не доказывает ни рабочий старт, ни
    провал установленной версии. Нет любой из меток — «не доказано».
    """
    applied_at = parse_iso(record.get("applied_at"))
    stamp = parse_iso(moment) if isinstance(moment, str) else None
    return applied_at is not None and stamp is not None and stamp > applied_at


def pending_record(state) -> Optional[dict]:
    """Последняя автоматическая установка, ещё не подтверждённая рабочим стартом."""
    record = state.releases.get("auto")
    if not isinstance(record, dict) or not record.get("applied_version"):
        return None
    if record.get("confirmed_at"):
        return None
    return record


def _event(rel: dict, kind: str, *, src, dst, at: str, **extra) -> dict:
    event = {"kind": kind, "from": src or None, "to": dst or None, "at": at}
    event.update({key: value for key, value in extra.items() if value is not None})
    rel["last_auto_event"] = event
    return event


def _runtime_marker_confirms(record: dict, applied: str) -> bool:
    """Маркер работающего процесса (`mcp_runtime.json`) — поставленная версия, запущенная
    позже установки. Обе метки — `%Y-%m-%dT%H:%M:%SZ`, сравнение по времени."""
    runtime = releases.read_runtime_marker()
    if runtime is None or not _same_version(runtime.get("version"), applied):
        return False
    return _after_install(record, runtime.get("started_at"))


def _live_process_of(record: dict, applied: str) -> bool:
    """Процесс поставленной версии жив прямо сейчас: маркер `mcp_runtime.json` этой
    версии, запущенный позже установки, и его `pid` жив.

    Это НЕ подтверждение установки: процесс мог повиснуть, не дойдя до рабочего старта,
    а мьютекс держит любой сервер. Живость только ОТКЛАДЫВАЕТ автооткат (живой процесс
    держит файл, и вердикт выносит его завершение); подтверждает установку только явный
    `ok` маркера старта этой версии.
    """
    runtime = releases.read_runtime_marker()
    if runtime is None or not _same_version(runtime.get("version"), applied):
        return False
    if not _after_install(record, runtime.get("started_at")):
        return False
    return _pid_alive(runtime.get("pid"))


#: Стабильный ASCII-маркер журнала установщика (`/LOG`): отказ ДО копирования файлов
#: из-за запущенного MCP-сервера (без `/SWAPBUSY`). Контракт с установщиком BPMkit: тихий
#: режим не выбирает код выхода, различитель причины — журнал.
INSTALLER_LOG_DEFERRED = "BPMKIT_DEFERRED: server_running"

#: Запасной различитель — человеческие строки того же отказа в журнале установщиков,
#: которые ASCII-маркер ещё не пишут.
INSTALLER_LOG_CANCELLED = "установка отменена ДО копирования файлов"
INSTALLER_LOG_SERVER = "MCP-сервер (мьютекс"

#: Общий префикс ASCII-меток отказа установщика ДО копирования файлов: кроме
#: `server_running` ещё `exe_busy` (файл сервера держит не сервер, а другой процесс, и
#: установщик его не дождался). Поставка не тронута — это «подождём», а не неудача версии.
INSTALLER_LOG_DEFERRED_PREFIX = "BPMKIT_DEFERRED:"

#: ASCII-метка установщика «копирование началось и не завершилось» (замена exe не
#: удалась посреди установки): поставка может быть смешанной.
INSTALLER_LOG_PARTIAL = "BPMKIT_PARTIAL:"

#: ASCII-метка установщика: BPMkit стоит «для всех пользователей», а тихий запуск шёл без прав
#: администратора — ставить поверх нельзя, установщик ничего не тронул и вышел с кодом 1.
#: Это не неудача версии и не «подождём»: канал сам такую установку не обновит, нужен человек
#: с правами администратора.
INSTALLER_LOG_NEEDS_ADMIN = "BPMKIT_NEEDS_ADMIN: machine_install"

#: Сколько последних байт журнала установщика читать (причина отказа — в конце).
_INSTALLER_LOG_TAIL = 256 * 1024


def _installer_log_tail(log_path) -> list:
    """Хвост журнала установщика в нескольких кодировках (Inno пишет журнал в кодировке
    системы, старые сборки — в UTF-16). Нет файла — пустой список."""
    text = str(log_path or "").strip()
    if not text:
        return []
    try:
        with open(text, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _INSTALLER_LOG_TAIL))
            raw = fh.read()
    except OSError:
        return []
    return [raw.decode(encoding, errors="ignore") for encoding in ("utf-8", "utf-16", "cp1251")]


def _installer_refused_by_server(log_path) -> bool:
    """Установщик отказал ДО копирования файлов (по его журналу `/LOG`): работал MCP-сервер
    или файл сервера так и не освободился (`BPMKIT_DEFERRED: …`)."""
    for content in _installer_log_tail(log_path):
        if INSTALLER_LOG_PARTIAL in content:
            return False
        if INSTALLER_LOG_DEFERRED in content or INSTALLER_LOG_DEFERRED_PREFIX in content:
            return True
        if INSTALLER_LOG_CANCELLED in content and INSTALLER_LOG_SERVER in content:
            return True
    return False


def _installer_needs_admin(log_path) -> bool:
    """Установщик отказал: установка «для всех», а прав администратора нет. Метка -- строгим
    совпадением КОНЦА строки журнала (Inno ставит перед ней только время), не подстрокой."""
    for content in _installer_log_tail(log_path):
        for line in content.splitlines():
            if line.rstrip().endswith(INSTALLER_LOG_NEEDS_ADMIN):
                return True
    return False


def _installer_reported_partial(log_path) -> bool:
    """Установщик сам пометил незавершённое копирование (`BPMKIT_PARTIAL: …`)."""
    return any(INSTALLER_LOG_PARTIAL in content for content in _installer_log_tail(log_path))


def _norm_sha(value) -> str:
    text = str(value or "").strip().lower()
    if len(text) == 64 and all(ch in "0123456789abcdef" for ch in text):
        return text
    return ""


def _sidecar_sha(binary: Path) -> Optional[str]:
    """Сумма из эталона `<exe>.sha256` (формат sha256sum). Нет файла — `None`; файл есть,
    но не разбирается — пустая строка (это расхождение, а не «эталона нет»)."""
    side = binary.with_name(binary.name + SHA256_SIDECAR_SUFFIX)
    try:
        text = side.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    parts = text.strip().split()
    return _norm_sha(parts[0]) if parts else ""


def verify_delivery(binary, version, *, expected_sha256=None, previous_sha256=None,
                    previous_version=None) -> dict:
    """Сверка поставки на диске с ожидаемой версией после работы установщика.

    Проверки (каждая — код в `problems`):

    * `manifest_unreadable` / `manifest_version` — `manifest.json` не читается или его версия
      не `version`;
    * `exe_unreadable` — `bpmkit.exe` нет или он не читается;
    * `exe_sha256` — сумма exe не равна сумме релиза этой версии (`expected_sha256`, когда
      она известна по проверке релиза);
    * `exe_not_replaced` — сумма релиза не известна, а сумма exe равна сумме файла ДО установки
      (`previous_sha256`), хотя версия менялась: установщик положил `manifest.json` новой
      версии, а exe не заменил. При известной сумме релиза решает только она: после обрыва
      между exe и `manifest.json` повтор застаёт exe уже новым, и это не ошибка;
    * `sidecar` — эталон `<exe>.sha256` есть, а с фактической суммой exe не сходится.

    Возвращает `{ok, manifest, exe_sha256, sidecar_sha256, problems, detail}`; сама ничего не
    пишет и не бросает.
    """
    path = Path(str(binary or ""))
    problems: list = []
    notes: list = []
    manifest = releases.manifest_version(path) if str(binary or "").strip() else None
    if manifest is None:
        problems.append("manifest_unreadable")
        notes.append("manifest.json поставки не читается")
    elif not _same_version(manifest, version):
        problems.append("manifest_version")
        notes.append(f"manifest.json — версия {manifest}, ожидалась {version}")
    actual = ""
    try:
        actual = fsutil.sha256_file(path) if path.is_file() else ""
    except OSError:
        actual = ""
    if not actual:
        problems.append("exe_unreadable")
        notes.append(f"{path.name or 'bpmkit.exe'} не найден или не читается")
    expected = _norm_sha(expected_sha256)
    previous = _norm_sha(previous_sha256)
    if actual and expected and actual != expected:
        problems.append("exe_sha256")
        notes.append(f"{path.name} не от версии {version} (sha256 …{actual[-8:]}, "
                     f"ожидался …{expected[-8:]})")
    if (actual and previous and actual == previous and not expected
            and not _same_version(previous_version, version)):
        problems.append("exe_not_replaced")
        notes.append(f"{path.name} остался прежним (версии {previous_version or '—'})")
    sidecar = _sidecar_sha(path) if actual else None
    if actual and sidecar is not None and sidecar != actual:
        problems.append("sidecar")
        notes.append(f"эталон {path.name}{SHA256_SIDECAR_SUFFIX} не совпадает с файлом")
    return {
        "ok": not problems,
        "manifest": manifest,
        "exe_sha256": actual or None,
        "sidecar_sha256": sidecar or None,
        "problems": problems,
        "detail": "; ".join(notes),
    }


def _confirm(state, record: dict, applied: str, at: str, *, via: str = "") -> dict:
    """Установка подтверждена рабочим стартом: запись и установленная версия.

    `releases.current` пишет здесь путь установщика — он сам состояния канала не
    трогает, и без этой записи проверка релиза считала бы установленной прежнюю версию
    (и ставила бы новую снова). Путь «только exe» `current` уже записал при подмене.
    """
    record["confirmed_at"] = at
    if via:
        record["confirmed_via"] = via
    rel = state.releases
    _clear_repair(rel, applied)
    current = rel.get("current") if isinstance(rel.get("current"), dict) else {}
    if not _same_version(current.get("version"), applied):
        rel["current"] = {
            "version": applied,
            "path": record.get("binary") or None,
            "applied_at": record.get("applied_at"),
            "via": record.get("via") or None,
            "confirmed_at": at,
        }
    state.save()
    return {"kind": "confirmed", "version": applied}


def _clear_repair(rel: dict, version: str) -> None:
    repair = rel.get("auto_repair")
    if isinstance(repair, dict) and _same_version(repair.get("version"), version):
        rel["auto_repair"] = None


def repair_target(state) -> Optional[str]:
    """Версия, которую автоматика должна поставить заново (смешанная поставка), или `None`."""
    repair = state.releases.get("auto_repair")
    if not isinstance(repair, dict):
        return None
    version = str(repair.get("version") or "").strip()
    return version or None


def _aborted_mid_copy(state, record: dict) -> bool:
    """Установщик ЭТОЙ ожидающей установки закончил работу и сам пометил, что копирование
    не дошло до конца. Уже сверенная установка (`verified_at`) не пересматривается."""
    if record.get("via") != "installer" or record.get("verified_at"):
        return False
    launched = (releases.installer_status(state) or {}).get("launched") or {}
    return not launched.get("running") and _installer_reported_partial(launched.get("log"))


def reconcile_pending(state, *, now=None) -> Optional[dict]:
    """Подтвердить или снять ожидающую автоматическую установку. Сети не трогает.

    * маркер старта показывает рабочий старт поставленной версии — установка
      подтверждена, автоматика снова может ставить следующие версии; маркера старта нет
      вовсе (сервер версии без него) — подтверждает маркер работающего процесса
      `mcp_runtime.json` с этой версией, запущенный позже установки;
    * установщик закончил работу, а поставка на диске осталась прежней — запуск не
      удался (журнал установщика — в событии), счётчик неудач версии растёт, ожидание
      снимается: при следующей проверке автоматика попробует снова (до
      `INSTALL_FAILURES_LIMIT` раз).

    * живость процесса поставленной версии установку НЕ подтверждает (он мог
      повиснуть до рабочего старта) — только явный `ok` маркера старта этой версии;
    * версия поставки на диске не читается дольше `PENDING_UNVERIFIED_SEC` —
      `install_unverified` (считается неудачей версии, ожидание не вечное);
    * поставка осталась прежней, а установщик отказал из-за работающего сервера (его
      журнал: маркер `BPMKIT_DEFERRED: server_running`, запасной — русская строка
      отказа) — `install_deferred`: неудачей версии не считается, поставим в окно простоя;
    * установщик отказал меткой `BPMKIT_NEEDS_ADMIN` (BPMkit стоит «для всех», прав нет) —
      `elevation_required`: неудачей версии не считается, автоматика её не повторяет, человек
      видит, что обновить нужно от имени администратора.

    * установщик закончил, `manifest.json` — поставленная версия: поставка сверяется
      целиком (`verify_delivery`); сошлось — `installed` (событие `applied`, `verified_at`,
      дальше ждём рабочего старта), не сошлось — `install_partial`: смешанная поставка,
      неудача версии и `releases.auto_repair` (следующий проход ставит её заново);
    * установщик сам пометил незавершённое копирование (`BPMKIT_PARTIAL`) — тоже
      `install_partial`, какой бы ни была поставка: `manifest.json` и exe могли успеть
      замениться, а новые файлы диспетчера и канала откат установщика удаляет. Проверяется
      ДО подтверждения рабочим стартом: сервер с новым exe стартует и при неполной поставке.

    Подтверждение установщиком записывает `releases.current` (сам установщик состояние
    канала не трогает). Возвращает `{"kind": "confirmed"|"installed"|"install_partial"|
    "install_failed"|"install_unverified"|"install_deferred"|"elevation_required"}` или `None`
    (нечего делать).
    """
    record = pending_record(state)
    if record is None:
        return None
    rel = state.releases
    moment = _aware(now)
    at = _iso(moment)
    applied = str(record.get("applied_version") or "")
    if _aborted_mid_copy(state, record):
        launched = state.releases.get("installer_launched") or {}
        check = verify_delivery(record.get("binary") or "", applied,
                                expected_sha256=record.get("expected_sha256"),
                                previous_sha256=record.get("previous_sha256"),
                                previous_version=record.get("previous_version"))
        if check["ok"]:
            check["problems"] = ["installer_aborted"]
            check["detail"] = ("установщик прервался посреди копирования: часть файлов "
                               "поставки могла остаться прежней или быть удалена откатом")
        return _install_partial(state, record, applied, at, check, log=launched.get("log"))
    marker = read_startup_marker()
    if (marker is not None and marker["ok"] and _same_version(marker["version"], applied)
            and _after_install(record, marker.get("ok_at"))):
        return _confirm(state, record, applied, at)
    if marker is None and _runtime_marker_confirms(record, applied):
        # Сервер без маркера старта (версия до него) — подтверждение по маркеру
        # работающего процесса: поставленная версия запустилась ПОСЛЕ установки. Иначе
        # ожидание не снялось бы никогда, и автоматика встала бы на первой же версии.
        return _confirm(state, record, applied, at, via="runtime")
    if record.get("via") != "installer":
        return None
    launched = (releases.installer_status(state) or {}).get("launched") or {}
    if launched.get("running"):
        return None
    on_disk = releases.manifest_version(record.get("binary") or "")
    if on_disk is None:
        # Версию поставки прочитать нельзя: ни подтвердить, ни опровергнуть. Ждать
        # вечно нельзя (автоматика встала бы навсегда) — по истечении срока ожидание
        # снимается как «не подтверждено» и считается неудачей этой версии
        # (повторы ограничены `INSTALL_FAILURES_LIMIT`), а человек видит причину.
        applied_at = parse_iso(record.get("applied_at"))
        if applied_at is not None and (
                moment - applied_at).total_seconds() < PENDING_UNVERIFIED_SEC:
            return None
        return _install_not_confirmed(
            state, record, applied, at, kind="install_unverified", log=launched.get("log"),
            text=(f"Автоматическую установку версии {applied} не удалось подтвердить: "
                  f"manifest.json поставки не читается, рабочего старта новой версии не "
                  f"было. Проверьте установку BPMkit."))
    if _same_version(on_disk, applied):
        if record.get("verified_at"):
            return None
        check = verify_delivery(record.get("binary") or "", applied,
                                expected_sha256=record.get("expected_sha256"),
                                previous_sha256=record.get("previous_sha256"),
                                previous_version=record.get("previous_version"))
        if not check["ok"]:
            return _install_partial(state, record, applied, at, check, log=launched.get("log"))
        record["verified_at"] = at
        _clear_repair(rel, applied)
        _event(rel, "applied", src=record.get("previous_version"), dst=applied, at=at,
               via="installer", trigger=record.get("trigger"), verified=True)
        state.save()
        return {"kind": "installed", "version": applied}
    if _installer_needs_admin(launched.get("log")):
        rel["auto"] = None
        # Запомнить по версии: каталог установки бывает доступен на запись (C:\BPMkit), и без
        # этого следующий проход снова решил бы «ставить» и запускал установщик каждый цикл.
        rel["elevation_required_version"] = applied
        _event(rel, "elevation_required", src=record.get("previous_version"), dst=applied,
               at=at, log=launched.get("log"))
        state.mark("releases", "skipped",
                   f"Версия {applied} не установлена: BPMkit установлен для всех пользователей "
                   f"компьютера, и обновить его можно только с правами администратора. "
                   f"Запустите установщик BPMkit и согласитесь на запрос прав администратора "
                   f"(или попросите администратора компьютера).")
        state.save()
        return {"kind": "elevation_required", "version": applied}
    if _installer_refused_by_server(launched.get("log")):
        # Установщик отказал из-за работающего MCP-сервера (так говорит его журнал) —
        # это не неудача версии: ожидание снимается БЕЗ счёта, поставим в следующее окно
        # простоя. Мьютекс В МОМЕНТ СВЕРКИ ничего не доказывает: сервер мог подняться уже
        # после того, как установщик отработал (или не смог по другой причине).
        rel["auto"] = None
        _event(rel, "install_deferred", src=record.get("previous_version"), dst=applied,
               at=at, log=launched.get("log"))
        state.mark("releases", "ok",
                   f"Установка версии {applied} отложена: файл MCP-сервера был занят "
                   f"(сервер запущен или файл держал другой процесс). Повторим позже.")
        state.save()
        return {"kind": "install_deferred", "version": applied}
    return _install_not_confirmed(
        state, record, applied, at, kind="install_failed", log=launched.get("log"),
        text=(f"Автоматическая установка версии {applied} не завершилась: на диске "
              f"осталась версия {on_disk}. Журнал установщика: "
              f"{launched.get('log') or '—'}"))


def _install_partial(state, record: dict, applied: str, at: str, check: dict, *,
                     log) -> dict:
    """Смешанная поставка: неудача версии и задание «поставить её заново» (ремонт)."""
    rel = state.releases
    rel["auto_repair"] = {
        "version": applied,
        "previous_version": record.get("previous_version"),
        "at": at,
        "problems": list(check.get("problems") or []),
        "detail": check.get("detail") or "",
        "manifest": check.get("manifest"),
        "backup": record.get("backup"),
    }
    out = _install_not_confirmed(
        state, record, applied, at, kind="install_partial", log=log,
        text=(f"Автоматическая установка версии {applied} не завершилась и оставила "
              f"поставку в смешанном состоянии ({check.get('detail') or 'расхождение'}). "
              f"Установка будет повторена автоматически; если и она не пройдёт, "
              f"переустановите BPMkit полным установщиком. Журнал установщика: "
              f"{log or '—'}"),
        problems=list(check.get("problems") or []))
    out["problems"] = list(check.get("problems") or [])
    return out


def _install_not_confirmed(state, record: dict, applied: str, at: str, *, kind: str,
                           log, text: str, problems=None) -> dict:
    """Снять ожидание как неудачу версии: счётчик, событие, причина в статусе."""
    rel = state.releases
    failures = dict(rel.get("auto_failures") or {})
    failures[applied] = int(failures.get(applied) or 0) + 1
    rel["auto_failures"] = failures
    rel["auto"] = None
    _event(rel, kind, src=record.get("previous_version"), dst=applied, at=at, log=log,
           problems=problems or None)
    state.mark("releases", "error", text)
    state.save()
    return {"kind": kind, "version": applied}


# ======================================================================================
# Автооткат
# ======================================================================================
def _payload(decision: str, reason: str, *, version=None, current=None, artifact=None,
             trigger: str = "", ok: bool = True, detail: str = "") -> dict:
    return {
        "ok": bool(ok),
        "decision": decision,
        "reason": reason,
        "version": version or None,
        "current": current or None,
        "artifact": artifact,
        "trigger": trigger or None,
        "detail": detail or "",
    }


def _rollback_source(record: dict, binary: Path, old: Path) -> Optional[Path]:
    """Чем откатывать: копия ЭТОЙ установки, иначе `.old`, только если он от неё.

    Копия (`record["backup"]`) снята прямо перед установкой — это ровно прежняя версия.
    `bpmkit.exe.old` появляется только при подмене занятого файла (`/SWAPBUSY` или
    `apply_staged(swap_busy=True)`); без неё он остался от какой-то прежней подмены, и
    откат на него вернул бы не ту версию, а `current` соврал бы. Поэтому `.old` берётся,
    только если копии нет, а запись говорит, что эта установка шла с `swap_busy`.
    """
    backup = Path(str(record.get("backup") or "")) if record.get("backup") else None
    if backup is not None and backup.is_file():
        return backup
    if record.get("swap_busy") is True and old.is_file():
        return old
    return None


def _lock_path(state, *, ctx=None, record: Optional[dict] = None) -> Path:
    """Файл замка машины: рабочий каталог канала (`releases.companion_workdir`).

    Без контекста (автооткат, снятие запрета) — каталог, записанный установкой, иначе
    `companion` рядом с файлом состояния (там же, где рабочий каталог по умолчанию).
    """
    if ctx is not None:
        return releases.companion_workdir(ctx) / LOCK_FILENAME
    workdir = str((record or {}).get("workdir") or "").strip()
    if workdir:
        return Path(workdir) / LOCK_FILENAME
    return Path(state.path).parent / releases.COMPANION_DIRNAME / LOCK_FILENAME


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _rollback_due(state, moment) -> Optional[tuple]:
    """`(record, applied)`, если поставленную версию пора откатывать, иначе `None`.

    * маркер старта — этой версии и без `ok` позже установки (`ok` с меткой до неё —
      «залипший» от смоука той же версии — не в счёт);
    * попыток старта ПОСЛЕ установки не меньше `ROLLBACK_MIN_ATTEMPTS`: счётчик маркера
      минус его значение в момент установки (`startup_attempts_at_install`; маркер этой
      версии мог остаться от смоука до неё); сервер начал счёт заново — сам счётчик;
    * последняя попытка (нет метки — время записи маркера) позже установки и с неё прошло
      не меньше `ROLLBACK_GRACE_SEC`;
    * процесс этой версии не жив (`_live_process_of`): живой процесс держит файл, откат
      откладывается до его завершения.
    """
    record = pending_record(state)
    if record is None:
        return None
    marker = read_startup_marker()
    applied = str(record.get("applied_version") or "")
    if marker is None or not _same_version(marker["version"], applied):
        return None
    if marker["ok"] and _after_install(record, marker.get("ok_at")):
        return None
    # `ok` с меткой ДО установки — не про установленный файл (маркер той же версии от
    # смоука; при автоустановке он сбрасывается, см. `_reset_startup_marker`).
    baseline = _int(record.get("startup_attempts_at_install"))
    attempts = _int(marker["attempts"])
    new_attempts = attempts - baseline if attempts >= baseline else attempts
    if new_attempts < ROLLBACK_MIN_ATTEMPTS:
        return None
    last = parse_iso(marker.get("last_attempt_at")) or parse_iso(marker.get("mtime"))
    applied_at = parse_iso(record.get("applied_at"))
    if last is None or applied_at is None or last <= applied_at:
        return None
    if (moment - last).total_seconds() < ROLLBACK_GRACE_SEC:
        return None
    if _live_process_of(record, applied):
        return None
    return record, applied


def maybe_rollback(state, *, now=None, trigger: str = "") -> Optional[dict]:
    """Откатить автоматически поставленную версию, если она не дошла до рабочего старта.

    Лицензионный контекст не нужен (см. докстринг модуля). Откат — под замком машины
    (тот же, что у установки): условия проверяются заново по свежему состоянию с диска.
    Возвращает исход `rolled_back`/`waiting`/`skipped` либо `None`, если откатывать
    нечего.
    """
    moment = _aware(now)
    if _rollback_due(state, moment) is None:
        return None
    record = pending_record(state) or {}
    with _MachineLock(_lock_path(state, record=record)) as lock:
        if not lock.acquired:
            return _payload(DECISION_WAITING, "busy_other_process",
                            version=record.get("applied_version"),
                            current=record.get("previous_version"), trigger=trigger)
        _refresh_shared(state)
        due = _rollback_due(state, moment)
        if due is None:
            return None
        record, applied = due
        return _rollback(state, record, applied, moment, trigger=trigger)


def _rollback(state, record: dict, applied: str, moment, *, trigger: str) -> dict:
    """Сам откат (под замком машины): `.bad`, источник, синхронизация поставки."""
    rel = state.releases
    at = _iso(moment)
    previous = str(record.get("previous_version") or "").strip()
    binary = Path(str(record.get("binary") or ""))
    old = binary.with_name(binary.name + releases.OLD_SUFFIX)
    bad = binary.with_name(binary.name + releases.BAD_SUFFIX)
    source = _rollback_source(record, binary, old)

    bad_versions = [str(v) for v in (rel.get("bad_versions") or [])
                    if not _same_version(v, applied)]
    bad_versions.append(applied)
    rel["bad_versions"] = bad_versions[-BAD_VERSIONS_KEEP:]

    if source is None or not str(binary):
        rel["auto"] = None
        _event(rel, "rollback_failed", src=applied, dst=previous, at=at,
               detail="нет ни резервной копии этой установки, ни bpmkit.exe.old от неё",
               trigger=trigger or None)
        state.mark("releases", "error",
                   f"Версия {applied} не дошла до рабочего старта, откатить её нечем — "
                   f"переустановите BPMkit. Автоматически эта версия больше не ставится.")
        state.save()
        return _payload(DECISION_SKIPPED, "rollback_unavailable", version=applied,
                        current=previous, trigger=trigger, ok=False)

    try:
        if bad.exists():
            bad.unlink()
    except OSError:
        pass
    try:
        if binary.exists():
            os.replace(binary, bad)
    except OSError as exc:
        state.save()
        return _payload(DECISION_WAITING, "busy", version=applied, current=previous,
                        trigger=trigger, ok=False,
                        detail=f"не удалось отложить сломанный бинарь: {exc}")
    try:
        if source == old:
            os.replace(old, binary)
        else:
            tmp = binary.with_name(binary.name + ".rollback")
            fsutil.backup_copy(source, binary.parent, tmp.name)
            fsutil.replace_with_retry(tmp, binary)
    except OSError as exc:
        try:
            os.replace(bad, binary)
        except OSError:
            pass
        state.save()
        return _payload(DECISION_WAITING, "busy", version=applied, current=previous,
                        trigger=trigger, ok=False,
                        detail=f"не удалось вернуть прежний бинарь: {exc}")

    install_sync = releases._sync_install_companions(binary, previous)
    rel["current"] = {
        "version": previous or None,
        "path": str(binary),
        "applied_at": at,
        "rolled_back_from": applied,
        "install_sync": install_sync,
    }
    rel["restart_required"] = True
    rel["auto"] = None
    _event(rel, "rolled_back", src=applied, dst=previous, at=at, trigger=trigger or None)
    state.mark("releases", "ok",
               f"Версия {applied} не дошла до рабочего старта и откачена до "
               f"{previous or 'предыдущей'}. Перезапустите приложение, чтобы MCP-сервер "
               f"запустился из вернувшегося файла. Эта версия больше не ставится "
               f"автоматически.")
    state.save()
    return _payload(DECISION_ROLLED_BACK, "startup_failed", version=applied,
                    current=previous, trigger=trigger,
                    artifact={"binary": str(binary), "bad": str(bad),
                              "source": str(source), "install_sync": install_sync})


def clear_bad_versions(state, *, version: Optional[str] = None) -> dict:
    """Снять запрет автоматики: `releases.bad_versions` и счётчик неудачных запусков.

    Явное действие человека (CLI `clear-bad-versions`, кнопка окна «Обновления»): версия,
    помеченная плохой (откат после неудачного старта, ручной откат) или исчерпавшая
    `INSTALL_FAILURES_LIMIT`, снова может ставиться автоматически. `version` — снять
    только её, иначе — все. Ничего не ставит само и сети не трогает. Под замком машины:
    иначе автоматика другого процесса могла бы записать свои ключи поверх.
    """
    with _MachineLock(_lock_path(state)) as lock:
        if not lock.acquired:
            raise ChannelError(
                "Автоматическое обновление сейчас выполняется другим процессом — "
                "повторите через минуту", kind="local_io")
        return _clear_bad_versions(state, version=version)


def _clear_bad_versions(state, *, version: Optional[str]) -> dict:
    _refresh_shared(state)
    rel = state.releases
    wanted = str(version or "").strip()
    bad = [str(item) for item in (rel.get("bad_versions") or [])]
    failures = dict(rel.get("auto_failures") or {})

    def _hit(item) -> bool:
        return not wanted or _same_version(item, wanted)

    elevation = str(rel.get("elevation_required_version") or "").strip()
    cleared = sorted({item for item in bad if _hit(item)}
                     | {item for item in failures if _hit(item)}
                     | ({elevation} if elevation and _hit(elevation) else set()),
                     key=releases.parse_version)
    rel["bad_versions"] = [item for item in bad if not _hit(item)]
    rel["auto_failures"] = {key: value for key, value in failures.items() if not _hit(key)}
    # явное действие пользователя снимает и запрет «нужны права администратора»
    if elevation and _hit(elevation):
        rel["elevation_required_version"] = None
    state.save()
    return {"cleared": cleared, "bad_versions": list(rel["bad_versions"]),
            "reason": "bad_versions_cleared" if cleared else "nothing_to_clear"}


# ======================================================================================
# Исполнитель
# ======================================================================================
def _mode_of(settings) -> str:
    from standkit_hub.config import effective_update_mode

    return effective_update_mode(settings)


def precheck(settings, *, trigger: str = "") -> Optional[dict]:
    """Исход БЕЗ сети, если автоматике делать нечего по настройкам, иначе `None`."""
    if not bool(getattr(settings, "enabled", False)):
        return _payload(DECISION_SKIPPED, "channel_disabled", trigger=trigger)
    if _mode_of(settings) == "off":
        return _payload(DECISION_SKIPPED, "mode_off", trigger=trigger)
    return None


#: kind отказа канала → (решение, причина). Всё retriable, чего здесь нет, — `waiting`.
_ERROR_DECISIONS = {
    "elevation_required": (DECISION_SKIPPED, "machine_scope"),
    "requires_installer": (DECISION_SKIPPED, "requires_installer"),
    "mcp_running": (DECISION_WAITING, "busy"),
    "local_io": (DECISION_WAITING, "busy"),
}


def error_payload(exc: CompanionError, *, version=None, current=None, artifact=None,
                  trigger: str = "") -> dict:
    """Типизированный отказ канала → исход автообновления (наружу не бросаем)."""
    kind = str(getattr(exc, "kind", "") or "unknown")
    decision, reason = _ERROR_DECISIONS.get(kind, (
        DECISION_WAITING if getattr(exc, "retriable", False) else DECISION_SKIPPED, kind))
    detail = getattr(exc, "detail", "") or str(exc)
    return _payload(decision, reason, version=version, current=current, artifact=artifact,
                    trigger=trigger, ok=False, detail=detail)


def _as_companion_error(exc: BaseException) -> CompanionError:
    """Незнакомое исключение → типизированный retriable-отказ (`kind="unknown"`)."""
    if isinstance(exc, CompanionError):
        return exc
    return ChannelError("Непредвиденный сбой автоматического обновления", kind="unknown",
                        detail=f"{type(exc).__name__}: {exc}")


def _artifact(kind: str, record: dict, *, reused: bool) -> dict:
    return {
        "kind": kind,
        "version": record.get("version") or None,
        "filename": record.get("filename") or None,
        "path": record.get("path") or None,
        "sha256": record.get("sha256") or None,
        "reused": bool(reused),
    }


def _stage_artifact(client, state, ctx, check: dict, version: str) -> dict:
    """Подготовить артефакт целевой версии: подписанный установщик, иначе — бинарь.

    Уже подготовленный и проверенный файл той же версии не качается второй раз.
    """
    target = version if releases.is_numeric_version(version) else "latest"
    staged = releases.installer_status(state).get("staged")
    if staged and _same_version(staged.get("version"), version):
        return _artifact("installer", staged, reused=True)
    try:
        with staging.tracking(state.path, "installer", version) as settle:
            record = releases.stage_installer(client, state, ctx, target)
            settle(record)
        return _artifact("installer", record, reused=False)
    except ChannelError as exc:
        if exc.kind != "installer_not_available":
            raise
    if check.get("requires_installer"):
        raise ChannelError(
            f"Версия {version or 'обновления'} ставится только установщиком, а установщик "
            f"для неё издателем не опубликован — автоматическая установка невозможна",
            kind="requires_installer")
    staged_exe = releases.staged_info(state)
    if staged_exe and _same_version(staged_exe.get("version"), version):
        return _artifact("exe", staged_exe, reused=True)
    exe_target = target if target != "latest" else (check.get("target") or "latest")
    with staging.tracking(state.path, "release", version) as settle:
        record = releases.stage(client, state, ctx, exe_target)
        settle(record)
    return _artifact("exe", record, reused=False)


def _backup_before_install(ctx, binary: Path, current) -> Optional[str]:
    """Копия работающего бинаря перед запуском установщика — запасная точка отката.

    `bpmkit.exe.old` установщик оставляет только когда файл был занят; копия нужна на
    случай, когда хост был закрыт и установщик перезаписал файл на месте. Лучшее
    старание: не удалась копия — установка всё равно идёт (откат тогда опирается на
    `.old`, а при его отсутствии честно сообщает, что откатить нечем).
    """
    if not binary.is_file():
        return None
    directory = releases.companion_workdir(ctx) / releases.BACKUP_DIRNAME / AUTO_BACKUP_DIRNAME
    name = (f"{binary.stem}-{releases._safe_component(str(current or ''))}"
            f"-{releases._safe_component(utc_now_iso())}{binary.suffix}")
    try:
        if directory.is_dir():
            for entry in directory.iterdir():
                if entry.is_file():
                    try:
                        entry.unlink()
                    except OSError:
                        pass
        copied = fsutil.backup_copy(binary, directory, name)
    except OSError:
        return None
    return str(copied) if copied else None


class _MachineLock:
    """Замок «одно автообновление на машину» — файл, созданный с `O_EXCL`.

    Брошенным замок считается, если процесс-владелец (`pid` в файле) уже не жив — сразу,
    не дожидаясь срока, — или если замку больше `LOCK_STALE_SEC` (владелец не известен
    или pid переиспользован). Живой владелец со свежим замком — «занято».
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.acquired = False

    def _abandoned(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            age = 0.0
        if age >= LOCK_STALE_SEC:
            return True
        try:
            owner = json.loads(self.path.read_text(encoding="utf-8")).get("pid")
        except (OSError, ValueError, AttributeError):
            return False
        if owner is None:
            return False
        return not _pid_alive(owner)

    def __enter__(self) -> "_MachineLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if not self._abandoned():
                    return self
                try:
                    self.path.unlink()
                except OSError:
                    return self
                continue
            except OSError:
                return self
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "at": utc_now_iso()}))
            self.acquired = True
            return self
        return self

    def __exit__(self, *exc_info) -> None:
        if self.acquired:
            try:
                self.path.unlink()
            except OSError:
                pass


def busy_reason(state, *, ctx=None, now=None) -> Optional[str]:
    """Почему автообновление сейчас запускать нельзя, или `None`.

    * `installer_running` — жив установщик, запущенный автоматикой или кнопкой
      (`releases.installer_launched`): он прямо сейчас заменяет файлы поставки, и второму
      проходу там делать нечего — тем более держать `bpmkit.exe`;
    * `busy_other_process` — замок машины держит другой живой процесс (свежий замок).

    Без сети и без лицензионного контекста — для раннего выхода `execute` и CLI.
    """
    _refresh_shared(state)
    now_iso = _iso(_aware(now)) if now is not None else None
    try:
        launched = (releases.installer_status(state, now_iso=now_iso) or {}).get("launched") or {}
    except TypeError:
        launched = (releases.installer_status(state) or {}).get("launched") or {}
    if launched.get("running"):
        return "installer_running"
    record = state.releases.get("auto")
    lock = _MachineLock(_lock_path(state, ctx=ctx,
                                   record=record if isinstance(record, dict) else None))
    try:
        exists = lock.path.exists()
    except OSError:
        exists = False
    if exists and not lock._abandoned():
        try:
            owner = json.loads(lock.path.read_text(encoding="utf-8")).get("pid")
        except (OSError, ValueError, AttributeError):
            owner = None
        if owner is None or _int(owner) != os.getpid():
            return "busy_other_process"
    return None


def busy_payload(state, *, ctx=None, trigger: str = "", now=None) -> Optional[dict]:
    """Исход `waiting` с причиной занятости (см. `busy_reason`) или `None`."""
    reason = busy_reason(state, ctx=ctx, now=now)
    if reason is None:
        return None
    return _payload(DECISION_WAITING, reason, trigger=trigger,
                    detail="автообновление уже идёт")


def _remember(state, payload: dict, at: str) -> dict:
    state.releases["last_auto_decision"] = {
        "decision": payload.get("decision"),
        "reason": payload.get("reason"),
        "version": payload.get("version"),
        "trigger": payload.get("trigger"),
        "at": at,
    }
    try:
        state.save()
    except OSError:
        pass
    return payload


def _refresh_shared(state) -> None:
    """Общие ключи состояния — с диска (их пишет и другой процесс, см.
    `state.SHARED_KEYS`). Best-effort: нечитаемый файл память не трогает."""
    refresh = getattr(state, "refresh_shared", None)
    if refresh is None:
        return
    try:
        refresh()
    except Exception:  # noqa: BLE001 - чтение состояния best-effort
        pass


def _evaluate(state, ctx, settings, check: dict, binary: Path, moment) -> tuple:
    """Политика по ТЕКУЩЕМУ состоянию: `(policy, version, current, relocated)`.

    Установленная версия пересчитывается (`releases._current_version`: состояние и
    `manifest.json` поставки), а не берётся из `check`: между проверкой и этим местом
    другой процесс мог поставить ту же версию.
    """
    rel = state.releases
    version = str(check.get("latest") or "").strip()
    current = releases._current_version(state, ctx) or check.get("current")
    available = bool(check.get("available"))
    if (available and releases.is_numeric_version(version)
            and releases.is_numeric_version(current)
            and releases.compare_versions(version, current) <= 0):
        available = False
    if _repairing(state, version, current):
        # Смешанная поставка этой версии: manifest.json уже говорит «стоит», но exe — нет.
        # Ставим ту же версию заново (ремонт повтором установщика).
        available = True
    failures = rel.get("auto_failures") or {}
    # Эта версия уже упёрлась в «нужны права администратора» -- до смены версии (или явной
    # очистки) не ставим: исход skipped / machine_scope, как у установки «для всех».
    needs_admin = bool(version) and _same_version(rel.get("elevation_required_version"), version)
    server_running = mcp_mutex.server_mutex_exists(strict=True)
    relocated = server_running and self_relocate_active(binary)
    # Пробу записи в каталог установки — только в режиме auto: в notify/off `decide` до
    # неё не доходит, а лишний файл в Program Files каждые 2 ч ни к чему.
    mode = _mode_of(settings)
    policy = decide(
        update_mode=mode,
        available=available,
        version=version,
        bad_versions=rel.get("bad_versions") or (),
        rollout=rollout_for(rel, version),
        ring=str(getattr(settings, "update_ring", "") or "stable"),
        now=moment,
        install_writable=(False if needs_admin else install_dir_writable(binary)
                          if str(mode or "").strip().lower() == "auto" else True),
        pending_restart=pending_record(state) is not None,
        channel_enabled=bool(getattr(settings, "enabled", True)),
        install_failures=int(failures.get(version) or 0) if isinstance(failures, dict) else 0,
        server_running=server_running,
        self_relocate=relocated,
        settings_readable=not str(getattr(settings, "load_problem", "") or ""),
    )
    return policy, version, current, relocated


def _repairing(state, version, current) -> bool:
    """Нужен ли ремонт найденной версии: `releases.auto_repair` — она же, и поставка
    по `manifest.json` числится именно ею (иначе это обычное обновление)."""
    target = repair_target(state)
    if not target or not _same_version(target, version):
        return False
    return not current or _same_version(current, target)


def _expected_exe_sha(state, check: dict, version: str) -> Optional[str]:
    """Сумма exe релиза `version`: из проверки (`/meta` бинаря той же версии) или из
    подготовленного бинаря той же версии. Не известна — `None` (сверка без неё)."""
    if _same_version(check.get("latest"), version):
        sha = _norm_sha(check.get("sha256"))
        if sha:
            return sha
    staged = state.releases.get("staged")
    if isinstance(staged, dict) and _same_version(staged.get("version"), version):
        return _norm_sha(staged.get("sha256")) or None
    return None


def execute(state, session, settings, *, trigger: str = "manual", now=None,
            check: Optional[dict] = None) -> dict:
    """Проверка → политика → подготовка → установка. Исход — словарь, не исключение.

    Исключение поднимается только из самой ПРОВЕРКИ релиза (`releases.check`): это та
    же ошибка, что у цикла `releases` в режиме `notify`, и разбирает её тот же код
    (`runner._execute`: нет лицензии — цикл встаёт, сеть — повтор). Подготовка и
    установка ошибок наружу не бросают: проверка уже состоялась, а «не скачалось» или
    «файл занят» — повод подождать, а не остановить канал.

    Два процесса (диспетчер и CLI из задачи Планировщика) делят файл состояния: под
    замком машины общие ключи перечитываются с диска и политика считается ЗАНОВО —
    решение «ставить» принимается по тому, что уже сделал другой. Мьютекс сервера и
    самоперенос проверяются ещё раз прямо перед установкой: подготовка (скачивание)
    могла длиться минуты.
    """
    moment = _aware(now)
    at = _iso(moment)
    client, ctx = session.client, session.ctx
    _refresh_shared(state)
    busy = busy_payload(state, ctx=ctx, trigger=trigger, now=moment)
    if busy is not None:
        # Второй проход при идущем (установщик работает или замок у живого процесса):
        # ни сети, ни подготовки — выйти сразу.
        return _remember(state, busy, at)
    if check is None:
        check = releases.check(client, state, ctx)
    binary = Path(str(getattr(ctx, "binary_path", "") or ""))
    policy, version, current, _relocated = _evaluate(state, ctx, settings, check, binary,
                                                     moment)
    payload = _payload(policy["decision"], policy["reason"], version=version,
                       current=current, trigger=trigger)
    if not policy["stage"]:
        return _remember(state, payload, at)

    with _MachineLock(_lock_path(state, ctx=ctx)) as lock:
        if not lock.acquired:
            return _remember(state, _payload(DECISION_WAITING, "busy_other_process",
                                             version=version, current=current,
                                             trigger=trigger), at)
        _refresh_shared(state)
        policy, version, current, _relocated = _evaluate(state, ctx, settings, check,
                                                         binary, moment)
        payload = _payload(policy["decision"], policy["reason"], version=version,
                           current=current, trigger=trigger)
        if not policy["stage"]:
            return _remember(state, payload, at)
        try:
            artifact = _stage_artifact(client, state, ctx, check, version)
        except Exception as exc:  # noqa: BLE001 - исход, а не исключение (см. докстринг)
            failed = error_payload(_as_companion_error(exc), version=version,
                                   current=current, trigger=trigger)
            if policy["reason"] in _NOTIFY_LIKE and failed["decision"] == DECISION_WAITING:
                # notify-подобный режим: установки и так не будет, причина — режим, а
                # неудавшаяся подготовка — подробность.
                failed["decision"], failed["reason"] = DECISION_SKIPPED, policy["reason"]
            return _remember(state, failed, at)
        payload["artifact"] = artifact
        if not _same_version(artifact.get("version"), version):
            # Подготовлен файл не той версии, которую разрешила политика (плохую версию,
            # раскатку и сбои проверяли для `version`) — ставить его нельзя.
            return _remember(state, _payload(
                DECISION_SKIPPED, "artifact_version_mismatch", version=version,
                current=current, artifact=artifact, trigger=trigger, ok=False,
                detail=f"подготовлена версия {artifact.get('version') or '—'}, "
                       f"ожидалась {version}"), at)
        if not policy["apply"]:
            return _remember(state, payload, at)

        launched = releases.installer_status(state).get("launched") or {}
        if launched.get("running"):
            return _remember(state, _payload(DECISION_WAITING, "installer_running",
                                             version=version, current=current,
                                             artifact=artifact, trigger=trigger), at)
        server_running = mcp_mutex.server_mutex_exists(strict=True)
        relocated = server_running and self_relocate_active(binary)
        if server_running and not relocated:
            return _remember(state, _payload(DECISION_WAITING, "mcp_running",
                                             version=version, current=current,
                                             artifact=artifact, trigger=trigger), at)
        return _remember(state, _apply(state, ctx, artifact, binary=binary,
                                       version=version, current=current,
                                       trigger=trigger, at=at, payload=payload,
                                       swap_busy=relocated,
                                       expected_sha256=_expected_exe_sha(state, check,
                                                                         version),
                                       repair=_repairing(state, version, current)), at)


def _reset_startup_marker(version: str) -> Optional[str]:
    """Сбросить маркер старта ТОЙ ЖЕ версии перед её автоустановкой. `None` — готово.

    Сервер BPMkit для той же версии `ok`/`ok_at` не сбрасывает, а только прибавляет
    попытки. Маркер этой версии, оставшийся ДО установки (сервер из исходников, смоук, VM
    на машине кольца `early`), с `ok=true` сделал бы ожидание вечным (`ok_at` до
    установки — не подтверждение) и выключил бы откат. Поэтому он атомарно переносится
    в `mcp_startup.json.prev` (под замком машины — зовёт `_apply`), и счёт новой
    установки начинается с нуля. Маркер другой версии не трогается: сервер новой версии
    начнёт свой. Не удалось перенести — текст причины: ставить нельзя.
    """
    marker = read_startup_marker()
    if marker is None or not _same_version(marker["version"], version):
        return None
    path = startup_marker_path()
    try:
        os.replace(path, path.with_name(path.name + ".prev"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return str(exc)
    return None


def _apply(state, ctx, artifact: dict, *, binary: Path, version: str, current,
           trigger: str, at: str, payload: dict, swap_busy: bool = False,
           expected_sha256: Optional[str] = None, repair: bool = False) -> dict:
    """Установка подготовленного артефакта (под замком машины).

    `swap_busy` — только при самопереносе работающего сервера (`self_relocate_active`):
    тогда установщику передаётся `/SWAPBUSY`, пути «только exe» — переименование занятого
    файла. Сервер не запущен — подменять нечего, ключ не нужен.

    Запись «поставлено автоматически» делается ДО запуска установщика: установщик
    первым делом останавливает диспетчер, и запись, отложенная «на после запуска»,
    могла бы не успеть на диск — а без неё некому ни подтвердить новую версию, ни
    откатить её. Не удалось запустить — запись возвращается к прежней.

    Установщик работает в фоне: его запуск — событие `install_started`, а не `applied`.
    `applied` пишет `reconcile_pending`, когда установщик закончил и поставка на диске
    сошлась (`verify_delivery`: версия, сумма exe релиза `expected_sha256`, exe заменён —
    сумма до установки `previous_sha256`, эталон суммы). Путь «только exe» синхронный и
    сверяет сумму сам — там `applied` сразу. `repair` — повтор установки версии, которая
    легла смешанной поставкой (`releases.auto_repair`).
    """
    rel = state.releases
    before_auto = rel.get("auto")
    before_event = rel.get("last_auto_event")
    via = "installer" if artifact["kind"] == "installer" else "exe"
    problem = _reset_startup_marker(version)
    if problem:
        return _payload(DECISION_WAITING, "startup_marker_busy", version=version,
                        current=current, artifact=artifact, trigger=trigger, ok=False,
                        detail=f"маркер старта той же версии не сброшен: {problem}")
    backup = _backup_before_install(ctx, binary, current) if via == "installer" else None
    previous_sha = None
    if via == "installer":
        try:
            previous_sha = fsutil.sha256_file(binary) if binary.is_file() else None
        except OSError:
            previous_sha = None
    # Счётчик маркера старта ЭТОЙ версии в момент установки (после сброса — 0): попытки
    # сверх него — уже запуски установленного файла.
    marker = read_startup_marker()
    attempts_before = (_int(marker["attempts"])
                       if marker is not None and _same_version(marker["version"], version)
                       else 0)
    rel["auto"] = {
        "applied_version": version,
        "previous_version": str(current or "") or None,
        "binary": str(binary),
        "backup": backup,
        "via": via,
        "applied_at": at,
        "trigger": trigger or None,
        # `/SWAPBUSY` (или переименование пути «только exe») разрешён этой установке:
        # только тогда `bpmkit.exe.old` может быть прежней версией ОТ НЕЁ (откат).
        "swap_busy": bool(swap_busy),
        "startup_attempts_at_install": attempts_before,
        # каталог замка машины для автоотката (у него нет лицензионного контекста).
        "workdir": str(releases.companion_workdir(ctx)),
        # сверка результата установки (`verify_delivery`): сумма exe релиза этой версии
        # (если известна) и сумма exe до установки.
        "expected_sha256": _norm_sha(expected_sha256) or None,
        "previous_sha256": previous_sha,
        "repair": bool(repair) or None,
        "verified_at": None,
        "confirmed_at": None,
    }
    _event(rel, "install_started" if via == "installer" else "applied", src=current,
           dst=version, at=at, via=via, trigger=trigger or None, swap_busy=bool(swap_busy),
           repair=bool(repair) or None)
    try:
        state.save()
    except OSError:
        pass
    try:
        if via == "installer":
            result = releases.apply_installer(state, ctx, target=artifact["version"],
                                              swap_busy=bool(swap_busy))
        else:
            result = releases.apply_staged(state, ctx, swap_busy=bool(swap_busy))
            rel["auto"]["backup"] = result.get("backup")
            rel["auto"]["swap_busy"] = bool(result.get("old_path"))
            rel["auto"]["verified_at"] = at
            _clear_repair(rel, version)
    except Exception as exc:  # noqa: BLE001 - исход, а не исключение
        rel["auto"] = before_auto
        rel["last_auto_event"] = before_event
        try:
            state.save()
        except OSError:
            pass
        return error_payload(_as_companion_error(exc), version=version, current=current,
                             artifact=artifact, trigger=trigger)
    try:
        state.save()
    except OSError:
        pass
    out = dict(payload)
    out["artifact"] = dict(artifact, result={
        key: value for key, value in (result or {}).items()
        if key in ("pid", "log", "launched", "applied", "old_path", "restart_required")})
    return out
