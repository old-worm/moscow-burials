"""Геометрия участков: разбор geoData, площадь, центр и внешний контур, а также
компактное двоичное кодирование контура для SQLite.

Площадь и центр части участка (полигона с дырами) считаются в локальной
равнопромежуточной проекции — метрах от первой вершины внешнего кольца с длинами
градуса WGS84 на её широте (meters_per_degree), — поэтому вычисления идут в небольших
числах без потери точности. Фигура понимается по правилу
чёт-нечет: дыры вычитаются, самопересекающийся контур («бабочка») даёт площадь той
фигуры, которая нарисована. Центр — центроид по площади; если он вне фигуры или ближе
CENTER_MARGIN_M к её границе (Г-, П-образный контур, точка пересечения «бабочки»),
берётся самая далёкая от границы середина отрезка фигуры на горизонтали через центроид
(или на средней линии соседней полосы разбиения, см. _interior_point). У
MultiPolygon контур и вычисленный центр берутся из одной и той же части — наибольшей
по площади, а площадь — сумма частей.

Формат кольца (BLOB): вершины без замыкающей точки, координаты в целых единицах 1e-7°
(около 1 см); первая вершина — абсолютные (lon, lat), каждая следующая — разность с
предыдущей. Все числа — zigzag-varint (как в protobuf), поэтому типичный участок из 4–5
вершин занимает 20–30 байт.
"""

from __future__ import annotations

import json
import math
from typing import Any, List, NamedTuple, Optional, Tuple

COORD_SCALE = 10_000_000
"""Множитель перевода градусов в целые единицы хранения (1e-7°)."""

MIN_RING_VERTICES = 3



def meters_per_degree(lat: float) -> tuple[float, float]:
    """Длина градуса долготы и широты на эллипсоиде WGS84 на широте lat, в метрах.

    Ряды по кратным углам; относительное отличие от геодезической длины — меньше 1e-6
    (на всех широтах; на широте Москвы — около 4e-7).

    Args:
        lat: Широта в градусах.

    Returns:
        Кортеж (метров в градусе долготы, метров в градусе широты).
    """
    phi = math.radians(lat)
    per_lon = 111_412.84 * math.cos(phi) - 93.5 * math.cos(3 * phi) + 0.118 * math.cos(5 * phi)
    per_lat = (
        111_132.92 - 559.82 * math.cos(2 * phi) + 1.175 * math.cos(4 * phi) - 0.0023 * math.cos(6 * phi)
    )
    return per_lon, per_lat

MIN_AREA_M2 = 1e-6
"""Часть площадью не больше 1 мм² вырождена: центроида у неё нет, центр — среднее
различных вершин внешнего кольца."""

CENTER_MARGIN_M = 0.01
"""Центроид ближе 1 см к границе фигуры (шаг хранения контура) заменяется точкой внутри неё."""

MAX_EXACT_EDGES = 64
"""Часть с большим числом рёбер (в выгрузках их не больше 28) считается без точек
самопересечения: время остаётся квадратичным, а не кубическим, но площадь большого
самопересекающегося кольца — приближённой."""

# typing.List: псевдоним вычисляется при импорте, а ядро должно работать на Python 3.8.
Point = Tuple[float, float]
"""Точка (lon, lat) в градусах или (x, y) в метрах локальной проекции."""

Ring = List[Point]
"""Кольцо полигона: список вершин (lon, lat) в градусах, без замыкающей точки."""

Polygon = List[Ring]
"""Полигон: внешнее кольцо, за ним дыры."""

# Трапеция разбиения фигуры: (y0, y1, x левой стороны на y0, на y1, x правой на y0, на y1)
_Trapezoid = Tuple[float, float, float, float, float, float]


class PlotGeometry(NamedTuple):
    """Геометрия участка, извлечённая из geoData / geodata_center.

    Attributes:
        lon: Долгота центра участка (без округления) или None.
        lat: Широта центра участка (без округления) или None.
        area: Площадь в м², округлённая до 0,01, или None (нет фигуры или площадь после
            округления равна 0).
        ring: Внешний контур наибольшей по площади части (по ней же считается центр,
            если он не задан geodata_center или Point) или None.
    """

    lon: Optional[float]
    lat: Optional[float]
    area: Optional[float]
    ring: Optional[Ring]


