"""Данные для карты кладбища: контуры и признаки всех участков одного кладбища."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from src.db import open_search_db

KIND_REGULAR = 0
KIND_NO_TOMBSTONE = 1
KIND_COLUMBARIUM = 2
COLUMBARIUM_GRAVE_TYPE = 2


def plot_kind(grave_type: int, has_tombstone: int) -> int:
    """Определяет стиль участка на карте.

    Args:
        grave_type: Код типа захоронения (2 — колумбарий).
        has_tombstone: Наличие надмогильного сооружения или надписи (1/0).

    Returns:
        KIND_COLUMBARIUM, KIND_NO_TOMBSTONE или KIND_REGULAR.
    """
    if grave_type == COLUMBARIUM_GRAVE_TYPE:
        return KIND_COLUMBARIUM
    if not has_tombstone:
        return KIND_NO_TOMBSTONE
    return KIND_REGULAR


def plot_number_label(place_number: str | None) -> str:
    """Возвращает номер места для подписи на карте — последний сегмент шифра.

    Args:
        place_number: Шифр вида 'ЗИ/002/3.3/1667'.

    Returns:
        Номер места ('1667') или пустая строка, если шифра нет.
    """
    if not place_number:
        return ""
    parts = place_number.split("/")
    return parts[-1].strip() if len(parts) >= 4 else ""


def load_cemetery_geometry(
    db_path: str | Path, cemetery_id: int
) -> dict[str, Any] | None:
    """Собирает контуры и признаки всех участков кладбища для отрисовки на карте.

    Контуры передаются как есть (формат src.geometry): склеенные BLOB в base64 и длины
    каждого — раскодирует их браузер. Участки без контура в ответ не попадают, но
    учитываются в plots_total, чтобы интерфейс мог предложить переимпорт выгрузки.

    Args:
        db_path: Путь к файлу базы данных SQLite.
        cemetery_id: Идентификатор кладбища.

    Returns:
        Словарь с полями cemetery_id, name, plots_total, sections, gid, kind, section,
        number, ring_len, rings (base64) или None, если кладбища нет.
    """
    with open_search_db(db_path) as conn:
        cem = conn.execute(
            "SELECT name FROM cemeteries WHERE id = ?", (cemetery_id,)
        ).fetchone()
        if cem is None:
            return None
        plots_total = int(
            conn.execute(
                "SELECT COUNT(*) FROM plots WHERE cemetery_id = ?", (cemetery_id,)
            ).fetchone()[0]
        )
        rows = conn.execute(
            """
            SELECT p.global_id, p.grave_type, p.has_tombstone, p.place_number,
                   p.plot_section, g.ring
            FROM plots AS p
            JOIN plot_geometry AS g USING (global_id)
            WHERE p.cemetery_id = ?
            ORDER BY p.global_id
            """,
            (cemetery_id,),
        )

        section_index: dict[str, int] = {}
        gids: list[int] = []
        kinds: list[int] = []
        sections: list[int] = []
        numbers: list[str] = []
        ring_lens: list[int] = []
        blobs: list[bytes] = []
        for gid, gtype, has_tomb, place, section, ring in rows:
            gids.append(int(gid))
            kinds.append(plot_kind(int(gtype), int(has_tomb)))
            if section:
                sections.append(section_index.setdefault(section, len(section_index)))
            else:
                sections.append(-1)
            numbers.append(plot_number_label(place))
            ring_lens.append(len(ring))
            blobs.append(bytes(ring))

    return {
        "cemetery_id": cemetery_id,
        "name": str(cem[0]),
        "plots_total": plots_total,
        "sections": list(section_index),
        "gid": gids,
        "kind": kinds,
        "section": sections,
        "number": numbers,
        "ring_len": ring_lens,
        "rings": base64.b64encode(b"".join(blobs)).decode("ascii"),
    }
