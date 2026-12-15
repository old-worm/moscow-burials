"""Потоковый импорт и идемпотентное слияние (UPSERT) выгрузок реестра захоронений."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
import csv
from datetime import datetime, timezone
import errno
import functools
import gzip
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any, BinaryIO
import xml.etree.ElementTree as ET
import zipfile
import zlib

from src.db import (
    ensure_db_initialized,
    open_import_db,
    open_search_db,
    rebuild_fts_indexes,
)
from src.geometry import encode_ring, extract_plot_geometry, parse_geo_obj
from src.models import ImportStats, PlotRecord
from src.sharing_policy import valid_original_name
from src.parser import (
    deduplicate_inscriptions,
    clean_inscription_line,
    clean_text,
    inscription_compare_key,
    normalize_text,
    parse_grave_type,
    parse_has_tombstone,
    parse_inscription_line,
    parse_place_number,
    split_inscription_cell,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 2000
JSON_READ_CHUNK_SIZE = 256 * 1024
JSON_MAX_BUFFER_SIZE = 16 * 1024 * 1024
RAW_SOURCE_EXTS = frozenset({".xlsx", ".json", ".csv", ".xml"})
ARCHIVE_SOURCE_EXTS = frozenset({".zip", ".gz"})
SUPPORTED_SOURCE_EXTS = RAW_SOURCE_EXTS | ARCHIVE_SOURCE_EXTS
COMPRESSIBLE_FORMATS = frozenset({"json", "csv", "xml"})
FILENAME_DMY_RE = re.compile(r"(?<!\d)(\d{2})\.(\d{2})\.(20\d{2})(?!\d)")
FILENAME_YMD_RE = re.compile(r"(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)")
ISO_DATE_PREFIX_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})")

RU_HEADER_ALIASES: dict[str, str] = {
    "Номер места (участка) захоронения": "PlaceNumber",
    "Шифр места": "PlaceNumber",
    "Тип захоронения на участке": "GraveType",
    "Тип захоронения": "GraveType",
    "Наличие надмогильного сооружения": "HasTombstone",
    "Надпись на надмогильном сооружении": "Inscription",
    "Надписи на памятнике": "Inscription",
    "Кладбище": "Cemetery",
    "global_id": "global_id",
}
_RU_HEADER_ALIASES_LOWER: dict[str, str] = {
    k.lower(): v for k, v in RU_HEADER_ALIASES.items()
}


class DataValidationError(ValueError):
    """Ошибка валидации формата, структуры или целостности входного файла данных."""


class ImportCancelledError(Exception):
    """Импорт остановлен по запросу пользователя; изменения в базе отменены."""


class ImportCancelToken:
    """Потокобезопасный признак отмены импорта.

    cancel() можно вызывать из любого потока: он только выставляет флаг. Соединение
    импорта проверяет флаг через SQLite progress handler каждые
    PROGRESS_CHECK_OPCODES инструкций виртуальной машины, поэтому даже многоминутное
    перестроение FTS-индекса прерывается почти сразу, без гонок и без обращения
    к соединению из чужого потока.
    """

    PROGRESS_CHECK_OPCODES = 100_000

    def __init__(self) -> None:
        self._event = threading.Event()

    @property
    def cancelled(self) -> bool:
        """Возвращает True, если отмена уже запрошена."""
        return self._event.is_set()

    def cancel(self) -> None:
        """Запрашивает отмену импорта."""
        self._event.set()

    def attach(self, conn: sqlite3.Connection) -> None:
        """Включает прерывание SQL-запросов соединения при запросе отмены."""
        conn.set_progress_handler(self._event.is_set, self.PROGRESS_CHECK_OPCODES)

    @staticmethod
    def detach(conn: sqlite3.Connection) -> None:
        """Отключает проверку отмены у соединения."""
        conn.set_progress_handler(None, 0)

    def raise_if_cancelled(self) -> None:
        """Бросает ImportCancelledError, если отмена запрошена.

        Raises:
            ImportCancelledError: Пользователь остановил импорт.
        """
        if self.cancelled:
            raise ImportCancelledError("Импорт остановлен пользователем, изменения в базе отменены.")


@contextmanager
def _cancellable(
    conn: sqlite3.Connection, cancel_token: ImportCancelToken | None
) -> Iterator[None]:
    """Подключает соединение к признаку отмены и переводит прерванный SQL-запрос в ImportCancelledError.

    Args:
        conn: Соединение импорта.
        cancel_token: Признак отмены или None (тогда ничего не делает).

    Raises:
        ImportCancelledError: SQL-запрос прерван вызовом cancel_token.cancel().
    """
    if cancel_token is None:
        yield
        return
    cancel_token.attach(conn)
    try:
        yield
    except sqlite3.OperationalError as exc:
        if cancel_token.cancelled:
            raise ImportCancelledError(
                "Импорт остановлен пользователем, изменения в базе отменены."
            ) from exc
        raise
    finally:
        cancel_token.detach(conn)


def _normalize_header_name(raw_name: str) -> str:
    """Приводит заголовок колонки (включая русские названия) к каноническому имени схемы.

    Args:
        raw_name: Исходное название колонки из первой строки таблицы.

    Returns:
        Каноническое имя поля ('global_id', 'PlaceNumber', 'Cemetery' и т.д.).
    """
    cleaned = raw_name.strip().lstrip("\ufeff").strip()
    if cleaned in RU_HEADER_ALIASES:
        return RU_HEADER_ALIASES[cleaned]
    lowered = cleaned.lower()
    if lowered in _RU_HEADER_ALIASES_LOWER:
        return _RU_HEADER_ALIASES_LOWER[lowered]
    return cleaned


def _is_xlsx_namelist(names: list[str]) -> bool:
    """Проверяет, содержит ли список записей ZIP листы таблицы Excel (.xlsx)."""
    return any(
        n.startswith("xl/worksheets/sheet") and n.endswith(".xml") for n in names
    )


def _find_zip_dataset_member(zf: zipfile.ZipFile) -> str | None:
    """Находит внутри ZIP-архива файл выгрузки (.xlsx, .json, .csv, .xml).

    Пропускает каталоги, служебную папку __MACOSX/ и скрытые файлы (._*).
    Если подходящих файлов несколько, выбирает самый крупный.

    Args:
        zf: Открытый ZIP-архив.

    Returns:
        Имя записи внутри архива либо None, если подходящих файлов нет.
    """
    candidates: list[zipfile.ZipInfo] = []
    for info in zf.infolist():
        if info.is_dir() or info.filename.endswith("/"):
            continue
        parts = Path(info.filename).parts
        if any(p == "__MACOSX" or p.startswith(".") for p in parts):
            continue
        if Path(info.filename).suffix.lower() in RAW_SOURCE_EXTS:
            candidates.append(info)
    if not candidates:
        return None
    candidates.sort(key=lambda i: (-i.file_size, i.filename))
    return candidates[0].filename


def _detect_raw_format(head: bytes, name: str, suffix: str) -> str:
    """Определяет формат несжатого потока данных по начальным байтам и имени файла.

    Args:
        head: Начальный блок байт (до 4096 байт).
        name: Отображаемое имя файла для сообщений об ошибках.
        suffix: Расширение файла в нижнем регистре (например, '.json').

    Returns:
        Строковый код формата: 'json', 'csv' или 'xml'.

    Raises:
        DataValidationError: Если формат не поддерживается или файл повреждён/пуст.
    """
    if not head or head.lstrip(b"\xef\xbb\xbf\xff\xfe\xfe\xff").strip() == b"":
        raise DataValidationError(
            f"Файл «{name}» пуст (0 байт). Скачайте полный файл выгрузки (.xlsx, .csv, .json, .xml, .zip или .gz)."
        )

    if head.startswith(b"Rar!\x1a\x07") or suffix == ".rar":
        raise DataValidationError(
            f"Файл «{name}» является архивом RAR. Распакуйте архив и загрузите "
            f"находящийся внутри файл (.xlsx, .csv, .json или .xml)."
        )

    if head.startswith(b"7z\xbc\xaf\x27\x1c") or suffix == ".7z":
        raise DataValidationError(
            f"Файл «{name}» является архивом 7-Zip (.7z). Распакуйте архив и загрузите "
            f"находящийся внутри файл (.xlsx, .csv, .json или .xml)."
        )

    if len(head) > 262 and head[257:262] == b"ustar":
        raise DataValidationError(
            f"Файл «{name}» является архивом TAR (.tar.gz). Распакуйте архив и загрузите "
            f"находящийся внутри файл (.xlsx, .csv, .json или .xml)."
        )

    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or suffix == ".xls":
        raise DataValidationError(
            f"Файл «{name}» имеет устаревший бинарный формат Excel 97–2003 (.xls). "
            f"Пересохраните его в Excel в формате «Книга Excel (.xlsx)» или «CSV (разделители — запятые)»."
        )

    if head.startswith(b"%PDF-") or suffix == ".pdf":
        raise DataValidationError(
            f"Файл «{name}» является документом PDF, а не таблицей данных. "
            f"Загрузите выгрузку в формате .xlsx, .csv, .json или .xml."
        )

    head_2k_lower = head[:2048].lower()
    if suffix in (".html", ".htm") or any(
        marker in head_2k_lower
        for marker in (b"<!doctype html", b"<html", b"<head>", b"<body")
    ):
        raise DataValidationError(
            f"Файл «{name}» является сохранённой веб-страницей (HTML), а не файлом данных. "
            f"Скачайте сам файл выгрузки (.xlsx, .csv, .json или .xml), а не веб-страницу."
        )

    if suffix == ".json":
        return "json"
    if suffix == ".csv":
        return "csv"
    if suffix == ".xml":
        return "xml"

    head_stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if head_stripped.startswith((b"[", b"{")):
        return "json"
    if head_stripped.startswith(b"<"):
        return "xml"
    if (
        b"PlaceNumber" in head
        or b"global_id" in head
        or "Кладбище".encode("utf-8") in head
        or "Кладбище".encode("cp1251") in head
    ):
        return "csv"

    raise DataValidationError(
        f"Не удалось определить формат файла «{name}». "
        f"Поддерживаются файлы выгрузок .xlsx, .csv, .json, .xml (в том числе в архивах .zip и .gz)."
    )


def _strip_gz_suffix(name: str) -> str:
    """Возвращает расширение файла перед .gz (например, '.json' для 'dump.json.gz')."""
    p = Path(name)
    if p.suffix.lower() == ".gz":
        return Path(p.stem).suffix.lower()
    return p.suffix.lower()


@contextmanager
def _open_source_binary(path: Path, display_name: str) -> Iterator[BinaryIO]:
    """Открывает бинарный поток данных напрямую из файла, .zip или .gz без распаковки на диск.

    Args:
        path: Путь к входному файлу на диске.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Бинарный поток с содержимым файла данных.
    """
    with path.open("rb") as probe:
        magic = probe.read(4)

    if magic.startswith(b"\x1f\x8b"):
        with gzip.open(path, "rb") as gz_f:
            yield gz_f  # type: ignore[misc]
        return

    if magic.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        with zipfile.ZipFile(path, "r") as zf:
            if not _is_xlsx_namelist(zf.namelist()):
                member = _find_zip_dataset_member(zf)
                if member is None:
                    raise DataValidationError(
                        f"ZIP-архив «{display_name}» не содержит файла данных (.xlsx, .json, .csv или .xml)."
                    )
                with zf.open(member, "r") as inner_f:
                    yield inner_f  # type: ignore[misc]
                return

    with path.open("rb") as raw_f:
        yield raw_f


@contextmanager
def _open_source_text(
    path: Path,
    display_name: str,
    encoding: str,
    newline: str | None = None,
) -> Iterator[io.TextIOWrapper]:
    """Открывает текстовый поток данных напрямую из файла, .zip или .gz."""
    with _open_source_binary(path, display_name) as raw_f:
        with io.TextIOWrapper(raw_f, encoding=encoding, newline=newline) as text_f:
            yield text_f


@contextmanager
def _open_xlsx_zipfile(path: Path, display_name: str) -> Iterator[zipfile.ZipFile]:
    """Открывает XLSX-книгу как ZipFile (напрямую, из внешнего .zip или из .xlsx.gz).

    Args:
        path: Путь к файлу .xlsx, .zip (с .xlsx внутри) или .xlsx.gz.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Объект zipfile.ZipFile для чтения листов XLSX.
    """
    with path.open("rb") as probe:
        magic = probe.read(4)

    if magic.startswith(b"\x1f\x8b"):
        with tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024) as tmp_f:
            with gzip.open(path, "rb") as gz_f:
                shutil.copyfileobj(gz_f, tmp_f, length=65536)
            tmp_f.seek(0)
            with zipfile.ZipFile(tmp_f, "r") as zf:
                yield zf
        return

    with zipfile.ZipFile(path, "r") as outer_zf:
        if _is_xlsx_namelist(outer_zf.namelist()):
            yield outer_zf
            return
        member = _find_zip_dataset_member(outer_zf)
        if member is None:
            raise DataValidationError(
                f"ZIP-архив «{display_name}» не содержит таблицы Excel (.xlsx)."
            )
        with outer_zf.open(member, "r") as inner_f:
            with zipfile.ZipFile(inner_f, "r") as inner_zf:
                yield inner_zf


def validate_source_file(
    file_path: str | Path,
    display_name: str | None = None,
) -> str:
    """Проверяет существование, непустоту и сигнатуру формата входного файла (Фаза 1).

    Поддерживает прямые файлы (.xlsx, .json, .csv, .xml), а также архивы .zip и .gz
    (с проверкой содержимого внутри архива без распаковки на диск). Распознаёт
    неподдерживаемые архивы (.rar, .7z, .tar.gz), старый Excel (.xls), PDF и HTML.

    Args:
        file_path: Путь к проверяемому файлу на диске.
        display_name: Отображаемое имя файла для сообщений об ошибках (если отличается от имени пути).

    Returns:
        Строковый код распознанного формата данных: 'xlsx', 'json', 'csv' или 'xml'.

    Raises:
        DataValidationError: Если файл отсутствует, пуст, повреждён или имеет неподдерживаемый формат.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    if not path.is_file():
        raise DataValidationError(f"Файл не найден: «{name}».")

    try:
        st_size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(4096)
            is_all_ws = head.lstrip(b"\xef\xbb\xbf\xff\xfe\xfe\xff").strip() == b""
            if is_all_ws and st_size > 4096:
                while chunk := f.read(65536):
                    if chunk.strip():
                        is_all_ws = False
                        break
    except OSError as exc:
        raise DataValidationError(f"Не удалось прочитать файл «{name}»: {exc}") from exc

    if st_size == 0 or is_all_ws:
        raise DataValidationError(
            f"Файл «{name}» пуст (0 байт). Скачайте полный файл выгрузки (.xlsx, .csv, .json, .xml, .zip или .gz)."
        )

    suffix = Path(name).suffix.lower() or path.suffix.lower()

    if head.startswith(b"Rar!\x1a\x07") or suffix == ".rar":
        raise DataValidationError(
            f"Файл «{name}» является архивом RAR. Распакуйте архив и загрузите "
            f"находящийся внутри файл (.xlsx, .csv, .json или .xml)."
        )

    if head.startswith(b"7z\xbc\xaf\x27\x1c") or suffix == ".7z":
        raise DataValidationError(
            f"Файл «{name}» является архивом 7-Zip (.7z). Распакуйте архив и загрузите "
            f"находящийся внутри файл (.xlsx, .csv, .json или .xml)."
        )

    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or suffix == ".xls":
        raise DataValidationError(
            f"Файл «{name}» имеет устаревший бинарный формат Excel 97–2003 (.xls). "
            f"Пересохраните его в Excel в формате «Книга Excel (.xlsx)» или «CSV (разделители — запятые)»."
        )

    if head.startswith(b"%PDF-") or suffix == ".pdf":
        raise DataValidationError(
            f"Файл «{name}» является документом PDF, а не таблицей данных. "
            f"Загрузите выгрузку в формате .xlsx, .csv, .json или .xml."
        )

    head_2k_lower = head[:2048].lower()
    if suffix in (".html", ".htm") or any(
        marker in head_2k_lower
        for marker in (b"<!doctype html", b"<html", b"<head>", b"<body")
    ):
        raise DataValidationError(
            f"Файл «{name}» является сохранённой веб-страницей (HTML), а не файлом данных. "
            f"Скачайте сам файл выгрузки (.xlsx, .csv, .json или .xml), а не веб-страницу."
        )

    if head.startswith(b"\x1f\x8b") or suffix == ".gz":
        try:
            with gzip.open(path, "rb") as gz_f:
                inner_head = gz_f.read(4096)
        except (gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
            raise DataValidationError(
                f"Архив GZIP «{name}» повреждён или скачан не полностью: {exc}"
            ) from exc
        if inner_head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            try:
                with _open_xlsx_zipfile(path, name) as zf:
                    if _is_xlsx_namelist(zf.namelist()):
                        return "xlsx"
            except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
                raise DataValidationError(
                    f"Файл внутри GZIP «{name}» повреждён: {exc}"
                ) from exc
            raise DataValidationError(
                f"Архив GZIP «{name}» содержит ZIP-файл, но не таблицу Excel (.xlsx)."
            )
        inner_suffix = _strip_gz_suffix(name)
        return _detect_raw_format(inner_head, name, inner_suffix)

    is_pk_magic = head.startswith((b"PK\x03\x04", b"PK\x05\x06"))
    if is_pk_magic or suffix in (".zip", ".xlsx"):
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = zf.namelist()
                if _is_xlsx_namelist(names):
                    return "xlsx"

                member = _find_zip_dataset_member(zf)
                if member is not None:
                    member_suffix = Path(member).suffix.lower()
                    with zf.open(member, "r") as inner_f:
                        inner_head = inner_f.read(4096)
                    if member_suffix == ".xlsx" or inner_head.startswith(
                        (b"PK\x03\x04", b"PK\x05\x06")
                    ):
                        with zf.open(member, "r") as inner_xlsx_f:
                            with zipfile.ZipFile(inner_xlsx_f, "r") as inner_zf:
                                if _is_xlsx_namelist(inner_zf.namelist()):
                                    return "xlsx"
                        raise DataValidationError(
                            f"В файле XLSX «{Path(member).name}» внутри архива «{name}» не найдено ни одного листа с данными."
                        )
                    return _detect_raw_format(
                        inner_head, f"{name} → {Path(member).name}", member_suffix
                    )
        except DataValidationError:
            raise
        except RuntimeError as exc:
            raise DataValidationError(
                f"Не удалось прочитать ZIP «{name}». Проверьте способ сжатия и защиту паролем."
            ) from exc
        except (zipfile.BadZipFile, EOFError, zlib.error, OSError) as exc:
            raise DataValidationError(
                f"Файл «{name}» повреждён или скачан не полностью "
                f"(ошибка чтения ZIP-контейнера). Проверьте размер файла и скачайте его заново."
            ) from exc

        if suffix == ".xlsx" and "xl/workbook.xml" in names:
            raise DataValidationError(
                f"В файле XLSX «{name}» не найдено ни одного листа с данными."
            )
        raise DataValidationError(
            f"Файл «{name}» является ZIP-архивом (или документом Office), "
            f"но не содержит файла выгрузки (.xlsx, .json, .csv или .xml)."
        )

    return _detect_raw_format(head, name, suffix)


def _is_valid_source_date(date_str: str) -> bool:
    """Проверяет, что строка YYYY-MM-DD является реальной датой (не заглушкой 2999-01-01).

    Args:
        date_str: Строка даты в формате 'YYYY-MM-DD'.

    Returns:
        True, если дата валидна и год находится в допустимом диапазоне.
    """
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        max_year = datetime.now(timezone.utc).year + 1
        return 1990 <= dt.year <= max_year
    except ValueError:
        return False


def _strip_xml_ns(tag: str) -> str:
    """Удаляет пространство имён XML из имени тега.

    Args:
        tag: Полное имя XML-тега (возможно, в формате '{namespace}localname').

    Returns:
        Локальное имя тега без пространства имён.
    """
    return tag.split("}", 1)[1] if "}" in tag else tag


def _detect_file_encoding(
    path: Path,
    sample_size: int = 65536,
    display_name: str | None = None,
) -> str:
    """Определяет кодировку текстового файла (включая .zip и .gz) по начальному блоку байт.

    Args:
        path: Путь к проверяемому файлу.
        sample_size: Размер читаемого образца в байтах (по умолчанию 64 КБ).
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Returns:
        Название подходящей кодировки ('utf-16', 'utf-8-sig', 'utf-8' или 'cp1251').
    """
    with _open_source_binary(path, display_name or path.name) as bf:
        sample = bf.read(sample_size)
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            sample.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"


def _build_plot_record(
    fields: dict[str, Any],
    inscriptions: list[str] | None = None,
) -> PlotRecord | None:
    """Создаёт PlotRecord из сырого словаря атрибутов участка табличной/JSON/XML выгрузки.

    Args:
        fields: Словарь сырых полей участка (global_id, PlaceNumber, Cemetery и др.).
        inscriptions: Предварительно разобранный список строк надписей (если уже извлечён).

    Returns:
        Объект PlotRecord или None, если global_id отсутствует или некорректен.
    """
    raw_gid = fields.get("global_id")
    if raw_gid is None:
        return None
    gid_str = str(raw_gid).strip()
    if not gid_str or gid_str == "global_id":
        return None
    try:
        global_id = int(gid_str)
    except (ValueError, TypeError):
        return None

    place_raw = fields.get("PlaceNumber")
    place_number = clean_text(str(place_raw)) if place_raw is not None else ""
    place_number = place_number or None

    cemetery_raw = fields.get("Cemetery")
    cemetery_name = (
        clean_text(str(cemetery_raw)) if cemetery_raw is not None else ""
    ) or "Неизвестное"

    raw_gtype = fields.get("GraveType")
    grave_type = parse_grave_type(clean_text(raw_gtype) if isinstance(raw_gtype, str) else raw_gtype)
    if inscriptions is None:
        raw_insc = fields.get("Inscription")
        inscriptions = (
            split_inscription_cell(str(raw_insc)) if raw_insc is not None else []
        )

    raw_tomb = fields.get("HasTombstone")
    has_tombstone = parse_has_tombstone(
        clean_text(raw_tomb) if isinstance(raw_tomb, str) else raw_tomb, bool(inscriptions)
    )
    cemetery_code, plot_section = parse_place_number(place_number)
    geo_data = _geo_in_range(fields.get("geoData"))
    geo_center = _geo_in_range(fields.get("geodata_center"))
    geometry = extract_plot_geometry(geo_data, geo_center)

    return PlotRecord(
        global_id=global_id,
        cemetery_name=cemetery_name,
        cemetery_code=cemetery_code,
        place_number=place_number,
        plot_section=plot_section,
        grave_type=grave_type,
        has_tombstone=has_tombstone,
        inscriptions=inscriptions,
        lon=geometry.lon,
        lat=geometry.lat,
        area=geometry.area,
        ring=encode_ring(geometry.ring) if geometry.ring is not None else None,
    )


def _extract_date_from_filename(fname: str) -> str | None:
    """Извлекает дату ДД.ММ.ГГГГ или ГГГГ-ММ-ДД из имени файла."""
    for m_dmy in FILENAME_DMY_RE.finditer(fname):
        d_s, m_s, y_s = m_dmy.group(1), m_dmy.group(2), m_dmy.group(3)
        candidate = f"{y_s}-{m_s}-{d_s}"
        if _is_valid_source_date(candidate):
            return candidate

    for m_ymd in FILENAME_YMD_RE.finditer(fname):
        y_s, m_s, d_s = m_ymd.group(1), m_ymd.group(2), m_ymd.group(3)
        candidate = f"{y_s}-{m_s}-{d_s}"
        if _is_valid_source_date(candidate):
            return candidate

    return None


def _extract_date_from_xlsx_zip(zf: zipfile.ZipFile) -> str | None:
    """Извлекает дату создания/изменения из метаданных XLSX (core.xml или sheet*.xml)."""
    if "docProps/core.xml" in zf.namelist():
        core_xml = zf.read("docProps/core.xml").decode("utf-8", errors="ignore")
        root = ET.fromstring(core_xml)
        for elem in root.iter():
            if _strip_xml_ns(elem.tag) in ("created", "modified"):
                text = (elem.text or "").strip()
                m = ISO_DATE_PREFIX_RE.match(text)
                if m and _is_valid_source_date(m.group(1)):
                    return m.group(1)
    for info in zf.infolist():
        if info.filename.startswith("xl/worksheets/sheet"):
            y, mo, d = info.date_time[:3]
            candidate = f"{y:04d}-{mo:02d}-{d:02d}"
            if _is_valid_source_date(candidate):
                return candidate
    return None


def _file_identity(st: os.stat_result) -> str:
    key = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    return hashlib.sha256(str(key).encode("ascii")).hexdigest()


@functools.lru_cache(maxsize=256)
def _detect_source_date_cached(path_str: str, identity: str) -> str | None:
    """Кешируемая реализация detect_source_date."""
    del identity
    path = Path(path_str)
    inner_member: str | None = None
    if path.is_file() and (
        path.suffix.lower() in (".xlsx", ".zip") or zipfile.is_zipfile(path)
    ):
        try:
            with zipfile.ZipFile(path, "r") as zf:
                if _is_xlsx_namelist(zf.namelist()):
                    found = _extract_date_from_xlsx_zip(zf)
                    if found:
                        return found
                else:
                    inner_member = _find_zip_dataset_member(zf)
                    if inner_member and Path(inner_member).suffix.lower() == ".xlsx":
                        with zf.open(inner_member, "r") as inner_f:
                            with zipfile.ZipFile(inner_f, "r") as inner_zf:
                                found = _extract_date_from_xlsx_zip(inner_zf)
                                if found:
                                    return found
        except (zipfile.BadZipFile, ET.ParseError, LookupError, RuntimeError, OSError):
            pass

    if inner_member:
        found_inner = _extract_date_from_filename(Path(inner_member).name)
        if found_inner:
            return found_inner

    return _extract_date_from_filename(path.name)


def detect_source_date(file_path: str | Path) -> str | None:
    """Определяет дату актуальности файла данных (включая .zip и .gz).

    Приоритеты (от самого надёжного источника к запасному):
      1. Внутренние метаданные XLSX (docProps/core.xml → xl/worksheets/sheet*.xml) —
         как для обычного .xlsx, так и для .xlsx внутри .zip.
      2. Для .zip-архива — дата в имени файла данных внутри архива.
      3. Дата в имени самого файла/архива (ДД.ММ.ГГГГ → ГГГГ-ММ-ДД, исключая 2999-01-01).

    Args:
        file_path: Путь к файлу источника.

    Returns:
        Строка даты в формате 'YYYY-MM-DD' или None, если дата не указана.
    """
    path = Path(file_path)
    if path.is_file():
        st = path.stat()
        return _detect_source_date_cached(str(path.resolve()), _file_identity(st))
    return _extract_date_from_filename(path.name)


def compute_file_sha256(
    file_path: str | Path, cancel_token: ImportCancelToken | None = None
) -> str:
    """Потоково вычисляет SHA-256 файла блоками по 256 КБ без нагрузки на RAM.

    Args:
        file_path: Путь к файлу.
        cancel_token: Необязательный признак отмены, проверяется после каждого блока.

    Returns:
        Шестнадцатеричная строка SHA-256 дайджеста.

    Raises:
        ImportCancelledError: Отмена запрошена во время вычисления.
    """
    h = hashlib.sha256()
    with Path(file_path).open("rb") as f:
        while chunk := f.read(262144):
            h.update(chunk)
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
    return h.hexdigest()


def _col_letter(cell_ref: str) -> str:
    """Извлекает буквенный индекс колонки из ссылки ячейки XLSX (например, 'A3' -> 'A').

    Args:
        cell_ref: Ссылка на ячейку XLSX (например, 'A3', 'BC12').

    Returns:
        Буквенное обозначение колонки или пустая строка.
    """
    i = 0
    n = len(cell_ref)
    while i < n and cell_ref[i].isalpha():
        i += 1
    return cell_ref[:i]


def _load_xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    """Загружает таблицу общих строк xl/sharedStrings.xml, если она не пуста.

    Args:
        zf: Открытый ZIP-архив файла XLSX.

    Returns:
        Список строк из таблицы sharedStrings.
    """
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    strings: list[str] = []
    with zf.open("xl/sharedStrings.xml") as f:
        for _, elem in ET.iterparse(f, events=("end",)):
            if _strip_xml_ns(elem.tag) == "si":
                parts = [
                    t.text or "" for t in elem.iter() if _strip_xml_ns(t.tag) == "t"
                ]
                strings.append("".join(parts))
                elem.clear()
    return strings


def _extract_cell_text(cell_elem: ET.Element, shared_strings: list[str]) -> str:
    """Извлекает текстовое значение одной ячейки <c> из листа XLSX.

    Args:
        cell_elem: XML-элемент ячейки <c>.
        shared_strings: Таблица общих строк XLSX.

    Returns:
        Строковое значение ячейки.
    """
    cell_type = cell_elem.attrib.get("t", "")
    if cell_type == "inlineStr":
        texts: list[str] = []
        for sub in cell_elem.iter():
            if _strip_xml_ns(sub.tag) == "t" and sub.text:
                texts.append(sub.text)
        return "".join(texts)

    val_text = ""
    for sub in cell_elem:
        if _strip_xml_ns(sub.tag) == "v":
            val_text = sub.text or ""
            break

    if cell_type == "s" and val_text:
        idx = int(val_text)
        if 0 <= idx < len(shared_strings):
            return shared_strings[idx]
    return val_text


def iter_xlsx_plots(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[PlotRecord]:
    """Потоково читает записи участков из оригинального файла .xlsx (data.mos.ru).

    Игнорирует некорректный тег <dimension ref="A1"/> и очищает обработанные XML-узлы
    для поддержания константного потребления оперативной памяти.

    Args:
        file_path: Путь к файлу .xlsx.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Объекты PlotRecord по одному на строку участка.

    Raises:
        DataValidationError: Если файл не является корректной таблицей XLSX реестра захоронений.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    fmt = validate_source_file(path, display_name=name)
    if fmt != "xlsx":
        raise DataValidationError(f"Файл «{name}» не является таблицей Excel (.xlsx).")

    plots_yielded = 0
    try:
        with _open_xlsx_zipfile(path, name) as zf:
            shared_strings = _load_xlsx_shared_strings(zf)
            sheet_names = [
                n
                for n in zf.namelist()
                if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            ]
            if not sheet_names:
                raise DataValidationError(
                    f"В файле XLSX «{name}» не найдено ни одного листа с данными."
                )
            sheet_path = sorted(sheet_names)[0]

            header_map: dict[str, str] = {}
            first_row_cols: list[str] = []
            non_empty_rows_seen = 0
            sheet_data_elem: ET.Element | None = None
            rows_since_purge = 0

            with zf.open(sheet_path) as f:
                for event, elem in ET.iterparse(f, events=("start", "end")):
                    tag_name = _strip_xml_ns(elem.tag)
                    if event == "start":
                        if tag_name == "sheetData":
                            sheet_data_elem = elem
                        continue

                    if tag_name != "row":
                        continue

                    row_cells: dict[str, str] = {}
                    col_idx = 0
                    for cell in elem:
                        if _strip_xml_ns(cell.tag) == "c":
                            ref = cell.attrib.get("r", "")
                            col = _col_letter(ref) or (
                                chr(ord("A") + col_idx)
                                if col_idx < 26
                                else str(col_idx)
                            )
                            row_cells[col] = _extract_cell_text(cell, shared_strings)
                            col_idx += 1

                    elem.clear()
                    rows_since_purge += 1
                    if sheet_data_elem is not None and rows_since_purge >= 250:
                        del sheet_data_elem[:]
                        rows_since_purge = 0

                    if not row_cells or not any(
                        v and v.strip() for v in row_cells.values()
                    ):
                        continue

                    if not header_map:
                        non_empty_rows_seen += 1
                        candidate_map = {
                            col: _normalize_header_name(val)
                            for col, val in row_cells.items()
                        }
                        if "global_id" in candidate_map.values():
                            header_map = candidate_map
                            continue
                        if non_empty_rows_seen == 1:
                            first_row_cols = [
                                val.strip()
                                for val in row_cells.values()
                                if val and val.strip()
                            ]
                            continue
                        found_cols = (
                            ", ".join(first_row_cols[:6]) if first_row_cols else "пусто"
                        )
                        raise DataValidationError(
                            f"Таблица XLSX «{name}» не похожа на выгрузку реестра захоронений data.mos.ru "
                            f"(отсутствует обязательная колонка «global_id»). Обнаружены колонки: {found_cols}."
                        )

                    field_vals = {
                        header_map.get(col, col): val for col, val in row_cells.items()
                    }
                    record = _build_plot_record(field_vals)
                    if record is not None:
                        plots_yielded += 1
                        yield record

            if not header_map:
                if first_row_cols:
                    found_cols = ", ".join(first_row_cols[:6])
                    raise DataValidationError(
                        f"Таблица XLSX «{name}» не похожа на выгрузку реестра захоронений data.mos.ru "
                        f"(отсутствует обязательная колонка «global_id»). Обнаружены колонки: {found_cols}."
                    )
                raise DataValidationError(
                    f"В файле XLSX «{name}» не найдено ни одной строки с данными."
                )
    except DataValidationError:
        raise
    except (ET.ParseError, LookupError, RuntimeError, zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise DataValidationError(
            f"Файл XLSX «{name}» повреждён или обрезан "
            f"(ошибка разбора XML на участке №{plots_yielded + 1}): {exc}"
        ) from exc


def _iter_json_objects_from_file(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Потоково извлекает JSON-объекты верхнего уровня из массива JSON или JSONL.

    Читает файл фиксированными текстовыми чанками и разбирает объекты через
    JSONDecoder.raw_decode, поэтому одинаково корректно и с ограниченным
    потреблением памяти обрабатывает многострочный JSON, минифицированный
    однострочный JSON любого размера и JSONL. Проверяет целостность
    JSON-документа и выбрасывает DataValidationError при обрыве файла.

    Args:
        file_path: Путь к JSON-файлу.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Словари объектов верхнего уровня.

    Raises:
        DataValidationError: Если JSON повреждён, обрезан или содержит бинарные данные.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    validate_source_file(path, display_name=name)

    with _open_source_binary(path, name) as bf:
        sample = bf.read(65536)
    if b"\x00" in sample:
        raise DataValidationError(
            f"Файл «{name}» имеет неподдерживаемую кодировку или содержит бинарные данные "
            f"(ожидался текстовый JSON в UTF-8 или Windows-1251)."
        )

    chosen_enc = _detect_file_encoding(path, sample_size=65536, display_name=name)
    decoder = json.JSONDecoder()
    buffer = ""
    first_char: str | None = None
    last_non_ws_char = ""
    is_array = False
    array_opened = False
    objs_yielded = 0

    try:
        with _open_source_text(path, name, encoding=chosen_enc) as f:
            while True:
                chunk = f.read(JSON_READ_CHUNK_SIZE)
                if not chunk:
                    break
                if "\x00" in chunk:
                    raise DataValidationError(
                        f"Файл «{name}» содержит бинарные данные (нулевые байты) "
                        f"и не является корректным JSON-документом."
                    )
                if first_char is None:
                    chunk = chunk.lstrip("\ufeff")
                stripped = chunk.strip()
                if stripped:
                    if first_char is None:
                        first_char = stripped[0]
                        if first_char not in ("[", "{"):
                            raise DataValidationError(
                                f"Файл «{name}» не является корректным JSON-документом."
                            )
                        is_array = first_char == "["
                    last_non_ws_char = stripped[-1]

                buffer += chunk
                idx = 0
                buf_len = len(buffer)
                if is_array and not array_opened:
                    while idx < buf_len and buffer[idx] in " \t\r\n":
                        idx += 1
                    if idx < buf_len and buffer[idx] == "[":
                        array_opened = True
                        idx += 1

                while idx < buf_len:
                    while idx < buf_len and buffer[idx] in " \t\r\n,":
                        idx += 1
                    if idx >= buf_len or buffer[idx] == "]":
                        break
                    try:
                        obj, next_idx = decoder.raw_decode(buffer, idx)
                        if not isinstance(obj, dict):
                            raise DataValidationError(
                                f"JSON-файл «{name}» имеет неизвестную структуру и не содержит "
                                f"записей захоронений data.mos.ru (ожидались JSON-объекты)."
                            )
                        objs_yielded += 1
                        yield obj
                        idx = next_idx
                    except json.JSONDecodeError:
                        break
                buffer = buffer[idx:]
                if len(buffer) > JSON_MAX_BUFFER_SIZE:
                    raise DataValidationError(
                        f"Файл JSON «{name}» содержит синтаксическую ошибку или повреждён."
                    )
    except UnicodeDecodeError as exc:
        raise DataValidationError(
            f"Файл «{name}» имеет неподдерживаемую кодировку или содержит бинарные данные "
            f"(ожидался текстовый JSON в UTF-8 или Windows-1251)."
        ) from exc
    except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise DataValidationError(
            f"Архив «{name}» повреждён или обрезан при чтении JSON: {exc}"
        ) from exc

    tail = buffer.strip()
    if tail not in ("", "]") or (first_char == "[" and last_non_ws_char != "]"):
        raise DataValidationError(
            f"Файл JSON «{name}» обрезан, повреждён или скачан не полностью "
            f"(неожиданный конец файла после {objs_yielded} записей)."
        )


def _parse_original_json_object(obj: dict[str, Any]) -> PlotRecord | None:
    """Преобразует объект оригинального JSON data.mos.ru (плоский или с Cells) в PlotRecord.

    Args:
        obj: Словарь одной записи JSON.

    Returns:
        Объект PlotRecord или None, если запись не содержит валидного global_id.
    """
    cells = obj.get("Cells") if isinstance(obj.get("Cells"), dict) else obj
    raw_gid = cells.get("global_id") or obj.get("global_id")
    if raw_gid is None:
        return None

    raw_insc = cells.get("Inscription")
    inscriptions: list[str] = []
    if isinstance(raw_insc, str):
        inscriptions = split_inscription_cell(raw_insc)
    elif isinstance(raw_insc, list):
        for item in raw_insc:
            if isinstance(item, str) and item.strip():
                inscriptions.extend(split_inscription_cell(item))
            elif isinstance(item, dict):
                val = item.get("Inscription")
                if isinstance(val, str) and val.strip():
                    inscriptions.extend(split_inscription_cell(val))

    fields = dict(cells)
    fields["global_id"] = raw_gid
    return _build_plot_record(fields, inscriptions=inscriptions)


def iter_json_plots(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[PlotRecord]:
    """Потоково читает участки из оригинального JSON-файла выгрузки data.mos.ru.

    Поддерживает как прямую выгрузку портала (объекты с полем 'global_id'),
    так и формат API apidata.mos.ru (объекты с вложенным словарём 'Cells').

    Args:
        file_path: Путь к файлу .json.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Объекты PlotRecord.

    Raises:
        DataValidationError: Если JSON пуст, обрезан или имеет неизвестную схему.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    objs_seen = 0
    plots_yielded = 0

    for obj in _iter_json_objects_from_file(path, display_name=name):
        objs_seen += 1
        cells_dict = obj.get("Cells") if isinstance(obj.get("Cells"), dict) else None
        is_original_schema = "global_id" in obj or (
            cells_dict is not None and "global_id" in cells_dict
        )

        if not is_original_schema:
            if plots_yielded == 0:
                raise DataValidationError(
                    f"JSON-файл «{name}» имеет неизвестную структуру и не содержит записей "
                    f"захоронений data.mos.ru (ожидалось поле «global_id»)."
                )
            continue

        parsed = _parse_original_json_object(obj)
        if parsed is not None:
            plots_yielded += 1
            yield parsed

    if objs_seen == 0 or plots_yielded == 0:
        raise DataValidationError(
            f"В JSON-файле «{name}» не найдено ни одной записи о захоронениях data.mos.ru."
        )


def iter_csv_plots(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[PlotRecord]:
    """Потоково читает записи участков из оригинального CSV-файла data.mos.ru.

    Автоматически определяет кодировку (utf-16 / utf-8-sig / utf-8 / cp1251),
    разделитель (; или ,) и поддерживает русские заголовки колонок.

    Args:
        file_path: Путь к файлу .csv.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Объекты PlotRecord.

    Raises:
        DataValidationError: Если файл содержит бинарные данные, некорректную кодировку или не имеет колонки global_id.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    validate_source_file(path, display_name=name)

    chosen_enc = _detect_file_encoding(path, sample_size=65536, display_name=name)
    if chosen_enc != "utf-16":
        with _open_source_binary(path, name) as bf:
            if b"\x00" in bf.read(65536):
                raise DataValidationError(
                    f"Файл «{name}» содержит бинарные данные (нулевые байты) "
                    f"и не является текстовым CSV-файлом."
                )

    with _open_source_binary(path, name) as raw_hf:
        head_sample = raw_hf.read(8192).decode(chosen_enc, errors="ignore")
    semi_count = head_sample.count(";")
    comma_count = head_sample.count(",")
    tab_count = head_sample.count("\t")
    if tab_count > semi_count and tab_count > comma_count:
        delimiter = "\t"
    elif semi_count >= comma_count:
        delimiter = ";"
    else:
        delimiter = ","

    csv.field_size_limit(10 * 1024 * 1024)
    try:
        with _open_source_text(path, name, encoding=chosen_enc, newline="") as f:
            reader = csv.reader(f, delimiter=delimiter)
            headers: list[str] = []
            first_row_cols: list[str] = []
            non_empty_rows_seen = 0

            for row in reader:
                if not row or not any(c and c.strip() for c in row):
                    continue
                if any("\x00" in c for c in row):
                    raise DataValidationError(
                        f"Файл «{name}» содержит бинарные данные (нулевые байты) "
                        f"и не является текстовым CSV-файлом."
                    )
                if not headers:
                    non_empty_rows_seen += 1
                    candidate_headers = [_normalize_header_name(col) for col in row]
                    if "global_id" in candidate_headers:
                        headers = candidate_headers
                        continue
                    if non_empty_rows_seen == 1:
                        first_row_cols = [
                            col.strip() for col in row if col and col.strip()
                        ]
                        continue
                    found_cols = (
                        ", ".join(first_row_cols[:6]) if first_row_cols else "пусто"
                    )
                    raise DataValidationError(
                        f"CSV-файл «{name}» не содержит обязательной колонки «global_id» "
                        f"(обнаружены колонки: {found_cols}). Проверьте, что это выгрузка реестра захоронений data.mos.ru."
                    )

                row_map = {
                    headers[i]: row[i] for i in range(min(len(headers), len(row)))
                }
                record = _build_plot_record(row_map)
                if record is not None:
                    yield record

            if not headers:
                found_cols = (
                    ", ".join(first_row_cols[:6]) if first_row_cols else "пусто"
                )
                raise DataValidationError(
                    f"CSV-файл «{name}» не содержит обязательной колонки «global_id» "
                    f"(обнаружены колонки: {found_cols}). Проверьте, что это выгрузка реестра захоронений data.mos.ru."
                )
    except DataValidationError:
        raise
    except UnicodeDecodeError as exc:
        raise DataValidationError(
            f"Ошибка декодирования текста в CSV-файле «{name}»: {exc}. "
            f"Сохраните файл в кодировке UTF-8 или Windows-1251."
        ) from exc
    except csv.Error as exc:
        raise DataValidationError(
            f"Ошибка формата CSV в файле «{name}»: {exc}. "
            f"Возможно, файл повреждён или содержит незакрытые кавычки."
        ) from exc
    except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise DataValidationError(
            f"Архив «{name}» повреждён или обрезан при чтении CSV: {exc}"
        ) from exc


def _geo_in_range(raw: Any) -> Any:
    """Геометрия, если все её координаты — конечные числа в пределах lon ±180, lat ±90.

    `nan`, `inf`, `1e308` и подобные значения (повреждённый файл) означают «геометрии
    нет»: иначе в базу попали бы lon = inf, а кодирование контура упало бы.

    Args:
        raw: Поле geoData или geodata_center (словарь или строка).

    Returns:
        Разобранный словарь геометрии, исходное значение, если его не разобрать, или None.
    """
    obj = parse_geo_obj(raw)
    if obj is None:
        return raw
    return obj if _coords_in_range(obj.get("coordinates")) else None


def _coords_in_range(coords: Any) -> bool:
    """Все пары [lon, lat] во вложенных списках — конечные и в допустимых пределах."""
    if not isinstance(coords, list) or not coords:
        return True
    if not isinstance(coords[0], list):
        if len(coords) < 2:
            return True
        try:
            lon, lat = float(coords[0]), float(coords[1])
        except OverflowError:
            # Целое из сотен цифр: в float не помещается — координатой не является
            return False
        except (TypeError, ValueError):
            # Нечисловые значения отбрасываются дальше, при разборе геометрии
            return True
        return (
            math.isfinite(lon) and math.isfinite(lat) and abs(lon) <= 180 and abs(lat) <= 90
        )
    return all(_coords_in_range(c) for c in coords)


def _split_closed_rings(
    points: list[list[float]], short: list[list[list[float]]] | None = None
) -> list[list[list[float]]]:
    """Делит последовательность вершин на кольца по точке замыкания.

    Кольцо заканчивается, когда вершина повторяет его первую вершину. Задвоенные подряд
    вершины внутри кольца (`A, A, B, …`) считаются одной. Вершина, повторяющая
    замыкающую вершину предыдущего кольца, начинает следующее (части могут касаться
    в этой точке: `A, B, C, A, A, D, E, A`); если же такое кольцо замыкается на своей
    второй вершине, это была задвоенная замыкающая (`…, D, A, A, F, G, H, F`), и она
    отбрасывается. Кольцо меньше чем из трёх разных вершин (`A, B, A`) отбрасывается.
    Хвост без замыкающей вершины становится последним кольцом, если в нём не меньше
    трёх разных вершин.

    Args:
        points: Вершины [lon, lat] подряд, как их перечисляет плоский XML.
        short: Если задан, сюда дописываются отброшенные непустые кольца (и хвост) меньше
            чем из трёх разных вершин.

    Returns:
        Список колец; каждое кольцо — список вершин [lon, lat].
    """
    rings: list[list[list[float]]] = []
    current: list[list[float]] = []
    previous: list[float] | None = None
    starts_with_previous = False

    def close(ring: list[list[float]]) -> None:
        if len({tuple(v) for v in ring}) >= 3:
            rings.append(ring)
        elif ring and short is not None:
            short.append(ring)

    for pt in points:
        if current and pt == current[-1]:
            # Задвоенная вершина внутри кольца
            continue
        if not current:
            starts_with_previous = pt == previous
        current.append(pt)
        previous = pt
        if len(current) >= 3 and pt == current[0]:
            close(current)
            current = []
        elif starts_with_previous and len(current) >= 4 and pt == current[1]:
            # Кольцо началось с задвоенной замыкающей вершины предыдущего
            close(current[1:])
            current = []
    close(current)
    return rings


# Точка не дальше этого расстояния от ребра кольца (в градусах, ~0,1 мм) лежит на
# границе: координаты выгрузки округлены до 1e-9°, точка стыка на ребре с них сходит
POINT_ON_EDGE_TOLERANCE = 1e-9


def _point_position(pt: list[float], ring: list[list[float]]) -> int:
    """Положение точки относительно кольца: 1 — внутри, 0 — на границе, -1 — снаружи.

    Лучевой алгоритм на плоскости lon/lat; точка на ребре или в вершине — граница.
    """
    x, y = pt[0], pt[1]
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        cross = (xj - xi) * (y - yi) - (yj - yi) * (x - xi)
        # |cross| = длина ребра * расстояние до прямой; длина не больше |dx| + |dy|,
        # поэтому допуск по расстоянию — от 1 до √2 POINT_ON_EDGE_TOLERANCE
        eps = POINT_ON_EDGE_TOLERANCE
        if (
            abs(cross) <= eps * (abs(xj - xi) + abs(yj - yi))
            and min(xi, xj) - eps <= x <= max(xi, xj) + eps
            and min(yi, yj) - eps <= y <= max(yi, yj) + eps
        ):
            return 0
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return 1 if inside else -1


def _is_hole_of(ring: list[list[float]], polygon: list[list[list[float]]]) -> bool:
    """Кольцо — дыра полигона: ни одной вершины и середины ребра снаружи внешнего
    кольца, хотя бы одна такая точка внутри, и кольцо не лежит внутри уже известной
    дыры (там оно — отдельный остров).

    Соседние, совпадающие и пересекающиеся части MultiPolygon дырами не считаются.
    Проверка идёт по вершинам и серединам рёбер: пересечение, при котором все эти
    точки внутри, не распознаётся.
    """
    points = _ring_sample_points(ring)
    if not _points_within(points, polygon[0]):
        return False
    return not any(_points_within(points, hole) for hole in polygon[1:])


def _ring_sample_points(ring: list[list[float]]) -> list[list[float]]:
    """Вершины кольца и середины его рёбер (включая замыкающее)."""
    points = list(ring)
    for i in range(len(ring)):
        a, b = ring[i - 1], ring[i]
        points.append([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2])
    return points


def _points_within(points: list[list[float]], ring: list[list[float]]) -> bool:
    """Ни одна точка не снаружи кольца и хотя бы одна строго внутри."""
    positions = [_point_position(pt, ring) for pt in points]
    return -1 not in positions and 1 in positions


def _group_rings_into_polygons(
    rings: list[list[list[float]]],
) -> list[list[list[list[float]]]]:
    """Собирает кольца MultiPolygon в полигоны: кольцо внутри внешнего — его дыра.

    Args:
        rings: Кольца в порядке выгрузки (внешнее кольцо полигона идёт раньше его дыр).

    Returns:
        Координаты MultiPolygon: список полигонов, каждый — [внешнее кольцо, дыры...].
    """
    polygons: list[list[list[list[float]]]] = []
    for ring in rings:
        owner = next((poly for poly in polygons if ring and _is_hole_of(ring, poly)), None)
        if owner is not None:
            owner.append(ring)
        else:
            polygons.append([ring])
    return polygons


def _xml_geo_to_obj(elem: ET.Element) -> dict[str, Any] | None:
    """Собирает словарь GeoJSON из XML-элемента geoData / geodata_center.

    XML-выгрузка data.mos.ru пишет координаты плоским списком элементов
    <coordinates> (lon, lat, lon, lat, …) без вложенности колец, а тип — в <type>.
    Вложенные <coordinates> тоже поддерживаются: берутся все листовые значения
    по порядку. Кольца восстанавливаются по точке замыкания; в MultiPolygon кольцо,
    лежащее внутри внешнего кольца уже собранного полигона, — его дыра, остальные
    кольца — отдельные полигоны. Если ни одного кольца из трёх и более разных вершин
    нет, Polygon возвращается одним кольцом из всего списка вершин, MultiPolygon — с
    первым коротким кольцом: контура у них не будет, но будет центр, как у JSON.

    Args:
        elem: Элемент geoData или geodata_center.

    Returns:
        Словарь {'type', 'coordinates'} или None, если геометрии нет или она некорректна.
    """
    gtype = ""
    values: list[float] = []
    try:
        for node in elem.iter():
            tag = _strip_xml_ns(node.tag)
            if tag == "type" and node.text:
                gtype = node.text.strip()
            elif tag == "coordinates" and len(node) == 0 and node.text and node.text.strip():
                values.append(float(node.text.strip()))
    except ValueError:
        return None
    if not all(math.isfinite(v) for v in values):
        # «nan», «inf», «1e999» float() принимает, но координатами они не являются
        return None
    if len(values) < 2 or len(values) % 2:
        return None
    points = [[values[i], values[i + 1]] for i in range(0, len(values), 2)]

    if gtype == "Point":
        return {"type": "Point", "coordinates": points[0]}
    short: list[list[list[float]]] = []
    rings = _split_closed_rings(points, short)
    if not rings and short:
        # Все кольца — меньше чем из трёх разных вершин. Как в JSON, геометрия не
        # пропадает: Polygon читается одним кольцом из всего списка (так его записал бы
        # JSON с единственным кольцом: A, B, A, C — вырожденный контур из трёх вершин),
        # у MultiPolygon остаётся первое кольцо. Центр даст extract_plot_geometry.
        rings = [points] if gtype == "Polygon" else short[:1]
    if gtype == "Polygon":
        return {"type": "Polygon", "coordinates": rings}
    if gtype == "MultiPolygon":
        return {"type": "MultiPolygon", "coordinates": _group_rings_into_polygons(rings)}
    return None


def iter_xml_plots(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[PlotRecord]:
    """Потоково читает записи участков из оригинального XML-файла data.mos.ru.

    Args:
        file_path: Путь к файлу .xml.
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Yields:
        Объекты PlotRecord.

    Raises:
        DataValidationError: Если XML повреждён, обрезан или не содержит записей о захоронениях.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    validate_source_file(path, display_name=name)

    plots_yielded = 0
    elems_seen = 0
    try:
        with _open_source_binary(path, name) as raw_f:
            for _, elem in ET.iterparse(raw_f, events=("end",)):
                elems_seen += 1
                child_tags = {_strip_xml_ns(ch.tag) for ch in elem}
                if "global_id" not in child_tags or "Cemetery" not in child_tags:
                    if plots_yielded == 0 and elems_seen >= 5000:
                        raise DataValidationError(
                            f"XML-файл «{name}» не содержит записей о захоронениях data.mos.ru "
                            f"(ожидались элементы с полями «global_id» и «Cemetery»)."
                        )
                    continue

                field_map: dict[str, Any] = {}
                inscriptions: list[str] = []

                for ch in elem:
                    ctag = _strip_xml_ns(ch.tag)
                    if ctag == "Inscription":
                        nested = [
                            sub.text.strip()
                            for sub in ch.iter()
                            if sub is not ch
                            and _strip_xml_ns(sub.tag) == "Inscription"
                            and sub.text
                            and sub.text.strip()
                        ]
                        if nested:
                            for item in nested:
                                inscriptions.extend(split_inscription_cell(item))
                        elif ch.text and ch.text.strip():
                            inscriptions.extend(split_inscription_cell(ch.text))
                    elif ctag in ("geoData", "geodata_center") and len(ch):
                        field_map[ctag] = _xml_geo_to_obj(ch)
                    else:
                        field_map[ctag] = (ch.text or "").strip()

                elem.clear()

                record = _build_plot_record(field_map, inscriptions=inscriptions)
                if record is not None:
                    plots_yielded += 1
                    yield record
    except DataValidationError:
        raise
    except LookupError as exc:
        raise DataValidationError(f"Файл XML «{name}» содержит неизвестную кодировку.") from exc
    except ET.ParseError as exc:
        raise DataValidationError(
            f"Файл XML «{name}» повреждён, обрезан или содержит синтаксическую ошибку XML: {exc}"
        ) from exc
    except (zipfile.BadZipFile, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise DataValidationError(
            f"Архив «{name}» повреждён или обрезан при чтении XML: {exc}"
        ) from exc

    if plots_yielded == 0:
        raise DataValidationError(
            f"В XML-файле «{name}» не найдено записей о захоронениях data.mos.ru "
            f"(ожидались элементы с полями «global_id» и «Cemetery»)."
        )


def iter_plots_from_file(
    file_path: str | Path,
    display_name: str | None = None,
) -> Iterator[PlotRecord]:
    """Автоматически определяет формат входного файла и возвращает поток участков.

    Args:
        file_path: Путь к входному файлу (.xlsx, .json, .csv, .xml).
        display_name: Отображаемое имя файла для сообщений об ошибках.

    Returns:
        Итератор объектов PlotRecord.

    Raises:
        DataValidationError: Если файл не найден, пуст, повреждён или его формат не поддерживается.
    """
    path = Path(file_path)
    name = (display_name or path.name).strip() or path.name
    fmt = validate_source_file(path, display_name=name)
    if fmt == "xlsx":
        return iter_xlsx_plots(path, display_name=name)
    if fmt == "json":
        return iter_json_plots(path, display_name=name)
    if fmt == "csv":
        return iter_csv_plots(path, display_name=name)
    if fmt == "xml":
        return iter_xml_plots(path, display_name=name)
    raise DataValidationError(f"Не удалось определить формат файла «{name}».")


def _ensure_cemetery(
    conn: sqlite3.Connection,
    cemetery_cache: dict[str, tuple[int, str | None]],
    name: str,
    code: str | None,
) -> int:
    """Возвращает id кладбища из кэша или создаёт/обновляет запись в таблице cemeteries.

    Args:
        conn: Открытое соединение SQLite.
        cemetery_cache: Кэш кладбищ {name: (id, code)}.
        name: Наименование кладбища.
        code: Трёхзначный код кладбища из PlaceNumber (если есть).

    Returns:
        Числовой идентификатор кладбища в таблице cemeteries.
    """
    cached = cemetery_cache.get(name)
    if cached is not None:
        cid, existing_code = cached
        if code and not existing_code:
            conn.execute(
                "UPDATE cemeteries SET code = ? WHERE id = ? AND code IS NULL",
                (code, cid),
            )
            cemetery_cache[name] = (cid, code)
        return cid

    conn.execute(
        """
        INSERT INTO cemeteries (name, code)
        VALUES (?, ?)
        ON CONFLICT(name) DO UPDATE SET
            code = COALESCE(excluded.code, cemeteries.code)
        """,
        (name, code),
    )
    row = conn.execute(
        "SELECT id, code FROM cemeteries WHERE name = ?", (name,)
    ).fetchone()
    cid, db_code = int(row[0]), row[1]
    cemetery_cache[name] = (cid, db_code)
    return cid


def _parsed_fio(raw_line: str) -> tuple[str, str | None, str | None, str | None]:
    """Поисковые поля ФИО строки надписи так, как их записал бы текущий разбор."""
    parsed = parse_inscription_line(raw_line)
    return parsed.fio_norm, parsed.surname, parsed.firstname, parsed.patronymic


def _person_tuple(global_id: int, raw_line: str) -> tuple[Any, ...]:
    """Разбирает строку надписи и возвращает кортеж для вставки в таблицу persons.

    Args:
        global_id: Идентификатор участка захоронения.
        raw_line: Исходная строка надписи.

    Returns:
        Кортеж из 12 значений для SQL-запроса INSERT INTO persons.
    """
    p = parse_inscription_line(raw_line)
    return (
        global_id,
        p.raw_line,
        p.surname,
        p.firstname,
        p.patronymic,
        p.fio_norm,
        p.birth_year,
        p.birth_date_raw,
        p.death_year,
        p.death_date_raw,
        p.single_date_year,
        p.single_date_raw,
    )


def _norm_inscription_list(lines: list[str]) -> list[str]:
    """Нормализует список строк надписей для сравнения (см. inscription_compare_key).

    Args:
        lines: Список строк надписей.

    Returns:
        Список нормализованных строк.
    """
    return [inscription_compare_key(s) for s in lines]


def _flush_batch(
    conn: sqlite3.Connection,
    batch: list[PlotRecord],
    cemetery_cache: dict[str, tuple[int, str | None]],
    check_existing_in_db: bool,
    source_date: str | None = None,
) -> tuple[int, int, int, int]:
    """Записывает пачку участков и надписей в SQLite по правилам 'Свежесть + Полнота'.

    Args:
        conn: Открытое соединение SQLite.
        batch: Пачка записей PlotRecord для записи.
        cemetery_cache: Кэш кладбищ {name: (id, code)}.
        check_existing_in_db: Проверять ли наличие существующих участков в БД перед записью.
        source_date: Дата актуальности импортируемого файла ('YYYY-MM-DD' или None).

    Returns:
        Кортеж (plots_inserted, plots_updated, persons_inserted, persons_seen_in_batch).
    """
    if not batch:
        return 0, 0, 0, 0

    # Слияние возможных дублей global_id внутри одной пачки
    by_gid: dict[int, PlotRecord] = {}
    for item in batch:
        existing = by_gid.get(item.global_id)
        if existing is None:
            by_gid[item.global_id] = item
        else:
            existing.cemetery_code = existing.cemetery_code or item.cemetery_code
            existing.place_number = existing.place_number or item.place_number
            existing.plot_section = existing.plot_section or item.plot_section
            existing.has_tombstone = max(existing.has_tombstone, item.has_tombstone)
            existing.lon = existing.lon if existing.lon is not None else item.lon
            existing.lat = existing.lat if existing.lat is not None else item.lat
            existing.area = existing.area if existing.area is not None else item.area
            existing.ring = existing.ring if existing.ring is not None else item.ring
            existing.inscriptions.extend(item.inscriptions)

    existing_plots: dict[int, dict[str, Any]] = {}
    existing_lines_by_gid: dict[int, list[str]] = {}
    existing_fio_by_gid: dict[int, list[tuple[str, str, str | None, str | None, str | None]]] = {}

    if check_existing_in_db:
        gids = list(by_gid.keys())
        placeholders = ",".join("?" for _ in gids)
        rows = conn.execute(
            f"""
            SELECT
                global_id, cemetery_id, place_number, plot_section,
                grave_type, has_tombstone, person_count, lon, lat, area, source_date,
                g.ring
            FROM plots
            LEFT JOIN plot_geometry AS g USING (global_id)
            WHERE global_id IN ({placeholders})
            """,
            gids,
        ).fetchall()
        for r in rows:
            existing_plots[int(r[0])] = {
                "cemetery_id": int(r[1]),
                "place_number": r[2],
                "plot_section": r[3],
                "grave_type": int(r[4]),
                "has_tombstone": int(r[5]),
                "person_count": int(r[6]),
                "lon": float(r[7]) if r[7] is not None else None,
                "lat": float(r[8]) if r[8] is not None else None,
                "area": float(r[9]) if r[9] is not None else None,
                "source_date": r[10],
                "ring": bytes(r[11]) if r[11] is not None else None,
            }

        if existing_plots:
            ex_list = list(existing_plots.keys())
            ex_ph = ",".join("?" for _ in ex_list)
            p_rows = conn.execute(
                f"SELECT global_id, raw_line, fio_norm, surname, firstname, patronymic "
                f"FROM persons "
                f"WHERE global_id IN ({ex_ph}) ORDER BY id",
                ex_list,
            ).fetchall()
            for r in p_rows:
                existing_lines_by_gid.setdefault(int(r[0]), []).append(r[1])
                existing_fio_by_gid.setdefault(int(r[0]), []).append(
                    (r[1], r[2], r[3], r[4], r[5])
                )

    plots_to_insert: list[tuple[Any, ...]] = []
    plots_to_upsert: list[tuple[Any, ...]] = []
    gids_to_clear_persons: list[tuple[int]] = []
    persons_to_insert: list[tuple[Any, ...]] = []
    rings_to_upsert: list[tuple[int, bytes]] = []

    inserted_count = 0
    updated_count = 0
    persons_seen_in_batch = 0

    for gid, plot in by_gid.items():
        cid = _ensure_cemetery(
            conn, cemetery_cache, plot.cemetery_name, plot.cemetery_code
        )
        dedup_new = deduplicate_inscriptions(plot.inscriptions)
        persons_seen_in_batch += len(dedup_new)
        old_plot = existing_plots.get(gid)

        if old_plot is None:
            inserted_count += 1
            has_tomb = 1 if (plot.has_tombstone or dedup_new) else 0
            plots_to_insert.append(
                (
                    gid,
                    cid,
                    plot.place_number,
                    plot.plot_section,
                    plot.grave_type,
                    has_tomb,
                    len(dedup_new),
                    plot.lon,
                    plot.lat,
                    plot.area,
                    source_date,
                )
            )
            for line in dedup_new:
                persons_to_insert.append(_person_tuple(gid, line))
            if plot.ring is not None:
                rings_to_upsert.append((gid, plot.ring))
        else:
            old_date: str | None = old_plot["source_date"]
            stored_lines = existing_lines_by_gid.get(gid, [])
            # Строки, импортированные старыми версиями, проходят текущую очистку
            # (невидимые символы, пробелы, латинские двойники, регистр ФИО), а их
            # поисковая форма — текущую свёртку (дореформенная орфография). Свёртка
            # только дополняет прежнюю, поэтому для неизменившейся строки достаточно
            # проверить, меняет ли normalize_text сохранённую форму. Строки со «*» старые
            # версии делили на слова иначе («Карт*ва» — два слова, «А***Алексеевна» —
            # одно), поэтому такие строки разбираются заново и сверяются все поля ФИО.
            # После очистки строки, отличавшиеся только пробелами, совпадают, поэтому
            # повторы убираются (deduplicate_inscriptions) — иначе ветки, которые
            # оставляют прежние надписи, записали бы дубли обратно.
            # Если что-то изменилось, надписи участка перезаписываются.
            old_lines = deduplicate_inscriptions(
                [cleaned for cleaned in map(clean_inscription_line, stored_lines) if cleaned]
            )
            stored_outdated = old_lines != stored_lines or any(
                normalize_text(fio) != fio
                or ("*" in raw and _parsed_fio(raw) != (fio, surname, firstname, patronymic))
                for raw, fio, surname, firstname, patronymic in existing_fio_by_gid.get(gid, [])
            )

            new_is_newer = source_date is not None and (
                old_date is None or source_date > old_date
            )
            new_is_older = old_date is not None and (
                source_date is None or source_date < old_date
            )

            if new_is_older:
                # Новый источник старше (или без даты при наличии датированной записи в БД):
                # дополняет только пустые (NULL) поля и не перезаписывает надписи
                merged_cid = old_plot["cemetery_id"]
                merged_place = (
                    old_plot["place_number"]
                    if old_plot["place_number"] is not None
                    else plot.place_number
                )
                merged_sec = (
                    old_plot["plot_section"]
                    if old_plot["plot_section"] is not None
                    else plot.plot_section
                )
                merged_gtype = old_plot["grave_type"] or plot.grave_type
                merged_lon = (
                    old_plot["lon"] if old_plot["lon"] is not None else plot.lon
                )
                merged_lat = (
                    old_plot["lat"] if old_plot["lat"] is not None else plot.lat
                )
                merged_area = (
                    old_plot["area"] if old_plot["area"] is not None else plot.area
                )
                merged_ring = (
                    old_plot["ring"] if old_plot["ring"] is not None else plot.ring
                )
                merged_date = old_date
            else:
                # Новый источник свежее или равной даты актуальности:
                # его непустые атрибуты имеют приоритет
                merged_cid = (
                    cid
                    if plot.cemetery_name != "Неизвестное"
                    else old_plot["cemetery_id"]
                )
                merged_place = (
                    plot.place_number
                    if plot.place_number is not None
                    else old_plot["place_number"]
                )
                merged_sec = (
                    plot.plot_section
                    if plot.plot_section is not None
                    else old_plot["plot_section"]
                )
                merged_gtype = plot.grave_type or old_plot["grave_type"]
                merged_lon = plot.lon if plot.lon is not None else old_plot["lon"]
                merged_lat = plot.lat if plot.lat is not None else old_plot["lat"]
                merged_area = plot.area if plot.area is not None else old_plot["area"]
                merged_ring = plot.ring if plot.ring is not None else old_plot["ring"]
                merged_date = source_date if new_is_newer else (source_date or old_date)

            # Итоговые надписи участка. Перезапись нужна, если они отличаются от
            # сохранённых хоть одним символом (в том числе исправленной буквой) или
            # поисковые поля сохранённых строк устарели (stored_outdated).
            if new_is_newer:
                final_lines = dedup_new or old_lines
            elif new_is_older:
                final_lines = old_lines or dedup_new
            elif not dedup_new or not old_lines:
                final_lines = dedup_new or old_lines
            elif _norm_inscription_list(old_lines) == _norm_inscription_list(dedup_new):
                # Та же выгрузка или другой файл с той же датой: при совпадающих
                # надписях остаются сохранённые, кроме записанных старой версией —
                # их заменяют строки, очищенные по текущим правилам
                final_lines = dedup_new if stored_outdated else old_lines
            else:
                final_lines = deduplicate_inscriptions(old_lines + dedup_new)
            need_replace_persons = stored_outdated or final_lines != stored_lines

            has_tomb = (
                1
                if (plot.has_tombstone or old_plot["has_tombstone"] or final_lines)
                else 0
            )
            plot_changed = (
                merged_cid != old_plot["cemetery_id"]
                or merged_place != old_plot["place_number"]
                or merged_sec != old_plot["plot_section"]
                or merged_gtype != old_plot["grave_type"]
                or has_tomb != old_plot["has_tombstone"]
                or len(final_lines) != old_plot["person_count"]
                or merged_lon != old_plot["lon"]
                or merged_lat != old_plot["lat"]
                or merged_area != old_plot["area"]
                or merged_date != old_plot["source_date"]
            )
            ring_changed = merged_ring != old_plot["ring"]
            if ring_changed and merged_ring is not None:
                rings_to_upsert.append((gid, merged_ring))
            if plot_changed or need_replace_persons or ring_changed:
                updated_count += 1
                if plot_changed:
                    plots_to_upsert.append(
                        (
                            gid,
                            merged_cid,
                            merged_place,
                            merged_sec,
                            merged_gtype,
                            has_tomb,
                            len(final_lines),
                            merged_lon,
                            merged_lat,
                            merged_area,
                            merged_date,
                        )
                    )
                if need_replace_persons:
                    gids_to_clear_persons.append((gid,))
                    for line in final_lines:
                        persons_to_insert.append(_person_tuple(gid, line))

    if plots_to_insert:
        conn.executemany(
            """
            INSERT INTO plots (
                global_id, cemetery_id, place_number, plot_section,
                grave_type, has_tombstone, person_count, lon, lat, area, source_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            plots_to_insert,
        )

    if plots_to_upsert:
        conn.executemany(
            """
            INSERT INTO plots (
                global_id, cemetery_id, place_number, plot_section,
                grave_type, has_tombstone, person_count, lon, lat, area, source_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(global_id) DO UPDATE SET
                cemetery_id = excluded.cemetery_id,
                place_number = excluded.place_number,
                plot_section = excluded.plot_section,
                grave_type = excluded.grave_type,
                has_tombstone = excluded.has_tombstone,
                person_count = excluded.person_count,
                lon = excluded.lon,
                lat = excluded.lat,
                area = excluded.area,
                source_date = excluded.source_date
            """,
            plots_to_upsert,
        )

    if rings_to_upsert:
        conn.executemany(
            """
            INSERT INTO plot_geometry (global_id, ring) VALUES (?, ?)
            ON CONFLICT(global_id) DO UPDATE SET ring = excluded.ring
            """,
            rings_to_upsert,
        )

    if gids_to_clear_persons:
        conn.executemany(
            "DELETE FROM persons WHERE global_id = ?", gids_to_clear_persons
        )

    if persons_to_insert:
        conn.executemany(
            """
            INSERT INTO persons (
                global_id, raw_line, surname, firstname, patronymic, fio_norm,
                birth_year, birth_date_raw, death_year, death_date_raw,
                single_date_year, single_date_raw
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            persons_to_insert,
        )

    return inserted_count, updated_count, len(persons_to_insert), persons_seen_in_batch


def import_file(
    file_path: str | Path,
    db_path: str | Path,
    source_date: str | None = None,
    file_sha256: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_token: ImportCancelToken | None = None,
) -> ImportStats:
    """Выполняет потоковый импорт файла выгрузки в базу данных SQLite с перестроением FTS5.

    Весь импорт (данные, FTS-индексы, запись в import_history) выполняется одной
    транзакцией: при ошибке или отмене база остаётся ровно такой, какой была до импорта.

    Оптимизировано для компьютеров с малым объёмом RAM: читает файл построчно/потоково,
    сбрасывает транзакции небольшими порциями и уступает GIL для плавной работы интерфейса.

    Args:
        file_path: Путь к импортируемому файлу (.xlsx, .json, .csv, .xml).
        db_path: Путь к файлу базы данных SQLite.
        source_date: Явная дата актуальности ('YYYY-MM-DD') или None (определить автоматически).
        file_sha256: Предвычисленный SHA-256 файла (если уже известен).
        progress_cb: Необязательный колбэк для отправки состояния прогресса.
        cancel_token: Необязательный признак отмены (ImportCancelToken.cancel из другого потока).

    Returns:
        Статистика выполненного импорта (ImportStats).

    Raises:
        ImportCancelledError: Импорт остановлен пользователем; изменения откатаны.
    """
    t0 = time.perf_counter()
    src_path = Path(file_path)
    validate_source_file(src_path)
    file_stat = src_path.stat()
    file_size = file_stat.st_size
    file_identity = _file_identity(file_stat)
    effective_date = (
        source_date
        if (source_date and _is_valid_source_date(source_date))
        else detect_source_date(src_path)
    )

    plots_seen = 0
    persons_seen = 0
    plots_inserted = 0
    plots_updated = 0
    persons_inserted = 0

    def _notify_progress(phase: str, **extra: Any) -> None:
        if progress_cb is not None:
            progress_cb(
                {
                    "phase": phase,
                    "file_name": src_path.name,
                    "source_date": effective_date,
                    "plots_seen": plots_seen,
                    "persons_seen": persons_seen,
                    "plots_inserted": plots_inserted,
                    "plots_updated": plots_updated,
                    "persons_inserted": persons_inserted,
                    "elapsed_sec": time.perf_counter() - t0,
                    **extra,
                }
            )

    _notify_progress("hashing", elapsed_sec=0.0)

    sha256_hex = file_sha256 or compute_file_sha256(src_path, cancel_token)
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    logger.info(
        "Начало импорта файла %s (дата данных: %s, sha256: %s...) в БД %s",
        src_path.name,
        effective_date or "не указана",
        sha256_hex[:12],
        db_path,
    )

    with open_import_db(db_path) as conn, _cancellable(conn, cancel_token):
        initial_plots = int(conn.execute("SELECT COUNT(*) FROM plots").fetchone()[0])
        check_existing = initial_plots > 0

        cemetery_cache: dict[str, tuple[int, str | None]] = {}
        for row in conn.execute("SELECT id, name, code FROM cemeteries"):
            cemetery_cache[row[1]] = (int(row[0]), row[2])

        seen_in_this_file: set[int] = set()
        batch: list[PlotRecord] = []

        _notify_progress("reading")

        for plot in iter_plots_from_file(src_path):
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            plots_seen += 1
            if plot.global_id in seen_in_this_file:
                check_existing = True
            else:
                seen_in_this_file.add(plot.global_id)

            batch.append(plot)
            if len(batch) >= BATCH_SIZE:
                ins, upd, p_ins, p_seen = _flush_batch(
                    conn, batch, cemetery_cache, check_existing, effective_date
                )
                plots_inserted += ins
                plots_updated += upd
                persons_inserted += p_ins
                persons_seen += p_seen
                batch.clear()

                elapsed = time.perf_counter() - t0
                _notify_progress("reading", elapsed_sec=elapsed)

                if plots_seen % 50000 == 0:
                    logger.info(
                        "Обработано участков: %d (захоронений: %d, новых уч.: %d, обновлено: %d, %.1f уч/с)",
                        plots_seen,
                        persons_seen,
                        plots_inserted,
                        plots_updated,
                        plots_seen / max(elapsed, 0.001),
                    )
                if progress_cb is not None:
                    time.sleep(0)

        if batch:
            ins, upd, p_ins, p_seen = _flush_batch(
                conn, batch, cemetery_cache, check_existing, effective_date
            )
            plots_inserted += ins
            plots_updated += upd
            persons_inserted += p_ins
            persons_seen += p_seen
            batch.clear()

        if plots_seen == 0:
            raise DataValidationError(
                f"В файле «{src_path.name}» не найдено ни одной записи о захоронениях "
                f"(проверьте, что файл является выгрузкой набора данных data.mos.ru/opendata/64023)."
            )

        # Без commit: данные, индексы и история фиксируются одной транзакцией в конце,
        # чтобы остановка на любом этапе полностью откатывала импорт.
        _notify_progress("indexing")
        logger.info(
            "Перестроение полнотекстовых индексов FTS5 (unicode61 + trigram)..."
        )

        def _on_index_step(step: int, total: int, label: str) -> None:
            logger.info("Индексация, шаг %d из %d: %s", step, total, label)
            _notify_progress(
                "indexing", index_step=step, index_steps=total, index_label=label
            )
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()

        rebuild_fts_indexes(conn, on_step=_on_index_step)

        if _file_identity(src_path.stat()) != file_identity:
            raise OSError(f"Файл «{src_path.name}» изменился во время импорта.")
        imported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute(
            """
            INSERT INTO import_history (
                sha256, file_name, file_size, file_identity, source_date,
                plots_seen, persons_seen, plots_inserted, plots_updated, persons_inserted, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                file_name = excluded.file_name,
                file_size = excluded.file_size,
                file_identity = excluded.file_identity,
                source_date = COALESCE(excluded.source_date, import_history.source_date),
                plots_seen = excluded.plots_seen,
                persons_seen = excluded.persons_seen,
                plots_inserted = excluded.plots_inserted,
                plots_updated = excluded.plots_updated,
                persons_inserted = excluded.persons_inserted,
                imported_at = excluded.imported_at
            """,
            (
                sha256_hex,
                src_path.name,
                file_size,
                file_identity,
                effective_date,
                plots_seen,
                persons_seen,
                plots_inserted,
                plots_updated,
                persons_inserted,
                imported_at,
            ),
        )

        total_plots = int(conn.execute("SELECT COUNT(*) FROM plots").fetchone()[0])
        total_persons = int(conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0])

        # Последняя точка, где остановка ещё возможна; после commit импорт считается завершённым.
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        conn.commit()

    elapsed_sec = time.perf_counter() - t0
    _notify_progress(
        "done",
        total_plots_in_db=total_plots,
        total_persons_in_db=total_persons,
        elapsed_sec=elapsed_sec,
    )
    logger.info(
        "Импорт завершён за %.2f с. Всего в БД: %d участков, %d надписей.",
        elapsed_sec,
        total_plots,
        total_persons,
    )
    return ImportStats(
        file_path=str(src_path),
        plots_seen=plots_seen,
        plots_inserted=plots_inserted,
        plots_updated=plots_updated,
        persons_inserted=persons_inserted,
        total_plots_in_db=total_plots,
        total_persons_in_db=total_persons,
        elapsed_sec=elapsed_sec,
        source_date=effective_date,
        sha256=sha256_hex,
        persons_seen=persons_seen,
    )


@functools.lru_cache(maxsize=64)
def _compute_cached_sha256(path_str: str, identity: str) -> str:
    """Вычисляет SHA-256 файла с мемоизацией по пути и атрибутам файла."""
    del identity
    return compute_file_sha256(path_str)


def _get_cached_sha256(file_path: Path, stat: os.stat_result | None = None) -> str:
    """Возвращает SHA-256 файла с кэшированием по пути и атрибутам файла.

    Args:
        file_path: Путь к файлу.
        stat: Предварительно полученный результат stat() или None.

    Returns:
        Шестнадцатеричная строка SHA-256 дайджеста.
    """
    st = stat if stat is not None else file_path.stat()
    return _compute_cached_sha256(str(file_path.resolve()), _file_identity(st))


def list_input_sources(
    input_dir: str | Path,
    db_path: str | Path,
) -> dict[str, Any]:
    """Возвращает список файлов-источников в папке input/ и историю импортов из БД.

    Args:
        input_dir: Путь к папке с исходными файлами (input/).
        db_path: Путь к файлу базы данных SQLite.

    Returns:
        Словарь со списком файлов в input/ ('files') и историей импортов ('history').
    """
    in_path = Path(input_dir)
    in_path.mkdir(parents=True, exist_ok=True)
    ensure_db_initialized(db_path)

    history_rows: list[dict[str, Any]] = []
    history_by_sha: dict[str, dict[str, Any]] = {}
    history_by_identity: dict[str, dict[str, Any]] = {}
    sizes: set[int] = set()

    with open_search_db(db_path) as conn:
        fields = {r[1] for r in conn.execute("PRAGMA table_info(import_history)")}
        identity = "file_identity" if "file_identity" in fields else "NULL AS file_identity"
        for r in conn.execute(f"""
            SELECT
                sha256, file_name, file_size, {identity}, source_date,
                plots_seen, persons_seen, plots_inserted, plots_updated, persons_inserted, imported_at
            FROM import_history
            ORDER BY imported_at DESC
            """):
            item = {
                "sha256": r["sha256"],
                "file_name": r["file_name"],
                "file_size": int(r["file_size"]),
                "source_date": r["source_date"],
                "plots_seen": int(r["plots_seen"]),
                "persons_seen": int(r["persons_seen"]),
                "plots_inserted": int(r["plots_inserted"]),
                "plots_updated": int(r["plots_updated"]),
                "persons_inserted": int(r["persons_inserted"]),
                "imported_at": r["imported_at"],
            }
            history_rows.append(item)
            history_by_sha[r["sha256"]] = item
            sizes.add(item["file_size"])
            if r["file_identity"]:
                history_by_identity[r["file_identity"]] = item

    files_info: list[dict[str, Any]] = []
    for p in sorted(in_path.iterdir()):
        if p.name.startswith(".") or p.suffix.lower() not in SUPPORTED_SOURCE_EXTS:
            continue
        try:
            if not p.is_file():
                continue
            st = p.stat()
            detected_date = detect_source_date(p)
            identity = _file_identity(st)
            hist = history_by_identity.get(identity)
            if hist is None and st.st_size in sizes:
                hist = history_by_sha.get(_get_cached_sha256(p, st))
            if identity != _file_identity(p.stat()):
                continue
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        files_info.append(
            {
                "file_name": p.name,
                "file_size": st.st_size,
                "source_date": (
                    hist["source_date"]
                    if hist and hist["source_date"]
                    else detected_date
                ),
                "detected_date": detected_date,
                "imported": hist is not None,
                "sha256": hist["sha256"] if hist else None,
                "imported_at": hist["imported_at"] if hist else None,
                "plots_seen": hist["plots_seen"] if hist else None,
                "persons_seen": hist["persons_seen"] if hist else None,
            }
        )

    return {
        "input_dir": str(in_path.resolve()),
        "files": files_info,
        "history": history_rows,
    }


AUTO_ZIP_DATE_TIME = (2020, 1, 1, 0, 0, 0)
"""Метка времени внутри .zip, которые программа создаёт сама при загрузке через браузер."""

_DATA_EXTENSIONS = (".json", ".csv", ".xml", ".xlsx")
"""Расширения выгрузок, которые в имени файла могут стоять перед «.zip»."""


def _unique_input_path(in_path: Path, name: str) -> Path:
    """Возвращает свободный путь в input/: при занятом имени добавляет _1, _2, … перед расширениями.

    Вставка идёт перед цепочкой расширений («dump.xml.zip» → «dump_1.xml.zip»). В цепочку
    входит последнее расширение и предыдущее, только если это формат выгрузки
    (.json/.csv/.xml/.xlsx): точки в датах («Выгрузка ДД.ММ.ГГГГ.xlsx») — часть имени.

    Args:
        in_path: Папка input/.
        name: Желаемое имя файла.

    Returns:
        Путь к ещё не существующему файлу.
    """
    dest = in_path / name
    if not os.path.lexists(dest):
        return dest
    parts = Path(name).suffixes
    chain = parts[-2:] if len(parts) > 1 and parts[-2].lower() in _DATA_EXTENSIONS else parts[-1:]
    suffixes = "".join(chain)
    stem = name[: len(name) - len(suffixes)] if suffixes else name
    idx = 1
    while os.path.lexists(dest):
        dest = in_path / f"{stem}_{idx}{suffixes}"
        idx += 1
    return dest


def migrate_auto_zip_names(input_dir: str | Path, db_path: str | Path | None) -> list[tuple[str, str]]:
    """Переименовывает архивы, созданные старыми версиями при загрузке: «X.zip» → «X.xml.zip».

    Версии 0.2.2 и более ранние при загрузке несжатой выгрузки заменяли расширение
    («data.xml» → «data.zip»), теперь — дописывает «.zip» («data.xml.zip»). Свой архив
    узнаётся по признакам, которые программа ставила сама: ровно один файл внутри,
    его имя — имя архива с расширением .json/.csv/.xml, метка времени AUTO_ZIP_DATE_TIME.
    При занятом имени старые версии добавляли номер («data_1.zip» с «data.xml» внутри);
    такие архивы получают «data_1.xml.zip».
    Содержимое не меняется (SHA-256 прежний), поэтому история импорта остаётся
    привязанной к файлу; имя в import_history обновляется для единообразия.
    Если файл с новым именем уже есть, архив не трогается.

    Args:
        input_dir: Папка input/.
        db_path: Путь к базе (или None — историю не обновлять).

    Returns:
        Список переименований (старое имя, новое имя).
    """
    in_path = Path(input_dir)
    if not in_path.is_dir():
        return []
    renamed: list[tuple[str, str]] = []
    for p in sorted(in_path.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() != ".zip":
            continue
        if len(p.suffixes) > 1 and p.suffixes[-2].lower() in (".json", ".csv", ".xml"):
            continue
        try:
            with zipfile.ZipFile(p, "r") as zf:
                infos = zf.infolist()
        except (zipfile.BadZipFile, OSError):
            continue
        if len(infos) != 1:
            continue
        info = infos[0]
        inner = Path(info.filename)
        if (
            info.date_time != AUTO_ZIP_DATE_TIME
            or info.filename != inner.name
            or inner.suffix.lower() not in (".json", ".csv", ".xml")
            or not (
                p.stem == inner.stem
                or re.fullmatch(rf"{re.escape(inner.stem)}_\d+", p.stem)
            )
        ):
            continue
        new_path = in_path / f"{p.stem}{inner.suffix}.zip"
        if new_path.exists():
            logger.warning(
                "Архив %s не переименован в %s: файл с таким именем уже есть.",
                p.name,
                new_path.name,
            )
            continue
        try:
            p.rename(new_path)
        except OSError as exc:
            logger.warning("Не удалось переименовать %s в %s: %s", p.name, new_path.name, exc)
            continue
        logger.info("Архив выгрузки переименован: %s → %s", p.name, new_path.name)
        renamed.append((p.name, new_path.name))

    if renamed and db_path is not None and Path(db_path).is_file():
        try:
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            try:
                has_history = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'import_history'"
                ).fetchone()
                if has_history:
                    conn.executemany(
                        "UPDATE import_history SET file_name = ? WHERE file_name = ?",
                        [(new, old) for old, new in renamed],
                    )
                    conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("Не удалось обновить имена файлов в истории импорта: %s", exc)
    return renamed


def _compress_file_to_deterministic_zip(
    src_path: Path,
    arcname: str,
    dst_zip: Path,
) -> tuple[str, int]:
    """Потоково сжимает файл в детерминированный ZIP-архив (фиксированная метка времени).

    Фиксированный timestamp внутри заголовка ZIP гарантирует одинаковый SHA-256
    при повторной загрузке того же исходного файла (для дедупликации в input/ и БД).

    Args:
        src_path: Путь к исходному несжатому файлу.
        arcname: Имя файла внутри архива.
        dst_zip: Путь к создаваемому .zip-файлу.

    Returns:
        Кортеж (sha256_hex, size_bytes) созданного архива.
    """
    zinfo = zipfile.ZipInfo(filename=arcname, date_time=AUTO_ZIP_DATE_TIME)
    zinfo.compress_type = zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zinfo.file_size = src_path.stat().st_size
        with src_path.open("rb") as in_f, zf.open(zinfo, "w") as out_f:
            shutil.copyfileobj(in_f, out_f, length=65536)
    return compute_file_sha256(dst_zip), dst_zip.stat().st_size


def _store_upload(source: Path, directory: Path, name: str, fallback: str) -> Path:
    while True:
        try:
            dest = _unique_input_path(directory, name)
            if os.name == "nt" and name != fallback and (
                    len(dest.name.encode("utf-16-le")) > 510 or len(str(dest.absolute()).encode("utf-16-le")) >= 520):
                name = fallback
                continue
            with dest.open("xb"):
                pass
            break
        except FileExistsError:
            continue
        except OSError as error:
            if name == fallback or (error.errno != errno.ENAMETOOLONG and getattr(error, "winerror", None) != 206):
                raise
            name = fallback
    try:
        os.replace(source, dest)
    except OSError:
        dest.unlink(missing_ok=True)
        raise
    return dest


def save_uploaded_stream_to_input(
    stream: BinaryIO,
    content_length: int,
    raw_filename: str,
    input_dir: str | Path,
    tmp_dir: str | Path,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    *,
    db_path: str | Path | None = None,
) -> tuple[Path, str, bool]:
    """Потоково сохраняет загруженный из браузера файл во временный файл и переносит в input/ без дубликатов.

    Несжатые текстовые выгрузки (.json, .csv, .xml) автоматически сжимаются в .zip
    с добавлением расширения («data.xml» → «data.xml.zip»). При нехватке места на ZIP
    сохраняется принятый оригинал. Уже сжатые файлы (.zip, .gz, .xlsx) сохраняются как есть.
    Если в папке input/ уже есть файл с таким же размером и SHA-256, временный файл
    удаляется, а функция возвращает путь к уже существующему файлу в input/.

    Args:
        stream: Входной байтовый поток HTTP-запроса.
        content_length: Ожидаемое число байт для чтения из потока.
        raw_filename: Имя файла, переданное браузером.
        input_dir: Папка назначения (input/).
        tmp_dir: Папка для временного файла (tmp/).
        progress_cb: Необязательный колбэк прогресса приёма файла.

    Returns:
        Кортеж (target_path_in_input, sha256_hex, was_duplicate).
    """
    in_path = Path(input_dir)
    t_path = Path(tmp_dir)
    in_path.mkdir(parents=True, exist_ok=True)
    t_path.mkdir(parents=True, exist_ok=True)

    original_name = Path(raw_filename).name
    safe_name = original_name.strip() or "uploaded_dataset.xlsx"
    fd, temp_name = tempfile.mkstemp(prefix=".upload_", dir=t_path)
    temp_file = Path(temp_name)
    temp_zip: Path | None = None

    hasher = hashlib.sha256()
    bytes_read = 0
    chunk_size = 65536

    try:
        with os.fdopen(fd, "wb") as out_f:
            while bytes_read < content_length:
                to_read = min(chunk_size, content_length - bytes_read)
                chunk = stream.read(to_read)
                if not chunk:
                    break
                out_f.write(chunk)
                hasher.update(chunk)
                bytes_read += len(chunk)
                if (
                    progress_cb is not None
                    and bytes_read % (2 * 1024 * 1024) < chunk_size
                ):
                    progress_cb(
                        {
                            "phase": "uploading",
                            "file_name": safe_name,
                            "bytes_received": bytes_read,
                            "bytes_total": content_length,
                        }
                    )

        if bytes_read != content_length:
            raise DataValidationError(f"Файл «{safe_name}» получен не полностью.")
        raw_sha256 = hasher.hexdigest()
        raw_size = temp_file.stat().st_size
        new_sha256 = raw_sha256

        fmt = validate_source_file(temp_file, display_name=safe_name)
        first_plot = next(
            iter_plots_from_file(temp_file, display_name=safe_name),
            None,
        )
        if first_plot is None:
            raise DataValidationError(
                f"В файле «{safe_name}» не найдено ни одной записи о захоронениях "
                f"(проверьте, что файл является выгрузкой набора данных data.mos.ru/opendata/64023)."
            )

        with temp_file.open("rb") as probe:
            magic = probe.read(4)
        is_already_archive = magic.startswith((b"\x1f\x8b", b"PK\x03\x04", b"PK\x05\x06"))

        original_format = fmt
        if magic.startswith(b"\x1f\x8b"):
            original_format += ".gz"
        elif is_already_archive:
            if fmt == "xlsx":
                with zipfile.ZipFile(temp_file) as book:
                    if not _is_xlsx_namelist(book.namelist()):
                        original_format += ".zip"
            else:
                original_format += ".zip"

        def finish(sha, existing=None):
            with open_import_db(db_path) if db_path is not None else nullcontext() as db:
                if db is not None:
                    db.execute("""
                        INSERT INTO input_origins(sha256, original_name, original_format)
                        SELECT ?, ?, ? WHERE NOT ? OR NOT EXISTS (
                            SELECT 1 FROM import_history WHERE sha256=?
                        ) ON CONFLICT(sha256) DO NOTHING
                    """, (sha, original_name if valid_original_name(original_name) else None,
                          original_format, existing is not None, sha))
                if existing is not None:
                    return existing, sha, True
                stored_format = fmt + ".zip" if was_compressed else original_format
                dest = _store_upload(file_to_store, in_path, dest_name, sha + "." + stored_format)
                return dest, sha, False

        file_to_store = temp_file
        dest_name = safe_name
        was_compressed = False
        compressible = not is_already_archive and fmt in COMPRESSIBLE_FORMATS
        if compressible:
            # Сначала проверяем, нет ли в input/ уже сжатого .zip с тем же исходным содержимым
            for existing in in_path.iterdir():
                if (
                    not existing.is_file()
                    or existing.is_symlink()
                    or existing.name.startswith(".")
                    or existing.suffix.lower() != ".zip"
                ):
                    continue
                try:
                    with zipfile.ZipFile(existing, "r") as zf:
                        member = _find_zip_dataset_member(zf)
                        if member is None:
                            continue
                        info = zf.getinfo(member)
                        if info.file_size != raw_size:
                            continue
                        inner_hasher = hashlib.sha256()
                        with zf.open(member, "r") as inner_f:
                            while buf := inner_f.read(65536):
                                inner_hasher.update(buf)
                        if inner_hasher.hexdigest() == raw_sha256:
                            existing_sha = _get_cached_sha256(existing)
                            return finish(existing_sha, existing)
                except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error):
                    continue

        for existing in in_path.iterdir():
            if not existing.is_file() or existing.is_symlink() or existing.name.startswith("."):
                continue
            if compressible and existing.suffix.lower() != "." + fmt:
                continue
            existing_st = existing.stat()
            if existing_st.st_size == raw_size and _get_cached_sha256(existing, existing_st) == raw_sha256:
                return finish(raw_sha256, existing)

        if compressible:
            if progress_cb is not None:
                progress_cb(
                    {
                        "phase": "compressing",
                        "file_name": safe_name,
                        "bytes_received": bytes_read,
                        "bytes_total": content_length,
                    }
                )
            temp_zip = temp_file.with_name(temp_file.name + ".zip")
            try:
                new_sha256, _ = _compress_file_to_deterministic_zip(temp_file, safe_name, temp_zip)
            except OSError as exc:
                if exc.errno not in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                    raise
                temp_zip.unlink(missing_ok=True)
                temp_zip = None
                if safe_name.startswith("."):
                    dest_name = raw_sha256 + "." + fmt
                elif Path(safe_name).suffix.lower() != "." + fmt:
                    dest_name = safe_name + "." + fmt
            else:
                dest_name = f"{safe_name}.zip"
                file_to_store = temp_zip
                was_compressed = True

        # Если файла с таким содержимым в input/ ещё нет — переносим в input/
        try:
            return finish(new_sha256)
        except sqlite3.OperationalError as error:
            full = (getattr(error, "sqlite_errorname", None) == "SQLITE_FULL"
                    or str(error) == "database or disk is full")
            if full and compressible and not was_compressed and temp_file.exists():
                _store_upload(temp_file, in_path, dest_name, raw_sha256 + "." + fmt)
            raise
    finally:
        temp_file.unlink(missing_ok=True)
        if temp_zip is not None:
            temp_zip.unlink(missing_ok=True)