def parse_geo_obj(raw: dict[str, Any] | str | None) -> dict[str, Any] | None:
    """Преобразует словарь или строковую сериализацию geoData (JSON или Apache POI) в dict.

    Args:
        raw: Словарь GeoJSON или строковое представление геометрии.

    Returns:
        Разобранный словарь с ключами 'type' и 'coordinates' либо None.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith('{"') or s.startswith("{ "):
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except (ValueError, RecursionError):
            # JSONDecodeError, целое длиннее 4300 цифр, вложенность глубже стека
            pass
    c_idx = s.find("coordinates=")
    if c_idx != -1:
        r_idx = s.rfind("]")
        if r_idx > c_idx:
            try:
                coords = json.loads(s[c_idx + 12 : r_idx + 1])
            except (ValueError, RecursionError):
                return None
            gtype = "Polygon"
            t_idx = s.find("type=", r_idx)
            if t_idx == -1:
                t_idx = s.find("type=")
            if t_idx != -1:
                tail = s[t_idx + 5 :].rstrip("}")
                gtype = tail.split(",", 1)[0].strip()
            return {"type": gtype, "coordinates": coords}
    return None


def _ring_points(raw: Any) -> Ring | None:
    """Вершины сырого кольца GeoJSON (lon, lat) без замыкающей точки, сколько бы их ни было.

    Args:
        raw: Список пар [lon, lat] из GeoJSON.

    Returns:
        Список вершин или None, если кольцо пустое или содержит нечисловую вершину.
    """
    if not isinstance(raw, list):
        return None
    ring: Ring = []
    try:
        for pt in raw:
            ring.append((float(pt[0]), float(pt[1])))
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        # Нечисловая вершина: строка, словарь, число вне диапазона float
        return None
    if not ring or not all(math.isfinite(c) for pt in ring for c in pt):
        return None
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()
    return ring


def _clean_ring(raw: Any) -> Ring | None:
    """Приводит сырое кольцо GeoJSON к списку вершин (lon, lat) без замыкающей точки.

    Args:
        raw: Список пар [lon, lat] из GeoJSON.

    Returns:
        Кольцо из не менее чем трёх разных вершин (как в XML, см.
        importer._split_closed_rings) или None, если данные некорректны.
    """
    ring = _ring_points(raw)
    return ring if ring is not None and len(set(ring)) >= MIN_RING_VERTICES else None


def _point_coords(geo_obj: Any) -> Point | None:
    """Координаты точки (lon, lat) из словаря геометрии или None."""
    if not isinstance(geo_obj, dict):
        return None
    coords = geo_obj.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        return None
    try:
        lon, lat = float(coords[0]), float(coords[1])
    except (ValueError, TypeError, OverflowError):
        return None
    return (lon, lat) if math.isfinite(lon) and math.isfinite(lat) else None


def _polygon_parts(geo_obj: Any) -> list[list[Any]]:
    """Сырые части Polygon / MultiPolygon: списки колец (внешнее, затем дыры)."""
    if not isinstance(geo_obj, dict):
        return []
    coords = geo_obj.get("coordinates")
    if not isinstance(coords, list) or not coords:
        return []
    gtype = geo_obj.get("type")
    if gtype == "Polygon":
        parts = [coords]
    elif gtype == "MultiPolygon":
        parts = coords
    else:
        return []
    return [part for part in parts if isinstance(part, list) and part]


def _polygons(geo_obj: Any) -> list[Polygon]:
    """Части фигуры из Polygon / MultiPolygon: списки корректных колец.

    Кольцо меньше чем из трёх разных вершин или с нечисловой вершиной отбрасывается как
    шум, и внешним становится первое оставшееся кольцо части — как в XML-выгрузке, где
    вложенности колец нет (importer._xml_geo_to_obj). Часть без корректных колец
    отбрасывается.
    """
    polygons: list[Polygon] = []
    for part in _polygon_parts(geo_obj):
        rings = [ring for ring in map(_clean_ring, part) if ring is not None]
        if rings:
            polygons.append(rings)
    return polygons


def _short_ring_center(geo_obj: Any) -> Point | None:
    """Центр фигуры без корректных колец: среднее различных вершин первого внешнего кольца
    (в нём меньше трёх разных вершин, контуром оно не является)."""
    for part in _polygon_parts(geo_obj):
        points = _ring_points(part[0])
        if points:
            return _vertex_mean(points)
    return None


def _ring_moments(ring: list[Point]) -> tuple[float, float, float]:
    """Площадь со знаком и её статические моменты (формула площади Гаусса).

    Returns:
        (A, Mx, My): центроид кольца — (Mx / A, My / A).
    """
    a = mx = my = 0.0
    x1, y1 = ring[-1]
    for x2, y2 in ring:
        c = x1 * y2 - x2 * y1
        a += c
        mx += (x1 + x2) * c
        my += (y1 + y2) * c
        x1, y1 = x2, y2
    return a / 2, mx / 6, my / 6


def _orient(a: Point, b: Point, c: Point) -> float:
    """Знак поворота a → b → c (векторное произведение)."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _within_box(a: Point, b: Point, p: Point) -> bool:
    """Точка p в прямоугольнике, натянутом на отрезок ab."""
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def _segments_touch(a: Point, b: Point, c: Point, d: Point) -> bool:
    """Отрезки ab и cd имеют общую точку (пересекаются или касаются)."""
    d1, d2 = _orient(c, d, a), _orient(c, d, b)
    d3, d4 = _orient(a, b, c), _orient(a, b, d)
    if ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4)):
        return True
    return (
        (d1 == 0 and _within_box(c, d, a))
        or (d2 == 0 and _within_box(c, d, b))
        or (d3 == 0 and _within_box(a, b, c))
        or (d4 == 0 and _within_box(a, b, d))
    )


