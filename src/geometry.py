"""Контуры участков: извлечение из geoData и компактное двоичное кодирование для SQLite.

Формат кольца (BLOB): вершины без замыкающей точки, координаты в целых единицах 1e-7°
(около 1 см); первая вершина — абсолютные (lon, lat), каждая следующая — разность с
предыдущей. Все числа — zigzag-varint (как в protobuf), поэтому типичный участок из 4–5
вершин занимает 20–30 байт.
"""

from __future__ import annotations

import math
from typing import Any, List, Tuple

from src.parser import _parse_geo_obj, _polygon_ring_area_m2

COORD_SCALE = 10_000_000
"""Множитель перевода градусов в целые единицы хранения (1e-7°)."""

MIN_RING_VERTICES = 3

# typing.List: псевдоним вычисляется при импорте, а ядро должно работать на Python 3.8.
Ring = List[Tuple[float, float]]
"""Кольцо полигона: список вершин (lon, lat) в градусах, без замыкающей точки."""


def _clean_ring(raw: Any) -> Ring | None:
    """Приводит сырое кольцо GeoJSON к списку вершин (lon, lat) без замыкающей точки.

    Args:
        raw: Список пар [lon, lat] из GeoJSON.

    Returns:
        Кольцо из не менее чем трёх вершин или None, если данные некорректны.
    """
    if not isinstance(raw, list):
        return None
    ring: Ring = []
    try:
        for pt in raw:
            ring.append((float(pt[0]), float(pt[1])))
    except (ValueError, TypeError, IndexError):
        return None
    if not all(math.isfinite(c) for pt in ring for c in pt):
        return None
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()
    return ring if len(ring) >= MIN_RING_VERTICES else None


def extract_outer_ring(geo_data: dict[str, Any] | str | None) -> Ring | None:
    """Извлекает внешний контур участка из поля geoData.

    Для Polygon берётся его внешнее кольцо, для MultiPolygon — внешнее кольцо полигона
    с наибольшей площадью. Point и прочие типы контура не имеют.

    Args:
        geo_data: Поле geoData (словарь GeoJSON или строка JSON / Apache POI).

    Returns:
        Внешний контур или None, если его нет или он некорректен.
    """
    geo_obj = _parse_geo_obj(geo_data)
    if not isinstance(geo_obj, dict):
        return None
    gtype = geo_obj.get("type")
    coords = geo_obj.get("coordinates")
    if not isinstance(coords, list) or not coords:
        return None
    if gtype == "Polygon":
        return _clean_ring(coords[0])
    if gtype == "MultiPolygon":
        best: Ring | None = None
        best_area = -1.0
        for poly in coords:
            ring = _clean_ring(poly[0]) if isinstance(poly, list) and poly else None
            if ring is None:
                continue
            area = _polygon_ring_area_m2([list(pt) for pt in ring])
            if area > best_area:
                best, best_area = ring, area
        return best
    return None


def _write_varint(out: bytearray, value: int) -> None:
    """Дописывает целое со знаком в out как zigzag-varint.

    Args:
        out: Буфер, в который пишутся байты.
        value: Целое число со знаком.
    """
    n = (value << 1) if value >= 0 else ((-value << 1) - 1)
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Читает zigzag-varint из data, начиная с позиции pos.

    Args:
        data: Закодированные байты.
        pos: Позиция начала числа.

    Returns:
        Кортеж (значение, позиция следующего числа).

    Raises:
        ValueError: Если данные обрываются посреди числа.
    """
    n = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("Контур участка повреждён: данные обрываются")
        byte = data[pos]
        pos += 1
        n |= (byte & 0x7F) << shift
        if byte < 0x80:
            break
        shift += 7
    value = (n >> 1) if not n & 1 else -((n + 1) >> 1)
    return value, pos


def encode_ring(ring: Ring) -> bytes:
    """Кодирует контур участка в компактный BLOB.

    Args:
        ring: Кольцо из не менее чем трёх вершин (lon, lat) без замыкающей точки.

    Returns:
        Закодированные байты.

    Raises:
        ValueError: Если в кольце меньше трёх вершин.
    """
    if len(ring) < MIN_RING_VERTICES:
        raise ValueError(f"В контуре участка меньше {MIN_RING_VERTICES} вершин")
    out = bytearray()
    prev_x = prev_y = 0
    for lon, lat in ring:
        x = round(lon * COORD_SCALE)
        y = round(lat * COORD_SCALE)
        _write_varint(out, x - prev_x)
        _write_varint(out, y - prev_y)
        prev_x, prev_y = x, y
    return bytes(out)


def decode_ring(data: bytes) -> Ring:
    """Раскодирует BLOB контура обратно в вершины (lon, lat) в градусах.

    Args:
        data: Байты, полученные из encode_ring.

    Returns:
        Кольцо без замыкающей точки.

    Raises:
        ValueError: Если данные повреждены.
    """
    ring: Ring = []
    pos = 0
    x = y = 0
    while pos < len(data):
        dx, pos = _read_varint(data, pos)
        dy, pos = _read_varint(data, pos)
        x += dx
        y += dy
        ring.append((x / COORD_SCALE, y / COORD_SCALE))
    if len(ring) < MIN_RING_VERTICES:
        raise ValueError("Контур участка повреждён: меньше трёх вершин")
    return ring
