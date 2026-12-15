"""Перевод адресов поиска захоронений старого формата в адреса программы.

Старые ссылки на поиск по реестру захоронений (закладки, ссылки в переписке) несут в
строке параметров ``?gid=<global_id>`` или ``?fio=…&year1=…&cemetery=…``. Если такие
параметры пришли на главную страницу программы, сервер отвечает перенаправлением на
равнозначный поиск программы (``/?global_id=…``, ``/?fio1=…&birth1_exact=…``).

Параметры старого формата:

- ``gid`` — ``global_id`` участка;
- ``fio``, ``fio2`` — ФИО первого и второго человека; ``mode``, ``mode2`` — режим поиска
  (``1`` или пусто — обычный, ``2`` — без фамилии, ``3`` — также середина слова);
- ``year1``, ``year2`` — дата (год) рождения и смерти первого человека, ``year3``, ``year4`` —
  второго; у каждого есть промежуток ``yearN_from`` / ``yearN_to`` (годы);
- ``cemetery`` — полное название кладбища; ``number`` — шифр места или его часть;
- служебные и не имеющие соответствия: ``all``, ``page``, ``dst``, ``fio3``, ``sort``, ``geo``
  и метки архиваторов ``z``, ``rnd``, ``v``, ``ysclid`` — отбрасываются.
"""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from typing import Callable
from urllib.parse import urlencode

from src.db import open_search_db
from src.parser import normalize_text

# Параметр даты старого формата → параметр поля даты программы.
_DATE_PARAMS = {
    "year1": "birth1_exact",
    "year2": "death1_exact",
    "year3": "birth2_exact",
    "year4": "death2_exact",
}

# Режим поиска старого формата → режим программы (обычный режим в адрес не пишется).
_MODE_VALUES = {"2": "prefix_no_surname", "3": "substring"}

_DROPPED_PARAMS = frozenset(
    {"all", "page", "dst", "fio3", "sort", "geo", "z", "rnd", "v", "ysclid"}
)
"""Служебные параметры старого формата: при переводе отбрасываются, но перевод не включают —
главная страница их и так не читает."""

LEGACY_PARAMS = frozenset(
    {"gid", "fio", "mode", "cemetery", "number"}
    | set(_DATE_PARAMS)
    | {f"{key}_{suffix}" for key in _DATE_PARAMS for suffix in ("from", "to")}
)
"""Параметры, по которым адрес главной страницы распознаётся как адрес старого формата.

``fio2`` и ``mode2`` сюда не входят: у программы параметры с теми же именами. ``fio2``
переносится как есть, ``mode2`` переводится, только если его значение — режим старого
формата (пусто, ``1``, ``2``, ``3``); режим программы (``substring`` и т. п.) сохраняется.
Значение ``mode2`` из цифры ``1``–``3`` само по себе тоже признак старого адреса.
"""

_MAX_GLOBAL_ID = 2**63 - 1
_GID_RE = re.compile(r"[0-9]{1,19}")
_YEAR_RE = re.compile(r"[12][0-9]{3}")
"""Год 1000–2999 — те же границы, что у разбора дат в поиске."""


def _first(qs: dict[str, list[str]], key: str) -> str:
    values = qs.get(key) or [""]
    return values[0].strip()


def _parse_gid(value: str) -> int | None:
    """Возвращает global_id из строки ASCII-цифр в пределах INTEGER SQLite или None."""
    if not _GID_RE.fullmatch(value):
        return None
    gid = int(value)
    return gid if gid <= _MAX_GLOBAL_ID else None


def _year_range(lower: str, upper: str) -> str | None:
    """Промежуток годов ``A-B`` (открытый — ``A-`` или ``-B``); не годы 1000–2999 отбрасываются."""
    lower = lower if _YEAR_RE.fullmatch(lower) else ""
    upper = upper if _YEAR_RE.fullmatch(upper) else ""
    if lower and upper and int(lower) > int(upper):
        lower, upper = upper, lower
    return f"{lower}-{upper}" if lower or upper else None


def _translate_search(
    qs: dict[str, list[str]],
    cemetery_id_by_name: Callable[[str], int | None],
) -> tuple[list[tuple[str, str]], set[str]]:
    """Переводит параметры поиска старого формата в параметры главной страницы программы.

    Returns:
        Параметры программы и имена параметров адреса, учтённых при переводе.
    """
    out: list[tuple[str, str]] = []
    consumed = set(LEGACY_PARAMS) | _DROPPED_PARAMS | {"fio2"}
    gid = _parse_gid(_first(qs, "gid"))
    if gid is not None:
        out.append(("global_id", str(gid)))
    for old, new in (("fio", "fio1"), ("fio2", "fio2")):
        value = _first(qs, old)
        if value:
            out.append((new, value))
    mode1 = _MODE_VALUES.get(_first(qs, "mode"))
    if mode1:
        out.append(("mode1", mode1))
    mode2 = _first(qs, "mode2")
    if mode2 in _MODE_VALUES:
        out.append(("mode2", _MODE_VALUES[mode2]))
    if mode2 in _MODE_VALUES or mode2 in ("", "1"):
        consumed.add("mode2")
    for old, new in _DATE_PARAMS.items():
        exact = _first(qs, old)
        if exact:
            out.append((new, exact))
            continue
        years = _year_range(_first(qs, f"{old}_from"), _first(qs, f"{old}_to"))
        if years:
            out.append((new, years))
    cemetery = _first(qs, "cemetery")
    if cemetery:
        cemetery_id = cemetery_id_by_name(cemetery)
        if cemetery_id is not None:
            out.append(("cemetery_id", str(cemetery_id)))
    number = _first(qs, "number")
    if number:
        out.append(("place_number", number))
    return out, consumed


def legacy_redirect_target(
    path: str,
    qs: dict[str, list[str]],
    cemetery_id_by_name: Callable[[str], int | None],
) -> str | None:
    """Возвращает адрес программы для адреса старого формата или None, если адрес не старый.

    Args:
        path: Путь запроса без строки параметров.
        qs: Параметры запроса, как их возвращает ``urllib.parse.parse_qs``
            (с ``keep_blank_values=True``).
        cemetery_id_by_name: Возвращает ``id`` кладбища по его полному названию или None.

    Returns:
        Относительный адрес для перенаправления или None.
    """
    if path not in ("/", "/index.html"):
        return None
    # Программа сама пишет mode2 только словами, поэтому mode2=1/2/3 — тоже признак.
    if not LEGACY_PARAMS.intersection(qs) and _first(qs, "mode2") not in ("1", "2", "3"):
        return None

    translated, consumed = _translate_search(qs, cemetery_id_by_name)
    # Собственные параметры программы, если они есть в адресе, сохраняются;
    # переведённое значение важнее собственного с тем же именем.
    produced = {key for key, _ in translated}
    kept = [
        (key, value)
        for key, values in qs.items()
        if key not in consumed and key not in produced
        for value in values[:1]
        if value.strip()
    ]
    params = translated + kept
    return "/?" + urlencode(params) if params else "/"


def make_cemetery_lookup(db_path: str | Path) -> Callable[[str], int | None]:
    """Создаёт функцию поиска ``id`` кладбища в базе по его полному названию."""

    def by_name(name: str) -> int | None:
        wanted = normalize_text(name)
        try:
            with open_search_db(db_path) as conn:
                rows = conn.execute("SELECT id, name FROM cemeteries").fetchall()
        except (sqlite3.Error, OSError):
            return None
        ids = [int(r["id"]) for r in rows if normalize_text(r["name"]) == wanted]
        return ids[0] if len(ids) == 1 else None

    return by_name