def _is_simple(ring: list[Point]) -> bool:
    """Кольцо без самопересечений и самокасаний: несоседние рёбра не имеют общих точек."""
    n = len(ring)
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        for j in range(i + 2, n if i else n - 1):
            if _segments_touch(a, b, ring[j], ring[(j + 1) % n]):
                return False
    return True


def _crossing_y(p: Point, q: Point, r: Point, s: Point) -> float | None:
    """Широта (y) точки, где отрезки pq и rs пересекаются внутри обоих, или None."""
    den = (q[0] - p[0]) * (s[1] - r[1]) - (q[1] - p[1]) * (s[0] - r[0])
    if den == 0:
        return None
    t = ((r[0] - p[0]) * (s[1] - r[1]) - (r[1] - p[1]) * (s[0] - r[0])) / den
    u = ((r[0] - p[0]) * (q[1] - p[1]) - (r[1] - p[1]) * (q[0] - p[0])) / den
    if 0 < t < 1 and 0 < u < 1:
        return p[1] + t * (q[1] - p[1])
    return None


def _x_at(p: Point, q: Point, y: float) -> float:
    """x точки на прямой pq при данном y (ребро не горизонтально)."""
    return p[0] + (y - p[1]) * (q[0] - p[0]) / (q[1] - p[1])


