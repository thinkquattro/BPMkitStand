# -*- coding: utf-8 -*-
"""Гейт правила R18: у каждого выпуска в docs/CHANGELOG.md есть строка-ссылка на PyPI.

Формат Keep a Changelog: раздел `## [X.Y.Z] — дата` и внизу файла строка
`[X.Y.Z]: https://pypi.org/project/standkit/X.Y.Z/`. Ссылку раньше вносили руками после
выкладки и забывали (для 0.12.16 её не было); теперь её готовит `tools/publish_standkit.py`
(dev-репо BPMkit-dev, шаг docs-sync), а этот тест не даёт пропуску вернуться.

Граница `FIRST_COVERED`: разделы 0.12.0..0.12.9 ссылок никогда не имели (их ввели с 0.12.10).
Задним числом их не проставляем -- часть тех версий могла не выходить на PyPI, а ссылка на
несуществующую страницу хуже отсутствия. Правило действует для версий >= FIRST_COVERED.

Самый новый раздел (верхний `## [X.Y.Z]`) от правила освобождён: релизная ветка и main
после её мержа несут раздел ДО выкладки на PyPI, а ссылку docs-sync добавляет только
после выкладки (по той же причине -- не ссылаться на несуществующую страницу). Без
исключения гейт был красным в каждом окне «раздел смержен, пакет ещё не выложен» --
на релизной ветке всегда, на main до PR со ссылками. Пропуск ссылки у выложенной
версии гейт ловит, как только над ней появляется следующий раздел.
"""
import os
import re

CHANGELOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "docs", "CHANGELOG.md")
FIRST_COVERED = (0, 12, 10)

#: Выпуски, которые на PyPI не выходили: следующий PATCH поднят до выкладки (0.12.40 и 0.12.41 наружу
#: не выходили, вместо них выходит 0.12.42; вместо 0.12.44 и 0.12.45 -- 0.12.46;
#: вместо 0.12.47 и 0.12.48 -- 0.12.49; вместо 0.12.50, 0.12.51, 0.12.52, 0.12.53 и 0.12.54 -- 0.12.55). Ссылка на несуществующую страницу хуже
#: отсутствия, поэтому такие версии перечислены здесь явно.
NOT_ON_PYPI = {"0.12.40", "0.12.41", "0.12.44", "0.12.45", "0.12.47", "0.12.48", "0.12.50",
               "0.12.51", "0.12.52", "0.12.53", "0.12.54"}

_HEADER = re.compile(r"^## \[(\d+\.\d+\.\d+)\]", re.MULTILINE)
_LINK = re.compile(r"^\[(\d+\.\d+\.\d+)\]:\s*(\S+)\s*$", re.MULTILINE)


def _vt(version):
    return tuple(int(x) for x in version.split("."))


def _text():
    with open(CHANGELOG, encoding="utf-8-sig", newline="") as fh:
        return fh.read()


def _releases_requiring_link(headers):
    """Версии, которым ссылка обязана быть: все >= FIRST_COVERED, кроме самой новой
    (её раздел живёт до выкладки на PyPI -- см. докстринг модуля)."""
    covered = [v for v in headers if _vt(v) >= FIRST_COVERED]
    if not covered:
        return []
    newest = max(covered, key=_vt)
    return [v for v in covered if v != newest and v not in NOT_ON_PYPI]


def test_every_release_since_first_covered_has_pypi_link():
    text = _text()
    links = dict(_LINK.findall(text))
    missing = [v for v in _releases_requiring_link(_HEADER.findall(text))
               if v not in links]
    assert not missing, (
        "в docs/CHANGELOG.md нет строк-ссылок для: {}. Добавьте внизу файла "
        "`[X.Y.Z]: https://pypi.org/project/standkit/X.Y.Z/` (их готовит docs-sync "
        "tools/publish_standkit.py после выкладки на PyPI).".format(", ".join(missing)))


def test_links_point_to_the_matching_pypi_page():
    bad = [(v, url) for v, url in _LINK.findall(_text())
           if url != "https://pypi.org/project/standkit/{}/".format(v)]
    assert not bad, "ссылка не на свою страницу PyPI: {}".format(bad)


def test_no_link_without_release_section():
    text = _text()
    headers = set(_HEADER.findall(text))
    orphans = [v for v, _u in _LINK.findall(text) if v not in headers]
    assert not orphans, "ссылки без раздела `## [X.Y.Z]`: {}".format(orphans)


def test_only_newest_unpublished_section_is_exempt():
    """Исключение -- ровно один, самый новый раздел; старше него ссылка обязательна."""
    headers = ["0.12.36", "0.12.35", "0.12.9"]
    assert _releases_requiring_link(headers) == ["0.12.35"]
    assert _releases_requiring_link(["0.12.9"]) == []


def test_package_version_has_changelog_section():
    """Раздел выпущенной версии однажды пропал при ручном сведении CHANGELOG в мерже."""
    with open(os.path.join(os.path.dirname(os.path.dirname(CHANGELOG)), "pyproject.toml"),
              encoding="utf-8") as fh:
        version = re.search(r'^version = "([^"]+)"', fh.read(), re.MULTILINE).group(1)
    assert version in _HEADER.findall(_text()), (
        "в docs/CHANGELOG.md нет раздела `## [{}]` -- версии из pyproject.toml".format(version))