def _trapezoids(rings: list[list[Point]], crossings: bool = True) -> list[_Trapezoid]:
    """Разбивает фигуру (правило чёт-нечет) на трапеции горизонтальными полосами.

    Границы полос — широты всех вершин и точек пересечения рёбер, поэтому внутри
    полосы рёбра не пересекаются и их порядок слева направо не меняется: пары рёбер
    (первое со вторым, третье с четвёртым, …) ограничивают трапеции фигуры. Разбиение
    точное для любых колец — с дырами, самопересечениями и самокасаниями.

    Args:
        rings: Кольца в метрах локальной проекции.
        crossings: Искать точки пересечения рёбер. Без них разбиение точное только для
            колец без самопересечений (зато время O(n²) вместо O(n³)).
    """
    edges: list[tuple[Point, Point]] = []
    levels: set[float] = set()
    for ring in rings:
        prev = ring[-1]
        for pt in ring:
            levels.add(pt[1])
            if prev[1] != pt[1]:
                edges.append((prev, pt))
            prev = pt
    for i, (p, q) in enumerate(edges if crossings else ()):
        for r, s in edges[i + 1 :]:
            y = _crossing_y(p, q, r, s)
            if y is not None:
                levels.add(y)
    ys = sorted(levels)
    result: list[_Trapezoid] = []
    for y0, y1 in zip(ys, ys[1:]):
        ym = (y0 + y1) / 2
        cuts = sorted(
            ((_x_at(p, q, ym), _x_at(p, q, y0), _x_at(p, q, y1)) for p, q in edges if (p[1] < ym) != (q[1] < ym))
        )
        for left, right in zip(cuts[::2], cuts[1::2]):
            result.append((y0, y1, left[1], left[2], right[1], right[2]))
    return result


def _trapezoid_moments(t: _Trapezoid) -> tuple[float, float, float]:
    """Площадь и статические моменты трапеции (площадь неотрицательна)."""
    y0, y1, xl0, xl1, xr0, xr1 = t
    a, mx, my = _ring_moments([(xl0, y0), (xr0, y0), (xr1, y1), (xl1, y1)])
    return (-a, -mx, -my) if a < 0 else (a, mx, my)


def _inside(pt: Point, rings: list[list[Point]]) -> bool:
    """Точка внутри фигуры по правилу чёт-нечет (лучевой алгоритм по всем кольцам)."""
    x, y = pt
    inside = False
    for ring in rings:
        x1, y1 = ring[-1]
        for x2, y2 in ring:
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
            x1, y1 = x2, y2
    return inside


def _boundary_distance(pt: Point, rings: list[list[Point]]) -> float:
    """Расстояние от точки до ближайшего ребра фигуры."""
    best = math.inf
    x, y = pt
    for ring in rings:
        x1, y1 = ring[-1]
        for x2, y2 in ring:
            dx, dy = x2 - x1, y2 - y1
            length2 = dx * dx + dy * dy
            t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / length2))
            best = min(best, math.hypot(x - x1 - t * dx, y - y1 - t * dy))
            x1, y1 = x2, y2
    return best


def _interior_point(near: Point, trapezoids: list[_Trapezoid], rings: list[list[Point]]) -> Point:
    """Точка внутри фигуры, по возможности не ближе CENTER_MARGIN_M к её границе.

    Кандидаты — середины отрезков фигуры на горизонтали через near в каждой полосе, где
    она проходит (если горизонталь ближе CENTER_MARGIN_M к границе полосы — вершине или
    точке пересечения рёбер, — берётся средняя линия полосы); из них выбирается самый
    далёкий от границы фигуры. Если и он ближе CENTER_MARGIN_M к границе, кандидатами
    становятся середины средних линий всех трапеций.
    """
    m = CENTER_MARGIN_M
    best: tuple[float, Point] | None = None

    def consider(xl: float, xr: float, y: float) -> None:
        nonlocal best
        if xr <= xl:
            return
        point = ((xl + xr) / 2, y)
        score = _boundary_distance(point, rings)
        if best is None or score > best[0]:
            best = (score, point)

    for y0, y1, xl0, xl1, xr0, xr1 in trapezoids:
        if not y0 - m <= near[1] <= y1 + m:
            continue
        y = near[1] if y0 + m < near[1] < y1 - m else (y0 + y1) / 2
        k = (y - y0) / (y1 - y0)
        consider(xl0 + (xl1 - xl0) * k, xr0 + (xr1 - xr0) * k, y)
    if best is None or best[0] < m:
        for y0, y1, xl0, xl1, xr0, xr1 in trapezoids:
            consider((xl0 + xl1) / 2, (xr0 + xr1) / 2, (y0 + y1) / 2)
    return best[1] if best is not None else near


def _vertex_mean(ring: Ring) -> Point:
    """Среднее различных вершин кольца (центр вырожденной фигуры).

    Повторы не учитываются: иначе центр зависел бы от задвоенных вершин, которые XML-
    выгрузка склеивает, а JSON сохраняет.
    """
    points = list(dict.fromkeys(ring))
    return (
        sum(pt[0] for pt in points) / len(points),
        sum(pt[1] for pt in points) / len(points),
    )


class _Part:
    """Часть участка (полигон с дырами) в локальной проекции: метры от первой вершины."""

    def __init__(self, polygon: Polygon) -> None:
        self.outer = polygon[0]
        self.lon0, self.lat0 = polygon[0][0]
        self.kx, self.ky = meters_per_degree(self.lat0)
        self.rings = [
            [((lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky) for lon, lat in ring]
            for ring in polygon
        ]
        self.trapezoids: list[_Trapezoid] | None = None
        self.exact = sum(map(len, self.rings)) <= MAX_EXACT_EDGES
        if len(self.rings) == 1 and self.exact and _is_simple(self.rings[0]):
            a, mx, my = _ring_moments(self.rings[0])
            if a < 0:
                a, mx, my = -a, -mx, -my
        else:
            self.trapezoids = _trapezoids(self.rings, crossings=self.exact)
            a = mx = my = 0.0
            for t in self.trapezoids:
                ta, tx, ty = _trapezoid_moments(t)
                a, mx, my = a + ta, mx + tx, my + ty
        self.area = a
        self._moments = (mx, my)

    def center(self) -> Point:
        """Центр части (lon, lat): центроид, а если он вне фигуры или ближе
        CENTER_MARGIN_M к её границе — точка внутри неё."""
        if not MIN_AREA_M2 < self.area < math.inf:
            # Вырожденная часть или переполнение (nan, inf) на огромных координатах
            return _vertex_mean(self.outer)
        c = (self._moments[0] / self.area, self._moments[1] / self.area)
        if not _inside(c, self.rings) or _boundary_distance(c, self.rings) < CENTER_MARGIN_M:
            if self.trapezoids is None:
                self.trapezoids = _trapezoids(self.rings, crossings=self.exact)
            c = _interior_point(c, self.trapezoids, self.rings)
        return (self.lon0 + c[0] / self.kx, self.lat0 + c[1] / self.ky)


def extract_plot_geometry(
    geo_data: dict[str, Any] | str | None,
    geodata_center: dict[str, Any] | str | None = None,
) -> PlotGeometry:
    """Извлекает центр, площадь и внешний контур участка из geoData / geodata_center.

    Центр — точка geodata_center, а если её нет — точка Point из geoData или центр
    наибольшей по площади части Polygon / MultiPolygon. Контур — внешнее кольцо этой
    части. Кольцо меньше чем из трёх разных вершин контуром не является; если других
    колец нет, центр — среднее различных вершин первого такого кольца. Координаты не
    округляются.

    Args:
        geo_data: Поле geoData (словарь GeoJSON или строка JSON / Apache POI).
        geodata_center: Поле geodata_center (Point).

    Returns:
        PlotGeometry; отсутствующие значения — None.
    """
    center = _point_coords(parse_geo_obj(geodata_center))
    geo_obj = parse_geo_obj(geo_data)
    if center is None and isinstance(geo_obj, dict) and geo_obj.get("type") == "Point":
        center = _point_coords(geo_obj)

    parts = [_Part(polygon) for polygon in _polygons(geo_obj)]
    if not parts:
        if center is None:
            center = _short_ring_center(geo_obj)
        lon, lat = center if center is not None else (None, None)
        return PlotGeometry(lon, lat, None, None)

    # max() отдаёт первую из равных: при нулевых площадях — первую часть
    main = max(parts, key=lambda part: part.area)
    if center is None:
        center = main.center()
    total = round(sum(part.area for part in parts), 2)
    return PlotGeometry(center[0], center[1], total if 0 < total < math.inf else None, main.outer)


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
