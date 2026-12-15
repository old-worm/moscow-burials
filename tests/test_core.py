"""Тесты парсера, потокового импорта, идемпотентного слияния, поиска FTS5 и веб-API."""

from __future__ import annotations

import base64
from contextlib import closing
import gzip
import io
import json
import logging
import math
import shutil
import sqlite3
from logging.handlers import RotatingFileHandler
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from scripts.web import _is_our_server_running, resolve_app_data_dirs
from src.db import clear_db, ensure_db_initialized, migrate_legacy_db_file
from src.diag import save_and_reveal_diagnostic_zip, setup_app_logging
from src import geometry
from src.geometry import (
    decode_ring,
    encode_ring,
    extract_plot_geometry,
)
from src.importer import (
    DataValidationError,
    ImportCancelledError,
    ImportCancelToken,
    detect_source_date,
    import_file,
    list_input_sources,
    _unique_input_path,
    migrate_auto_zip_names,
    save_uploaded_stream_to_input,
    validate_source_file,
)
from src.models import PersonFilter, SearchQuery
from src.parser import (
    build_urls,
    format_coord,
    clean_text,
    deduplicate_inscriptions,
    fix_mixed_script_words,
    fold_for_search,
    format_age,
    format_display_inscription,
    normalize_name_case,
    parse_inscription_line,
    split_star_words,
    parse_place_number,
    split_display_inscription,
    split_inscription_cell,
)
from src.search import (
    _strip_flexion,
    _tokenize_fio_query,
    get_db_meta,
    parse_date_filter_expr,
    search_plots,
)
from src import __version__
from src.web_app import create_http_server


def _set_available_version(monitor) -> None:
    monitor.available_version = "1.2.3"


_local_updates = patch("src.web_app.UpdateMonitor.start", _set_available_version)


def setUpModule() -> None:
    _local_updates.start()


def tearDownModule() -> None:
    _local_updates.stop()


class ParserEdgeCasesTest(unittest.TestCase):
    """Проверка краевых случаев и аномалий входных данных из SPEC.md."""

    def test_split_inscription_cell_semicolon(self) -> None:
        """Склеенные через ';' надписи разных людей должны разбиваться на отдельные записи."""
        self.assertEqual(
            split_inscription_cell(
                "Морозова Евгения Васильевна,04.03.1900,29.10.1977;"
                "Кочнова Анна Васильевна,04.11.1897,30.03.1993"
            ),
            [
                "Морозова Евгения Васильевна,04.03.1900,29.10.1977",
                "Кочнова Анна Васильевна,04.11.1897,30.03.1993",
            ],
        )
        self.assertEqual(
            split_inscription_cell(
                "Inscription:Пачина Н. Д.,год 1915,год 1995;"
                "Исаев Алексей Никитич 27 лет,21.09.1921;"
                "Исаев Никита Алексеевич 63 года,17.11.1924;\n\n"
                "Inscription: ;Моткова П.;;"
            ),
            [
                "Пачина Н. Д.,год 1915,год 1995",
                "Исаев Алексей Никитич 27 лет,21.09.1921",
                "Исаев Никита Алексеевич 63 года,17.11.1924",
                "Моткова П.",
            ],
        )

    def test_commas_inside_fio_right_to_left(self) -> None:
        """Запятые внутри ФИО, инициалов и скобок не должны ломать разбор дат."""
        p1 = parse_inscription_line("Ларькина С.М,,год 1919,год 1998")
        self.assertEqual(p1.surname, "ларькина")
        self.assertEqual(p1.firstname, "с")
        self.assertEqual(p1.patronymic, "м")
        self.assertEqual(p1.birth_year, 1919)
        self.assertEqual(p1.death_year, 1998)

        p2 = parse_inscription_line("Попов И,А.,год 1931,год 1987")
        self.assertEqual(p2.surname, "попов")
        self.assertEqual(p2.firstname, "и")
        self.assertEqual(p2.patronymic, "а")
        self.assertEqual(p2.birth_year, 1931)
        self.assertEqual(p2.death_year, 1987)

        p3 = parse_inscription_line("Чернов Т. Т.(Сергей, сын),30.09.1931,17.03.1992")
        self.assertEqual(p3.surname, "чернов")
        self.assertIn("сергей", p3.fio_norm)
        self.assertEqual(p3.birth_date_raw, "30.09.1931")
        self.assertEqual(p3.death_date_raw, "17.03.1992")

        p4 = parse_inscription_line("Участок по разрешению ДТиУ №РД/002/3,2,2/0002")
        self.assertIsNone(p4.birth_year)
        self.assertIsNone(p4.death_year)
        self.assertIsNone(p4.single_date_year)
        self.assertIn("3,2,2", p4.fio_norm)

    def test_multi_token_and_damaged_dates(self) -> None:
        """Разбор двухтокенных дат, пустых ФИО и повреждённых годов ('год **28')."""
        p1 = parse_inscription_line(
            "Иванов Пётр Сидорович,месяц 07,год 1896,месяц 05,год 1970"
        )
        self.assertEqual(p1.firstname, "петр")
        self.assertEqual(p1.birth_date_raw, "месяц 07,год 1896")
        self.assertEqual(p1.birth_year, 1896)
        self.assertEqual(p1.death_date_raw, "месяц 05,год 1970")
        self.assertEqual(p1.death_year, 1970)

        p2 = parse_inscription_line(",день 16,месяц 08,12.11.2018")
        self.assertEqual(p2.fio_norm, "")
        self.assertIsNone(p2.surname)
        self.assertEqual(p2.birth_date_raw, "день 16,месяц 08")
        self.assertIsNone(p2.birth_year)
        self.assertEqual(p2.death_date_raw, "12.11.2018")
        self.assertEqual(p2.death_year, 2018)

        p3 = parse_inscription_line("Смирнов А.А.,год **28,год 1995")
        self.assertEqual(p3.birth_date_raw, "год **28")
        self.assertIsNone(p3.birth_year)
        self.assertEqual(p3.death_year, 1995)

        p4 = parse_inscription_line("Щукина Людмила Александровна,16.03.1954")
        self.assertIsNone(p4.birth_year)
        self.assertIsNone(p4.death_year)
        self.assertEqual(p4.single_date_year, 1954)
        self.assertEqual(p4.single_date_raw, "16.03.1954")

    def test_place_number_parsing(self) -> None:
        """Разбор 4-, 5- и 7-сегментных шифров PlaceNumber."""
        self.assertEqual(parse_place_number("ЗИ/002/3.3/1667"), ("002", "3.3"))
        self.assertEqual(parse_place_number("ЗИ/016/14/2/0105"), ("016", "14/2"))
        self.assertEqual(parse_place_number("КО/078/0002/24/3/3/13"), ("078", "0002"))

    def test_prefix_deduplication(self) -> None:
        """Префиксная регистронезависимая дедупликация надписей на одном участке."""
        raw = [
            "Щукина Людмила Александровна,16.03.1954,18.12.2015",
            "Щукина Людмила Александровна,16.03.1954",
            "ЧЕМАГИН ЮРИЙ КОНСТАНТИНОВИЧ,23.08.1940",
            "Чемагин Юрий Константинович,23.08.1940,14.05.2016",
        ]
        dedup = deduplicate_inscriptions(raw)
        self.assertEqual(
            dedup,
            [
                "Щукина Людмила Александровна,16.03.1954,18.12.2015",
                "Чемагин Юрий Константинович,23.08.1940,14.05.2016",
            ],
        )

    def test_deduplication_ignores_extra_spaces(self) -> None:
        """Строки, различающиеся только числом пробелов, — одна надпись; остаётся без лишних пробелов."""
        raw = [
            "Кокорин(а) А  В,год 1928",
            "Кокорин(а) А В,год 1928",
            "Денисов(а) Н  Н",
            "Денисов(а) Н Н,год 1942",
            "ГИДУЛЯНОВ А  А",
            "Гидулянов А  А",
        ]
        self.assertEqual(
            deduplicate_inscriptions(raw),
            ["Кокорин(а) А В,год 1928", "Денисов(а) Н Н,год 1942", "Гидулянов А  А"],
        )


    def test_normalize_name_case(self) -> None:
        """Регистр ФИО: КАПСОМ и явные опечатки исправляются, служебные записи не трогаются."""
        cases = {
            # строки целиком КАПСОМ
            "ИВАНОВА ЕВГЕНИЯ ПЕТРОВНА,29.11.1927": "Иванова Евгения Петровна,29.11.1927",
            "ТЕР-АКОПОВ АРАМ,год 1920,год 1990": "Тер-Акопов Арам,год 1920,год 1990",
            "КОВАЛЕВСКАЯ (БЕРЕЗИНА) ЛЮБОВЬ": "Ковалевская (Березина) Любовь",
            "АХМЕДОВ МАМЕД АБДУЛЛА ОГЛЫ": "Ахмедов Мамед Абдулла оглы",
            "ЯНБУХТИН АЛИМ ХАФИЗ-ОГЛЫ": "Янбухтин Алим Хафиз-оглы",
            "АВИД-ОГЛЫ БОГОС": "Авид-оглы Богос",
            "ЛЕСНИЧЕВСКИЙ С. А.,08.03.1909": "Лесничевский С. А.,08.03.1909",
            "ГОРДЕЕВ ПМ": "Гордеев ПМ",
            "МАЧ**КОВА ЕЛЕНА": "Мач**кова Елена",
            "МИРОНОВА *А И": "Миронова *А И",
            "CAROLINE LOUISE SCHLICHT": "Caroline Louise Schlicht",
            "РОМАНОВ НИКОЛАЙ II": "Романов Николай II",
            # частичные случаи в обычных строках
            "Лавров Сергей михайлович,год 1907,год 1990": "Лавров Сергей Михайлович,год 1907,год 1990",
            "Филюшкин николай Иванович": "Филюшкин Николай Иванович",
            "Ефремов ОЛЕГ,год 1927,год 2000": "Ефремов Олег,год 1927,год 2000",
            "Копачинский Сергей ЕВгеньевич": "Копачинский Сергей Евгеньевич",
            # не меняются
            "Данные не читаются": "Данные не читаются",
            "Участок семейного (родового) захоронения": "Участок семейного (родового) захоронения",
            "Участок по разрешению ДТиУ": "Участок по разрешению ДТиУ",
            "Договор № А-СП/073/45C 1 2/0013-948": "Договор № А-СП/073/45C 1 2/0013-948",
            "Яхина Рахимя Искак кызы,год 1920,год 1993": "Яхина Рахимя Искак кызы,год 1920,год 1993",
            "Гордеев ПМ,год 1923,год 1945": "Гордеев ПМ,год 1923,год 1945",
            "Бонч-Бруевич Мария": "Бонч-Бруевич Мария",
            "Есенин Сергей Александрович,год 1895,год 1925": "Есенин Сергей Александрович,год 1895,год 1925",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_name_case(raw), expected)

        # Разбор ячейки нормализует регистр, поисковые поля не меняются
        self.assertEqual(
            split_inscription_cell("Inscription:ЩУКИНА ЛЮДМИЛА,16.03.1954\n\n"),
            ["Щукина Людмила,16.03.1954"],
        )
        self.assertEqual(
            parse_inscription_line("ЩУКИНА ЛЮДМИЛА,16.03.1954").fio_norm,
            parse_inscription_line("Щукина Людмила,16.03.1954").fio_norm,
        )


    def test_format_age(self) -> None:
        """Возраст: точный при полных датах, диапазон при неполных, пусто при неразборчивых."""
        cases = [
            ("16.03.1954", "18.12.2015", "61 год"),
            ("19.03.1809", "21.02.1852", "42 года"),
            ("21.06.1894", "15.07.1939", "45 лет"),
            ("год 1895", "год 1925", "≈ 29–30 лет"),
            ("месяц 05,год 1900", "20.05.1950", "≈ 49–50 лет"),
            ("день 21,год 1945", "год 1970", "≈ 24–25 лет"),
            ("01.02.2000", "10.05.2000", "меньше года"),
            ("год 2000", "год 2001", "≈ год"),
            ("год 19**", "год 1970", ""),
            ("год 1970", "год 1960", ""),
            ("год 1800", "год 1990", ""),
            ("31.02.1900", "год 1950", ""),
            (None, "год 1900", ""),
        ]
        for birth, death, expected in cases:
            with self.subTest(birth=birth, death=death):
                self.assertEqual(format_age(birth, death), expected)


class ImportMergeAndSearchTest(unittest.TestCase):
    """Интеграционная проверка слияния источников, правил поиска и веб-сервера."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "test_burials.db"

        self.csv_path = self.root / "dump.csv"
        self.csv_path.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id\n"
            "Номер места;Тип;Наличие;Надпись;Кладбище;global_id\n"
            '"ЗИ/002/3.3/1667";"урной в землю";"да";'
            '"Inscription:Щукина Людмила Александровна,16.03.1954,18.12.2015\n\n'
            'Inscription:Щукина Людмила Александровна,16.03.1954\n\n";"Алексеевское";"2606331479"\n'
            '"ЗИ/002/3.2/1219";"урной в землю";"да";'
            '"Inscription:Введенский Михаил Николаевич,27.11.1924,28.12.2022\n\n'
            'Inscription:Введенский Евгений михайлович,26.09.1950,16.08.2016\n\n";"Алексеевское";"2606331495"\n'
            '"ЗИ/002/3.6/2000";"урной в землю";"да";'
            '"Inscription:Кузмиченков Алексей Васильевич,18.10.1923,04.11.2016\n\n'
            'Inscription:Кузьмиченков Алексей Васильевич,18.10.1923\n\n";"Алексеевское";"2606332552"\n'
            '"ЗИ/002/1.1/0001";"гробом в землю";"да";'
            '"Inscription:Красновский Евгений Яковлевич,год 1910,год 1980\n\n";"Алексеевское";"2606339001"\n'
            '"ЗИ/002/1.1/0002";"гробом в землю";"да";'
            '"Inscription:Красновский Е Я,год 1920,год 1990\n\n";"Алексеевское";"2606339002"\n'
            '"ЗИ/002/1.1/0003";"гробом в землю";"да";'
            '"Inscription:Красновская Е. И.,год 1915,год 1995\n\n";"Алексеевское";"2606339003"\n'
            '"ЗИ/002/1.1/0004";"гробом в землю";"да";'
            '"Inscription:Иванов Иван Иванович,год 1900,год 1970\n\n";"Алексеевское";"2606339004"\n'
            '"ЗИ/002/1.1/0005";"гробом в землю";"да";'
            '"Inscription:Петров Ивана Сергеевич,год 1905,год 1975\n\n";"Алексеевское";"2606339005"\n'
            '"ЗИ/002/1.1/0006";"гробом в землю";"да";'
            '"Inscription:Соколов-Микитов Сергей Петрович,год 1892,год 1965\n\n";"Алексеевское";"2606339006"\n',
            encoding="utf-8-sig",
        )

        self.json_path = self.root / "dump.json"
        self.json_path.write_text(
            "[\n"
            + json.dumps(
                {
                    "global_id": 2606331479,
                    "Cemetery": "Алексеевское",
                    "GraveType": "урной в землю",
                    "HasTombstone": "да",
                    "Inscription": [
                        {
                            "Inscription": "Щукина Людмила Александровна,16.03.1954,18.12.2015"
                        }
                    ],
                    "geoData": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [37.646255936, 55.817816769],
                                [37.646258643, 55.817824005],
                                [37.64627797, 55.817821853],
                                [37.646275566, 55.817814509],
                                [37.646255936, 55.817816769],
                            ]
                        ],
                    },
                },
                ensure_ascii=False,
            )
            + "\n,\n"
            + json.dumps(
                {
                    "global_id": 2635555555,
                    "Number": 2,
                    "Cells": {
                        "global_id": 2635555555,
                        "Cemetery": "Ваганьковское",
                        "GraveType": "гробом в землю",
                        "HasTombstone": "да",
                        "Inscription": [
                            {
                                "Inscription": "Соколова Галина Васильевна,03.03.1917,27.11.2002"
                            }
                        ],
                        "geodata_center": {
                            "type": "Point",
                            "coordinates": [37.549281, 55.769894],
                        },
                    },
                },
                ensure_ascii=False,
            )
            + "\n]\n",
            encoding="utf-8",
        )

        import_file(self.csv_path, self.db_path)
        import_file(self.json_path, self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_idempotent_upsert_merge(self) -> None:
        """Слияние табличной выгрузки и JSON-выгрузки data.mos.ru сохраняет и шифр, и координаты."""
        resp = search_plots(self.db_path, SearchQuery(global_id=2606331479))
        self.assertEqual(len(resp.results), 1)
        plot = resp.results[0]
        self.assertEqual(plot.place_number, "ЗИ/002/3.3/1667")
        self.assertEqual(plot.plot_section, "3.3")
        # Центр хранится без округления; ссылки ниже — с 6 знаками
        self.assertAlmostEqual(plot.lon, 37.646267, delta=5e-7)
        self.assertAlmostEqual(plot.lat, 55.817819, delta=5e-7)
        self.assertNotEqual(plot.lon, round(plot.lon, 6))
        self.assertEqual(plot.area, 1.03)
        self.assertEqual(
            plot.ya_url,
            "https://yandex.ru/maps/?ll=37.646267%2C55.817819&lang=ru&mode=search&text=55.817819%2C37.646267&z=17",
        )
        self.assertEqual(
            plot.google_url,
            "https://www.google.com/maps?q=55.817819,37.646267&ll=55.817819,37.646267&z=18",
        )
        self.assertEqual(
            plot.osm_url,
            "https://www.openstreetmap.org/?mlat=55.817819&mlon=37.646267#map=19/55.817819/37.646267",
        )
        self.assertEqual(
            plot.nakarte_url,
            "https://nakarte.me/#m=18/55.817819/37.646267&l=I&r=55.817819/37.646267/55.817819°%2037.646267°",
        )
        self.assertFalse(hasattr(plot, "dmr_url"))
        self.assertEqual(
            build_urls(2606331479, 37.646267, 55.817819),
            (
                "https://yandex.ru/maps/?ll=37.646267%2C55.817819&lang=ru&mode=search&text=55.817819%2C37.646267&z=17",
                "https://www.google.com/maps?q=55.817819,37.646267&ll=55.817819,37.646267&z=18",
            ),
        )
        self.assertEqual(build_urls(2606331479, None, None), (None, None))
        self.assertEqual(len(plot.persons), 1)
        self.assertEqual(plot.persons[0].fio_display, "Щукина Людмила Александровна")
        self.assertEqual(plot.persons[0].dates_display, "16.03.1954 – 18.12.2015")

        stats = import_file(self.csv_path, self.db_path)
        self.assertEqual(stats.total_plots_in_db, 10)

    def test_reimport_normalizes_name_case_of_stored_lines(self) -> None:
        """Повторный импорт исправляет регистр надписей, сохранённых до нормализации."""
        import_file(self.csv_path, self.db_path)

        def stored(gid: int) -> list[str]:
            with closing(sqlite3.connect(self.db_path)) as conn:
                rows = conn.execute(
                    "SELECT raw_line FROM persons WHERE global_id = ? ORDER BY id", (gid,)
                ).fetchall()
            return [r[0] for r in rows]

        # Строчное отчество во входном файле исправлено уже при первом импорте
        self.assertIn(
            "Введенский Евгений Михайлович,26.09.1950,16.08.2016", stored(2606331495)
        )

        # Имитация базы старой версии: надпись хранится КАПСОМ
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "UPDATE persons SET raw_line = ? WHERE global_id = ?",
                ("ЩУКИНА ЛЮДМИЛА АЛЕКСАНДРОВНА,16.03.1954,18.12.2015", 2606331479),
            )
        import_file(self.csv_path, self.db_path)
        self.assertEqual(
            stored(2606331479), ["Щукина Людмила Александровна,16.03.1954,18.12.2015"]
        )
        r = search_plots(
            self.db_path, SearchQuery(person1=PersonFilter(fio="Щукина Людмила"))
        )
        self.assertEqual(r.total_plots, 1)

    def test_fio_syntax_endings_quotes_initials_and_operators(self) -> None:
        """Полная проверка синтаксиса запроса ФИО."""
        # 1. По запросу 'Красновский' находятся и 'Красновский', и 'Красновская'
        r_all_kras = search_plots(
            self.db_path, SearchQuery(person1=PersonFilter(fio="Красновский"))
        )
        self.assertEqual(r_all_kras.total_plots, 3)

        # 2. Кавычки '"Красновский"' — только мужская форма (без 'Красновская')
        r_exact_kras = search_plots(
            self.db_path, SearchQuery(person1=PersonFilter(fio='"Красновский"'))
        )
        self.assertEqual(r_exact_kras.total_plots, 2)
        for pl in r_exact_kras.results:
            self.assertNotEqual(pl.global_id, 2606339003)

        # 3. Кавычки + точные инициалы с точками: '"Красновская" Е. И.'
        r_kras_fem = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio='"Красновская" Е. И.')),
        )
        self.assertEqual(r_kras_fem.total_plots, 1)
        self.assertEqual(r_kras_fem.results[0].global_id, 2606339003)

        # 4. Точные инициалы с точками: 'Красновский Е. Я.' (не находит 'Евгений Яковлевич')
        r_init_dots = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="Красновский Е. Я.")),
        )
        self.assertEqual(r_init_dots.total_plots, 1)
        self.assertEqual(r_init_dots.results[0].global_id, 2606339002)

        # 5. Инициалы без точек: 'Красновский Е Я' (находит и полные формы, и инициалы)
        r_init_nodots = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="Красновский Е Я")),
        )
        self.assertEqual(r_init_nodots.total_plots, 2)

        # 6. Фамилия и отчество (2 слова без имени): 'Красновский Яковлевич'
        r_sur_pat = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="Красновский Яковлевич")),
        )
        self.assertEqual(r_sur_pat.total_plots, 1)
        self.assertEqual(r_sur_pat.results[0].global_id, 2606339001)

        # 7. Части слов: 'Красновс Евген Яковлев'
        r_stems = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="Красновс Евген Яковлев")),
        )
        self.assertEqual(r_stems.total_plots, 1)
        self.assertEqual(r_stems.results[0].global_id, 2606339001)

        # 8. Символ '$' (конец слова): 'Иван$' в firstname находит 'Иван', но не 'Ивана'
        r_dollar = search_plots(
            self.db_path,
            SearchQuery(
                person1=PersonFilter(fio="Иван$", search_mode="prefix_no_surname")
            ),
        )
        self.assertEqual(r_dollar.total_plots, 1)
        self.assertEqual(r_dollar.results[0].global_id, 2606339004)

        # 9. Символы '~' и '$': 'Иван~$' находит 'Иван' и 'Ивана', но не 'Иванов'
        r_tilde_dollar = search_plots(
            self.db_path,
            SearchQuery(
                person1=PersonFilter(fio="Иван~$", search_mode="prefix_no_surname")
            ),
        )
        self.assertEqual(r_tilde_dollar.total_plots, 2)

        # 10. Оператор '~' внутри слова: 'Куз~миченков' находит и Кузмиченков, и Кузьмиченков
        r_tilde_mid = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="Куз~миченков")),
        )
        self.assertEqual(r_tilde_mid.total_plots, 1)
        self.assertTrue(r_tilde_mid.results[0].persons[0].matched_p1)
        self.assertTrue(r_tilde_mid.results[0].persons[1].matched_p1)

        # 11. Совместное захоронение ФИО1 + ФИО2
        r_co = search_plots(
            self.db_path,
            SearchQuery(
                person1=PersonFilter(fio="Введенский Михаил"),
                person2=PersonFilter(fio="Введенский Евгений"),
            ),
        )
        self.assertEqual(r_co.total_plots, 1)
        self.assertEqual(r_co.results[0].global_id, 2606331495)

        # 12. Точное отсечение только родовых окончаний фамилий в именительном падеже
        self.assertEqual(_strip_flexion("красновский"), "красновск")
        self.assertEqual(_strip_flexion("красновская"), "красновск")
        self.assertEqual(_strip_flexion("соколова"), "соколов")
        self.assertEqual(_strip_flexion("щукина"), "щукин")
        # Имена и несклоняемые фамилии не урезаются
        self.assertEqual(_strip_flexion("мария"), "мария")
        self.assertEqual(_strip_flexion("илья"), "илья")
        self.assertEqual(_strip_flexion("евгений"), "евгений")
        self.assertEqual(_strip_flexion("дмитрий"), "дмитрий")
        self.assertEqual(_strip_flexion("галина"), "галина")
        self.assertEqual(_strip_flexion("марина"), "марина")
        self.assertEqual(_strip_flexion("шевченко"), "шевченко")
        self.assertEqual(_strip_flexion("дюма"), "дюма")

        # 12.5. Дефисная фамилия со звёздочкой на конце: 'соколов-микитов*' (без FTS5 syntax error)
        r_hyph_star = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio="соколов-микитов*")),
        )
        self.assertEqual(r_hyph_star.total_plots, 1)
        self.assertEqual(r_hyph_star.results[0].global_id, 2606339006)

        # 13. Поиск по единому полю дат: ММ.ГГГГ, ДД.ММ.ГГГГ, смешанные диапазоны и учёт записей только с годом
        # Поиск по месяцу и году: 03.1954 находит Щукину (16.03.1954)
        r_month_year = search_plots(
            self.db_path, SearchQuery(person1=PersonFilter(birth_exact="03.1954"))
        )
        self.assertEqual(r_month_year.total_plots, 1)
        self.assertEqual(r_month_year.results[0].global_id, 2606331479)

        # Диапазон 1915-01.03.1954: включает записи только с годом (1915, 1920, 1923, 1950)
        # и Соколову (03.03.1917), но отсекает Щукину (16.03.1954 > 01.03.1954)
        r_range_day = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(birth_exact="1915-01.03.1954")),
        )
        gids_day = {pl.global_id for pl in r_range_day.results}
        self.assertIn(2606339003, gids_day)  # год 1915 (только год)
        self.assertIn(2606339002, gids_day)  # год 1920 (только год)
        self.assertIn(2635555555, gids_day)  # 03.03.1917
        self.assertNotIn(2606331479, gids_day)  # 16.03.1954 > 01.03.1954

        # Если же в 1954 году у человека известен только год (год 1954), он должен включаться в 1915-01.03.1954
        # Проверим на диапазоне смерти 1970-10.08.2016:
        # Запись 'год 1970' (2606339004), 'год 1975', 'год 1980', 'год 1990', 'год 1995' включаются;
        # Введенский Евгений (16.08.2016 > 10.08.2016) и Кузмиченков (04.11.2016 > 10.08.2016) исключаются.
        r_death_range = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(death_exact="15.12.1970-10.08.2016")),
        )
        death_gids = {pl.global_id for pl in r_death_range.results}
        self.assertIn(
            2606339004, death_gids
        )  # смерть 'год 1970' включена несмотря на нижнюю границу 15.12.1970!
        self.assertIn(2606331479, death_gids)  # 18.12.2015
        self.assertNotIn(2606332552, death_gids)  # 04.11.2016 > 10.08.2016

        # Валидация некорректных дат и диапазонов
        for invalid_expr in (
            "31.02.1967",
            "13.1967",
            "1970-1950",
            "15.12.1967-10.12.1967",
            "05.1967-02.1967",
            "1967-12-12",
            "-",
        ):
            with self.assertRaises(
                ValueError, msg=f"Ожидалась ошибка для {invalid_expr!r}"
            ):
                parse_date_filter_expr(invalid_expr)

    def test_http_api_and_csv_export(self) -> None:
        """Проверка эндпоинтов /api/meta, /api/search и /api/export.csv."""
        srv = create_http_server(self.db_path, host="127.0.0.1", port=0)
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://{host}:{port}"
            with urllib.request.urlopen(f"{base}/") as resp_idx:
                self.assertEqual(resp_idx.status, 200)
                self.assertIn("text/html", resp_idx.headers.get("Content-Type", ""))
                idx_html = resp_idx.read().decode("utf-8")
                self.assertIn("/static/styles.css", idx_html)
                self.assertIn("/static/app.js", idx_html)
                self.assertIn(f"версия {__version__}", idx_html)
                self.assertNotIn("{{APP_VERSION}}", idx_html)

            with urllib.request.urlopen(f"{base}/static/styles.css") as resp_css:
                self.assertEqual(resp_css.status, 200)
                self.assertIn("text/css", resp_css.headers.get("Content-Type", ""))
                self.assertIn(".results-table", resp_css.read().decode("utf-8"))

            with urllib.request.urlopen(f"{base}/static/app.js") as resp_js:
                self.assertEqual(resp_js.status, 200)
                self.assertIn(
                    "application/javascript", resp_js.headers.get("Content-Type", "")
                )
                js_body = resp_js.read().decode("utf-8")
                self.assertIn("function splitPersonDisplay(p)", js_body)
                self.assertNotIn("DATE_TOKEN_JS_RE", js_body)

            meta = json.loads(
                urllib.request.urlopen(f"{base}/api/meta").read().decode("utf-8")
            )
            self.assertEqual(meta["total_plots"], 10)

            q = urllib.parse.urlencode({"fio1": "Щукина"})
            srch = json.loads(
                urllib.request.urlopen(f"{base}/api/search?{q}").read().decode("utf-8")
            )
            self.assertEqual(srch["total_plots"], 1)
            self.assertEqual(
                srch["results"][0]["persons"][0]["fio_display"],
                "Щукина Людмила Александровна",
            )
            self.assertEqual(
                srch["results"][0]["persons"][0]["dates_display"],
                "16.03.1954 – 18.12.2015",
            )
            self.assertEqual(srch["results"][0]["persons"][0]["age_display"], "61 год")

            with urllib.request.urlopen(f"{base}/api/export.csv?{q}") as resp_csv:
                disposition = resp_csv.headers.get("Content-Disposition", "")
                csv_raw = resp_csv.read().decode("utf-8-sig")
            self.assertRegex(
                disposition,
                r'^attachment; filename="burials-export-\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.csv"$',
            )
            self.assertIn("2606331479", csv_raw)
            self.assertIn(
                "Щукина Людмила Александровна (16.03.1954 – 18.12.2015)", csv_raw
            )

            self.assertEqual(
                split_display_inscription(
                    "Астахов Петр Семенович,год 1894,год 1951",
                    "год 1894",
                    "год 1951",
                    None,
                ),
                ("Астахов Петр Семенович", "1894 – 1951"),
            )
            self.assertEqual(
                format_display_inscription(
                    "Астахов Петр Семенович,год 1894,год 1951",
                    "год 1894",
                    "год 1951",
                    None,
                ),
                "Астахов Петр Семенович (1894 – 1951)",
            )
            self.assertEqual(
                format_display_inscription(
                    ",день 16,месяц 08,12.11.2018",
                    "день 16,месяц 08",
                    "12.11.2018",
                    None,
                ),
                "ФИО не указано (16.08.**** – 12.11.2018)",
            )
            self.assertEqual(
                split_display_inscription(
                    "Захарова Ольга,месяц 06,год 1897,месяц 05,год 1976",
                    "месяц 06,год 1897",
                    "месяц 05,год 1976",
                    None,
                ),
                ("Захарова Ольга", "06.1897 – 05.1976"),
            )
            self.assertEqual(
                split_display_inscription(
                    "Шиконов Борис Иванович,15.02.1949,день 17,год 2004",
                    "15.02.1949",
                    "день 17,год 2004",
                    None,
                ),
                ("Шиконов Борис Иванович", "15.02.1949 – 17.**.2004"),
            )
            self.assertEqual(
                split_display_inscription(
                    "Ларькина С.М,,год 1919,год 1998",
                    "год 1919",
                    "год 1998",
                    None,
                ),
                ("Ларькина С.М", "1919 – 1998"),
            )

            # Проверка /api/sources (наличие input_dir и db_path)
            sources_info = json.loads(
                urllib.request.urlopen(f"{base}/api/sources").read().decode("utf-8")
            )
            self.assertIn("input_dir", sources_info)
            self.assertIn("db_path", sources_info)
            self.assertTrue(sources_info["input_dir"].endswith("input"))

            # Проверка /api/heartbeat и /api/client/close
            hb_req1 = urllib.request.Request(
                f"{base}/api/heartbeat?client_id=tab-1", method="POST"
            )
            hb_resp1 = json.loads(
                urllib.request.urlopen(hb_req1).read().decode("utf-8")
            )
            self.assertEqual(hb_resp1["status"], "ok")
            self.assertEqual(hb_resp1["active_clients"], 1)
            self.assertEqual(hb_resp1["available_version"], "1.2.3")

            hb_req2 = urllib.request.Request(
                f"{base}/api/heartbeat",
                data=json.dumps({"client_id": "tab-2"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            hb_resp2 = json.loads(
                urllib.request.urlopen(hb_req2).read().decode("utf-8")
            )
            self.assertEqual(hb_resp2["status"], "ok")
            self.assertEqual(hb_resp2["active_clients"], 2)

            close_req = urllib.request.Request(
                f"{base}/api/client/close?client_id=tab-1", method="POST"
            )
            close_resp = json.loads(
                urllib.request.urlopen(close_req).read().decode("utf-8")
            )
            self.assertEqual(close_resp["status"], "ok")
            self.assertEqual(close_resp["active_clients"], 1)

            # Проверка _is_our_server_running на живом сервере
            self.assertTrue(_is_our_server_running(host, port))
            self.assertFalse(_is_our_server_running(host, 0))
            with self.assertRaises(OSError):
                with create_http_server(self.db_path, host=host, port=port, idle_timeout_sec=0):
                    self.fail("Второй сервер занял тот же порт")

            # Проверка POST /api/client/error, POST /api/open-log-dir и GET /api/log.zip
            log_file = self.db_path.parent / "logs" / "app.log"
            setup_app_logging(log_file)
            try:
                err_req = urllib.request.Request(
                    f"{base}/api/client/error",
                    data=json.dumps(
                        {
                            "message": "Test frontend error",
                            "source": "/static/app.js",
                            "lineno": 42,
                            "colno": 7,
                            "stack": "Error: Test frontend error",
                            "url": f"{base}/",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                err_resp = json.loads(
                    urllib.request.urlopen(err_req).read().decode("utf-8")
                )
                self.assertEqual(err_resp["status"], "ok")

                with patch("src.diag.reveal_path_in_file_manager") as mock_reveal:
                    open_log_req = urllib.request.Request(
                        f"{base}/api/open-log-dir", method="POST"
                    )
                    open_log_resp = json.loads(
                        urllib.request.urlopen(open_log_req).read().decode("utf-8")
                    )
                    self.assertEqual(open_log_resp["status"], "ok")
                    self.assertTrue(
                        Path(open_log_resp["path"])
                        .as_posix()
                        .endswith("logs/moscow-burials-diagnostic.zip")
                    )
                    self.assertTrue(Path(open_log_resp["path"]).is_file())
                    mock_reveal.assert_called_once()

                with urllib.request.urlopen(f"{base}/api/log.zip") as zip_resp:
                    self.assertEqual(zip_resp.status, 200)
                    self.assertEqual(
                        zip_resp.headers.get("Content-Type"), "application/zip"
                    )
                    self.assertIn(
                        "moscow-burials-diagnostic.zip",
                        zip_resp.headers.get("Content-Disposition", ""),
                    )
                    zip_bytes = zip_resp.read()

                with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                    names = zf.namelist()
                    self.assertIn("diagnostic_info.json", names)
                    self.assertIn("app.log", names)
                    diag_info = json.loads(
                        zf.read("diagnostic_info.json").decode("utf-8")
                    )
                    self.assertEqual(diag_info["database"]["total_plots"], 10)
                    log_text = zf.read("app.log").decode("utf-8", errors="replace")
                    self.assertIn("Test frontend error", log_text)
            finally:
                root_logger = logging.getLogger()
                for h in list(root_logger.handlers):
                    if isinstance(h, RotatingFileHandler):
                        root_logger.removeHandler(h)
                        h.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_resolve_app_data_dirs(self) -> None:
        """Проверка разрешения путей данных в dev-режиме и в собранном пакете (macOS/Windows)."""
        db_dev, in_dev, tmp_dev = resolve_app_data_dirs()
        self.assertTrue(str(db_dev).endswith("burials.db"))
        self.assertEqual(in_dev.name, "input")
        self.assertEqual(tmp_dev.name, "tmp")

        with patch("scripts.web.sys.frozen", True, create=True), patch(
            "scripts.web.sys.platform", "darwin"
        ):
            db_mac, in_mac, tmp_mac = resolve_app_data_dirs()
            self.assertIn(
                "Library/Application Support/moscow-burials", db_mac.as_posix()
            )
            self.assertIn(
                "Library/Application Support/moscow-burials/input", in_mac.as_posix()
            )
            self.assertIn(
                "Library/Application Support/moscow-burials/tmp", tmp_mac.as_posix()
            )

        fake_exe = self.root / "win_portable" / "moscow-burials.exe"
        fake_exe.parent.mkdir(parents=True, exist_ok=True)
        with patch("scripts.web.sys.frozen", True, create=True), patch(
            "scripts.web.sys.platform", "win32"
        ), patch("scripts.web.sys.executable", str(fake_exe)):
            db_win, in_win, tmp_win = resolve_app_data_dirs()
            self.assertEqual(
                db_win, (fake_exe.parent / "output" / "burials.db").resolve()
            )
            self.assertEqual(in_win, (fake_exe.parent / "input").resolve())
            self.assertEqual(tmp_win, (fake_exe.parent / "tmp").resolve())

        with patch("scripts.web.sys.frozen", True, create=True), patch(
            "scripts.web.sys.platform", "linux"
        ), patch(
            "scripts.web.sys.executable", "/opt/moscow-burials/moscow-burials"
        ), patch(
            "scripts.web._is_dir_writable", return_value=False
        ), patch.dict(
            "scripts.web.os.environ",
            {"XDG_DATA_HOME": str(self.root / "xdg_data")},
            clear=False,
        ):
            db_lin, in_lin, tmp_lin = resolve_app_data_dirs()
            self.assertEqual(
                db_lin,
                (
                    self.root / "xdg_data" / "moscow-burials" / "output" / "burials.db"
                ).resolve(),
            )
            self.assertEqual(
                in_lin,
                (self.root / "xdg_data" / "moscow-burials" / "input").resolve(),
            )
            self.assertEqual(
                tmp_lin,
                (self.root / "xdg_data" / "moscow-burials" / "tmp").resolve(),
            )

    def test_freshness_completeness_merge_and_dedup_upload(self) -> None:
        """Проверка правил 'Свежесть + Полнота', парсинга geoData Apache POI и защиты от дубликатов."""
        # 1. Парсинг строкового geoData Apache POI из XLSX 2024 года
        poi_geo = (
            "{coordinates=[[[37.646255936, 55.817816769], "
            "[37.646258643, 55.817824005], [37.64627797, 55.817821853], "
            "[37.646275566, 55.817814509], [37.646255936, 55.817816769]]], "
            "type=Polygon}"
        )
        lon, lat, area = extract_plot_geometry(poi_geo)[:3]
        self.assertAlmostEqual(lon, 37.646267, delta=5e-7)
        self.assertAlmostEqual(lat, 55.817819, delta=5e-7)
        self.assertEqual(area, 1.03)

        # 2. Определение даты из имени файла и игнорирование заглушки 2999-01-01
        self.assertIsNone(detect_source_date("data-64023-2999-01-01.csv"))
        self.assertEqual(
            detect_source_date("Реестр (версия от 01.03.2024).csv"),
            "2024-03-01",
        )

        # 3. Слияние по дате актуальности и полноте:
        # Загружаем свежий срез 2024-03-01 с исправленной надписью для 2606331479
        fresh_db = self.root / "fresh.db"
        csv_2023 = self.root / "dump_2023-11-16.csv"
        csv_2023.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id\n"
            '"ЗИ/002/2.3/2451";"гробом в землю";"да";'
            '"Inscription:Старая Ошибочная Запись,год 1950,год 2010\n\n";"Алексеевское";"2606338129"\n',
            encoding="utf-8",
        )
        csv_2024 = self.root / "dump_01.03.2024.csv"
        csv_2024.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id;geoData\n"
            f'"";"гробом в землю";"да";'
            f'"Inscription:Белоцкая Светлана Николаевна,05.06.1959,08.11.2023\n\n";'
            f'"Алексеевское";"2606338129";"{poi_geo}"\n',
            encoding="utf-8",
        )

        # Сначала старый (2023), затем свежий (2024, но без PlaceNumber)
        st_2023 = import_file(csv_2023, fresh_db)
        self.assertEqual(st_2023.plots_seen, 1)
        self.assertEqual(st_2023.persons_seen, 1)
        st_2024 = import_file(csv_2024, fresh_db)
        self.assertEqual(st_2024.plots_seen, 1)
        self.assertEqual(st_2024.persons_seen, 1)
        self.assertEqual(st_2024.plots_updated, 1)

        r1 = search_plots(fresh_db, SearchQuery(global_id=2606338129))
        self.assertEqual(len(r1.results), 1)
        pl = r1.results[0]
        # PlaceNumber сохранён из старого, координаты и надпись обновлены из свежего
        self.assertEqual(pl.place_number, "ЗИ/002/2.3/2451")
        self.assertAlmostEqual(pl.lon, 37.646267, delta=5e-7)
        self.assertEqual(len(pl.persons), 1)
        self.assertIn("Белоцкая", pl.persons[0].raw_line)

        # Повторный импорт старого файла (2023) НЕ должен перезаписать свежую надпись 2024 года
        st_re = import_file(csv_2023, fresh_db)
        self.assertEqual(st_re.plots_updated, 0)
        r2 = search_plots(fresh_db, SearchQuery(global_id=2606338129))
        self.assertEqual(len(r2.results[0].persons), 1)
        self.assertIn("Белоцкая", r2.results[0].persons[0].raw_line)

        # 4. Очистка базы данных
        clear_db(fresh_db)
        meta_after_clear = get_db_meta(fresh_db)
        self.assertEqual(meta_after_clear["total_plots"], 0)
        self.assertEqual(meta_after_clear["total_persons"], 0)

        # 5. Защита от дубликатов при загрузке через браузер в папку input/
        in_dir = self.root / "input_test"
        tmp_dir = self.root / "tmp_test"
        payload = csv_2024.read_bytes()

        p_first, sha1, dup1 = save_uploaded_stream_to_input(
            io.BytesIO(payload), len(payload), "upload1.csv", in_dir, tmp_dir
        )
        self.assertFalse(dup1)
        self.assertTrue(p_first.is_file())

        p_second, sha2, dup2 = save_uploaded_stream_to_input(
            io.BytesIO(payload), len(payload), "upload1_copy.csv", in_dir, tmp_dir
        )
        self.assertTrue(dup2)
        self.assertEqual(sha1, sha2)
        self.assertEqual(p_first, p_second)
        self.assertEqual(len(list(in_dir.iterdir())), 1)

        # 6. Проверка работы БД, импорта, поиска и упаковки лога в длинном кириллическом пути с пробелами
        cyr_base = (
            self.root
            / "Папка пользователя с пробелами"
            / "Мои генеалогические архивы Москвы"
            / "Захоронения Москвы (портативная версия)"
        )
        cyr_db = cyr_base / "output" / "база захоронений москвы.db"
        cyr_input = cyr_base / "input"
        cyr_tmp = cyr_base / "tmp"
        cyr_log = cyr_base / "logs" / "app.log"
        cyr_input.mkdir(parents=True, exist_ok=True)
        cyr_csv = cyr_input / "Выгрузка реестра (01.03.2024).csv"
        cyr_csv.write_bytes(payload)

        st_cyr = import_file(cyr_csv, cyr_db)
        self.assertEqual(st_cyr.plots_seen, 1)
        r_cyr = search_plots(cyr_db, SearchQuery(person1=PersonFilter(fio="Белоцкая")))
        self.assertEqual(r_cyr.total_plots, 1)
        zip_cyr = save_and_reveal_diagnostic_zip(
            db_path=cyr_db,
            input_dir=cyr_input,
            tmp_dir=cyr_tmp,
            log_path=cyr_log,
            reveal=False,
        )
        self.assertTrue(zip_cyr.is_file())


def _build_minimal_xlsx_bytes(
    rows: list[list[str]],
    corrupt_xml: bool = False,
) -> bytes:
    """Создаёт в памяти минимальный ZIP-архив XLSX с заданными строками ячеек."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>'
            "</workbook>",
        )
        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cells_xml: list[str] = []
            for c_idx, val in enumerate(row):
                col_letter = chr(ord("A") + c_idx)
                esc_val = (
                    val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                )
                cells_xml.append(
                    f'<c r="{col_letter}{r_idx}" t="inlineStr"><is><t>{esc_val}</t></is></c>'
                )
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>" + "".join(row_xml_parts)
        )
        if not corrupt_xml:
            sheet_xml += "</sheetData></worksheet>"
        else:
            sheet_xml += '<row r="999"><c r="A999" t="inlineStr"><is><t>Оборванный тег'
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return buf.getvalue()


class LegacyDbRenameTest(unittest.TestCase):
    """Автоматическое переименование базы graves.db (версия 0.1.0) в burials.db."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp_dir.name) / "output"
        self.out.mkdir()
        self.new = self.out / "burials.db"
        self.legacy = self.out / "graves.db"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_legacy_db_with_pending_wal(self) -> sqlite3.Connection:
        """Создаёт graves.db, у которой последняя запись лежит только в -wal (соединение открыто)."""
        conn = sqlite3.connect(str(self.legacy))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('из wal')")
        conn.commit()
        self.assertTrue(Path(f"{self.legacy}-wal").stat().st_size > 0)
        return conn

    def test_renames_db_with_wal_and_keeps_data(self) -> None:
        """graves.db вместе с -wal переносится в burials.db, последняя запись не теряется."""
        conn = self._make_legacy_db_with_pending_wal()
        try:
            # Копируем файлы «как есть», пока соединение открыто: так -wal не будет слит при закрытии.
            snapshot = self.out / "snap"
            snapshot.mkdir()
            for suffix in ("", "-wal", "-shm"):
                shutil.copy(f"{self.legacy}{suffix}", snapshot / f"graves.db{suffix}")
        finally:
            conn.close()
        for f in self.out.glob("graves.db*"):
            f.unlink()
        for f in snapshot.iterdir():
            shutil.move(str(f), self.out / f.name)

        self.assertEqual(migrate_legacy_db_file(self.new), self.new)
        self.assertEqual(list(self.out.glob("graves.db*")), [])
        conn = sqlite3.connect(str(self.new))
        try:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchall(), [("из wal",)])
        finally:
            conn.close()

    def test_noop_cases(self) -> None:
        """Ничего не трогает: нет старой базы, новая уже есть, путь не к burials.db."""
        self.assertEqual(migrate_legacy_db_file(self.new), self.new)

        self.legacy.write_bytes(b"old")
        self.new.write_bytes(b"new")
        self.assertEqual(migrate_legacy_db_file(self.new), self.new)
        self.assertEqual(self.legacy.read_bytes(), b"old")
        self.assertEqual(self.new.read_bytes(), b"new")

        custom = self.out / "custom.db"
        self.new.unlink()
        self.assertEqual(migrate_legacy_db_file(custom), custom)
        self.assertTrue(self.legacy.exists())

    def test_failed_rename_rolls_back_and_uses_legacy(self) -> None:
        """Если основной файл не переименовался, служебные файлы возвращаются, работа идёт со старым."""
        self.legacy.write_bytes(b"db")
        Path(f"{self.legacy}-wal").write_bytes(b"wal")
        real_rename = Path.rename

        def _flaky_rename(src: Path, dst: Path) -> Path:
            if src == self.legacy:
                raise PermissionError("файл занят")
            return real_rename(src, dst)

        with patch.object(Path, "rename", _flaky_rename):
            self.assertEqual(migrate_legacy_db_file(self.new), self.legacy)
        self.assertEqual(self.legacy.read_bytes(), b"db")
        self.assertEqual(Path(f"{self.legacy}-wal").read_bytes(), b"wal")
        self.assertEqual(list(self.out.glob("burials.db*")), [])


class ImportCancelTest(unittest.TestCase):
    """Остановка импорта на любом этапе полностью откатывает изменения в базе."""

    HEADER = (
        "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id\n"
        "Номер места;Тип;Наличие;Надпись;Кладбище;global_id\n"
    )

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "cancel.db"
        base_csv = self.root / "base.csv"
        base_csv.write_text(
            self.HEADER
            + '"ЗИ/002/1.1/0001";"гробом в землю";"да";'
            '"Inscription:Красновский Евгений Яковлевич,год 1910,год 1980\n\n";"Алексеевское";"2606339001"\n',
            encoding="utf-8",
        )
        import_file(base_csv, self.db_path)

        self.new_csv = self.root / "new.csv"
        self.new_csv.write_text(
            self.HEADER
            + '"ЗИ/002/1.1/0001";"гробом в землю";"да";'
            '"Inscription:Красновский Евгений Яковлевич,год 1910,год 1981\n\n";"Алексеевское";"2606339001"\n'
            + '"ЗИ/002/1.1/0002";"гробом в землю";"да";'
            '"Inscription:Отменённый Пётр Ильич,год 1920,год 1990\n\n";"Алексеевское";"2606339002"\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _dump_db(self) -> list[str]:
        conn = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return list(conn.iterdump())
        finally:
            conn.close()

    def test_cancel_during_reading_rolls_back(self) -> None:
        """Отмена на этапе чтения: база (включая FTS и import_history) не меняется."""
        before = self._dump_db()
        token = ImportCancelToken()

        def _progress(info: dict) -> None:
            if info.get("phase") == "reading":
                token.cancel()

        with self.assertRaises(ImportCancelledError):
            import_file(self.new_csv, self.db_path, progress_cb=_progress, cancel_token=token)
        self.assertEqual(self._dump_db(), before)

    def test_cancel_interrupts_long_index_rebuild_and_rolls_back(self) -> None:
        """Отмена прерывает выполняющийся SQL-запрос индексации и откатывает уже записанные данные."""
        before = self._dump_db()
        token = ImportCancelToken()
        started = threading.Event()

        def _endless_rebuild(conn: sqlite3.Connection, on_step=None) -> None:
            if on_step is not None:
                on_step(1, 2, "тест")
            started.set()
            # Бесконечный запрос: завершиться он может только через отмену (progress handler).
            conn.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
                "SELECT count(*) FROM c"
            ).fetchone()

        canceller = threading.Thread(target=lambda: started.wait(10) and token.cancel())
        canceller.start()
        with patch("src.importer.rebuild_fts_indexes", _endless_rebuild):
            with self.assertRaises(ImportCancelledError):
                import_file(self.new_csv, self.db_path, cancel_token=token)
        canceller.join(10)
        self.assertEqual(self._dump_db(), before)

        # После отмены тот же файл импортируется штатно.
        stats = import_file(self.new_csv, self.db_path)
        self.assertEqual(stats.total_plots_in_db, 2)
        found = search_plots(self.db_path, SearchQuery(person1=PersonFilter(fio="Отменённый")))
        self.assertEqual(found.total_plots, 1)

    def test_http_cancel_endpoint(self) -> None:
        """POST /api/import/cancel останавливает фоновый импорт; без импорта отвечает 409."""
        input_dir = self.root / "input"
        input_dir.mkdir()
        shutil.copy(self.new_csv, input_dir / "new.csv")
        before = self._dump_db()
        started = threading.Event()
        release = threading.Event()

        def _blocking_rebuild(conn: sqlite3.Connection, on_step=None) -> None:
            if on_step is not None:
                on_step(1, 2, "тест")
            started.set()
            release.wait(10)
            if on_step is not None:
                on_step(2, 2, "тест")

        server = create_http_server(
            db_path=self.db_path,
            port=0,
            input_dir=input_dir,
            tmp_dir=self.root / "tmp",
            log_path=self.root / "app.log",
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def _post(path: str, payload: dict | None = None) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload or {}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                with exc:
                    return exc.code, json.loads(exc.read())

        def _status() -> dict:
            with urllib.request.urlopen(f"{base}/api/import/status") as resp:
                return json.loads(resp.read())

        try:
            self.assertEqual(_post("/api/import/cancel")[0], 409)
            with patch("src.importer.rebuild_fts_indexes", _blocking_rebuild):
                code, _ = _post("/api/import/start", {"file_name": "new.csv"})
                self.assertEqual(code, 200)
                self.assertTrue(started.wait(10))
                self.assertEqual(_post("/api/import/cancel"), (200, {"status": "cancelling"}))
                self.assertTrue(_status()["cancel_requested"])
                release.set()
                deadline = time.monotonic() + 10
                st = _status()
                while st["running"] and time.monotonic() < deadline:
                    time.sleep(0.05)
                    st = _status()
            self.assertEqual(st["phase"], "cancelled")
            self.assertIsNone(st["error"])
        finally:
            release.set()
            server.shutdown()
            server.server_close()
        self.assertEqual(self._dump_db(), before)


class InputValidationTest(unittest.TestCase):
    """Полная проверка Фазы 1 и Фазы 2 валидации входных файлов, атомарности и защиты input/."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "val_burials.db"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_1_empty_and_whitespace_only_files(self) -> None:
        """П.1: Пустой файл (0 байт) и файлы только из пробелов/переносов строк."""
        missing_path = self.root / "no_such_file.csv"
        with self.assertRaises(DataValidationError) as ctx_miss:
            validate_source_file(missing_path)
        self.assertIn("не найден", str(ctx_miss.exception))

        for ext, content in (
            (".csv", b""),
            (".json", b"   \n\t\r\n  "),
            (".xml", b"\xef\xbb\xbf   \n  "),
            (".xlsx", b""),
        ):
            p = self.root / f"empty{ext}"
            p.write_bytes(content)
            with self.assertRaises(DataValidationError) as ctx:
                import_file(p, self.db_path)
            self.assertIn("пуст", str(ctx.exception).lower())

    def test_2_archives_by_magic_bytes_and_extension(self) -> None:
        """П.2: Неподдерживаемые архивы (.rar, .7z) и пустые/битые .zip/.gz отклоняются."""
        # .zip без файла данных внутри (только readme.txt)
        empty_zip = self.root / "no_dataset.zip"
        with zipfile.ZipFile(empty_zip, "w") as zf:
            zf.writestr("readme.txt", "hello")
        with self.assertRaises(DataValidationError) as ctx_zip:
            import_file(empty_zip, self.db_path)
        self.assertIn("zip", str(ctx_zip.exception).lower())

        # .rar, .7z и битый .gz (как со своим расширением, так и переименованные)
        archive_cases = [
            ("dump.rar", b"Rar!\x1a\x07\x00\xcf\x90s\x00\x00\x0d", "rar"),
            ("renamed_rar.xlsx", b"Rar!\x1a\x07\x01\x00\x12\x34", "rar"),
            ("dump.7z", b"7z\xbc\xaf\x27\x1c\x00\x04\x00\x00", "7-zip"),
            ("renamed_7z.csv", b"7z\xbc\xaf\x27\x1c\x00\x04\x00\x00", "7-zip"),
            ("broken.gz", b"\x1f\x8b\x08\x00\x00\x00\x00\x00", "gzip"),
            ("renamed_broken_gz.json", b"\x1f\x8b\x08\x00\x00\x00\x00\x00", "gzip"),
        ]
        for fname, magic_bytes, expected_token in archive_cases:
            p = self.root / fname
            p.write_bytes(magic_bytes)
            with self.assertRaises(DataValidationError) as ctx_arc:
                import_file(p, self.db_path)
            self.assertIn(expected_token, str(ctx_arc.exception).lower())

    def test_9_zip_and_gz_streaming_import_and_auto_compress(self) -> None:
        """П.9: Потоковый импорт из .zip (JSON/CSV/XML/XLSX) и .gz, автосжатие текстовых загрузок в .zip."""
        # 1. JSON внутри .zip (+ служебный __MACOSX и дата в имени внутреннего файла)
        json_payload = json.dumps(
            [
                {
                    "global_id": 9001001,
                    "Cemetery": "Алексеевское",
                    "PlaceNumber": "ЗИ/002/1/10",
                    "GraveType": "захоронение гробом в землю",
                    "HasTombstone": "да",
                    "Inscription": [
                        {"Inscription": "Петров Иван Иванович,01.01.1920,02.02.1990"}
                    ],
                }
            ],
            ensure_ascii=False,
        ).encode("utf-8")
        zip_json = self.root / "backup_2026-01-01.zip"
        with zipfile.ZipFile(zip_json, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("__MACOSX/._data-64023-2025-01-04.json", b"garbage")
            zf.writestr("data-64023-2025-01-04.json", json_payload)
        # Дата из имени файла внутри архива (2025-01-04) приоритетнее имени архива (2026-01-01)
        self.assertEqual(detect_source_date(zip_json), "2025-01-04")
        stats_zj = import_file(zip_json, self.db_path)
        self.assertEqual(stats_zj.plots_inserted, 1)

        # 2. CSV внутри .gz (.csv.gz)
        csv_bytes = (
            "global_id;Cemetery;PlaceNumber;GraveType;HasTombstone;Inscription\n"
            "9001002;Ваганьковское;ЗИ/017/2/5;захоронение гробом в землю;да;"
            "Inscription:Сидорова Анна Петровна,год 1930,год 2005\n"
        ).encode("utf-8")
        gz_csv = self.root / "data-64023-2025-01-05.csv.gz"
        with gzip.open(gz_csv, "wb") as gf:
            gf.write(csv_bytes)
        self.assertEqual(detect_source_date(gz_csv), "2025-01-05")
        stats_gc = import_file(gz_csv, self.db_path)
        self.assertEqual(stats_gc.plots_inserted, 1)

        # 3. XML внутри .gz (.xml.gz)
        xml_bytes = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<rows><row>"
            "<global_id>9001003</global_id>"
            "<Cemetery>Новодевичье</Cemetery>"
            "<PlaceNumber>ЗИ/078/3/1</PlaceNumber>"
            "<GraveType>захоронение урной в землю</GraveType>"
            "<HasTombstone>да</HasTombstone>"
            "<Inscription>Иванов Пётр Сергеевич,год 1910,год 1980</Inscription>"
            "</row></rows>"
        ).encode("utf-8")
        gz_xml = self.root / "dump.xml.gz"
        with gzip.open(gz_xml, "wb") as gf:
            gf.write(xml_bytes)
        stats_gx = import_file(gz_xml, self.db_path)
        self.assertEqual(stats_gx.plots_inserted, 1)

        # 4. Автосжатие несжатого JSON в детерминированный .zip при загрузке в input/
        in_dir = self.root / "in_auto"
        tmp_dir = self.root / "tmp_auto"
        saved_path, sha1, is_dup1 = save_uploaded_stream_to_input(
            io.BytesIO(json_payload),
            len(json_payload),
            "data-64023-2025-01-04.json",
            in_dir,
            tmp_dir,
        )
        self.assertFalse(is_dup1)
        self.assertEqual(saved_path.name, "data-64023-2025-01-04.json.zip")
        self.assertTrue(zipfile.is_zipfile(saved_path))
        self.assertEqual(validate_source_file(saved_path), "json")

        # Повторная загрузка того же несжатого JSON распознаётся как дубликат
        saved_path2, sha2, is_dup2 = save_uploaded_stream_to_input(
            io.BytesIO(json_payload),
            len(json_payload),
            "data-64023-2025-01-04.json",
            in_dir,
            tmp_dir,
        )
        self.assertTrue(is_dup2)
        self.assertEqual(saved_path2, saved_path)
        self.assertEqual(sha2, sha1)

        # Список файлов в input/ видит .zip и .gz
        sources = list_input_sources(in_dir, self.db_path)
        self.assertEqual(
            [f["file_name"] for f in sources["files"]], ["data-64023-2025-01-04.json.zip"]
        )

        # Другой файл с тем же именем получает суффикс перед цепочкой расширений
        other_payload = json_payload.replace(b"9001001", b"9001009")
        saved_other, _, is_dup_other = save_uploaded_stream_to_input(
            io.BytesIO(other_payload),
            len(other_payload),
            "data-64023-2025-01-04.json",
            in_dir,
            tmp_dir,
        )
        self.assertFalse(is_dup_other)
        self.assertEqual(saved_other.name, "data-64023-2025-01-04_1.json.zip")
        saved_other.unlink()

    def test_unique_input_path_keeps_dates_in_name(self) -> None:
        """Номер вставляется перед расширением выгрузки, а не между частями даты."""
        in_dir = self.root / "in_unique"
        in_dir.mkdir()
        cases = {
            "Выгрузка 05.01.2025.xlsx": "Выгрузка 05.01.2025_1.xlsx",
            "data-64023-2025-01-05.xml.zip": "data-64023-2025-01-05_1.xml.zip",
            "Выгрузка 05.01.2025.json.zip": "Выгрузка 05.01.2025_1.json.zip",
            "dump.v2.zip": "dump.v2_1.zip",
            "dump": "dump_1",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(_unique_input_path(in_dir, name).name, name)
                (in_dir / name).write_bytes(b"x")
                self.assertEqual(_unique_input_path(in_dir, name).name, expected)

    def test_auto_zip_names_from_old_versions_are_migrated(self) -> None:
        """Архивы «X.zip», созданные старыми версиями при загрузке, становятся «X.json.zip»."""
        json_payload = json.dumps(
            [{"global_id": 9001001, "Cemetery": "Ваганьковское", "PlaceNumber": "ЗИ/078/3/1"}],
            ensure_ascii=False,
        ).encode("utf-8")
        in_dir = self.root / "in_old"
        saved, _, _ = save_uploaded_stream_to_input(
            io.BytesIO(json_payload),
            len(json_payload),
            "data-64023-2025-01-04.json",
            in_dir,
            self.root / "tmp_old",
        )
        old_style = saved.with_name("data-64023-2025-01-04.zip")
        saved.rename(old_style)
        import_file(old_style, self.db_path)

        # Чужой архив (своя метка времени) и архив с другим именем внутри не трогаются
        foreign = in_dir / "backup.zip"
        with zipfile.ZipFile(foreign, "w") as zf:
            zf.writestr("backup.json", json_payload)
        renamed_inner = in_dir / "other.zip"
        with zipfile.ZipFile(renamed_inner, "w") as zf:
            zf.writestr(zipfile.ZipInfo("dump.json", date_time=(2020, 1, 1, 0, 0, 0)), json_payload)
        # При занятом имени старые версии добавляли номер: «X_1.zip» с «X.json» внутри
        numbered = in_dir / "data-64023-2025-01-04_1.zip"
        with zipfile.ZipFile(numbered, "w") as zf:
            zf.writestr(
                zipfile.ZipInfo("data-64023-2025-01-04.json", date_time=(2020, 1, 1, 0, 0, 0)),
                json_payload + b" ",
            )
        not_numbered = in_dir / "data-64023-2025-01-04_x.zip"
        with zipfile.ZipFile(not_numbered, "w") as zf:
            zf.writestr(
                zipfile.ZipInfo("data-64023-2025-01-04.json", date_time=(2020, 1, 1, 0, 0, 0)),
                json_payload,
            )

        renamed = migrate_auto_zip_names(in_dir, self.db_path)
        self.assertEqual(
            renamed,
            [
                ("data-64023-2025-01-04.zip", "data-64023-2025-01-04.json.zip"),
                ("data-64023-2025-01-04_1.zip", "data-64023-2025-01-04_1.json.zip"),
            ],
        )
        self.assertEqual(
            sorted(p.name for p in in_dir.iterdir()),
            [
                "backup.zip",
                "data-64023-2025-01-04.json.zip",
                "data-64023-2025-01-04_1.json.zip",
                "data-64023-2025-01-04_x.zip",
                "other.zip",
            ],
        )
        sources = list_input_sources(in_dir, self.db_path)
        by_name = {f["file_name"]: f for f in sources["files"]}
        self.assertTrue(by_name["data-64023-2025-01-04.json.zip"]["imported"])
        self.assertEqual(sources["history"][0]["file_name"], "data-64023-2025-01-04.json.zip")

        # Повторный запуск ничего не делает; при занятом новом имени старый архив остаётся
        self.assertEqual(migrate_auto_zip_names(in_dir, self.db_path), [])
        shutil.copy(in_dir / "data-64023-2025-01-04.json.zip", old_style)
        self.assertEqual(migrate_auto_zip_names(in_dir, self.db_path), [])
        self.assertTrue(old_style.exists())

        # Повторная загрузка того же JSON находит уже сохранённый архив
        _, _, is_dup = save_uploaded_stream_to_input(
            io.BytesIO(json_payload),
            len(json_payload),
            "data-64023-2025-01-04.json",
            in_dir,
            self.root / "tmp_old",
        )
        self.assertTrue(is_dup)

    def test_3_xls_pdf_and_html_disguised_as_datasets(self) -> None:
        """П.3: Старый Excel .xls (OLE2), .pdf и сохранённая веб-страница .html (в т.ч. под чужим расширением)."""
        cases = [
            (
                "old_excel.xls",
                b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64,
                "97–2003 (.xls)",
            ),
            (
                "disguised_ole2.xlsx",
                b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64,
                "97–2003 (.xls)",
            ),
            ("report.pdf", b"%PDF-1.7\n1 0 obj\n", "pdf"),
            ("disguised_pdf.csv", b"%PDF-1.5\n%test\n", "pdf"),
            (
                "portal_page.html",
                b"<!DOCTYPE html>\n<html><head><title>data.mos.ru</title></head><body></body></html>",
                "html",
            ),
            (
                "saved_webpage.xlsx",
                b"  \n<HTML lang='ru'><head></head><body>404 Not Found</body></html>",
                "html",
            ),
            (
                "saved_webpage.csv",
                b"<!doctype html><html><body>Error</body></html>",
                "html",
            ),
            (
                "saved_webpage.json",
                b"<html><head><meta charset='utf-8'></head><body>Portal</body></html>",
                "html",
            ),
            (
                "saved_webpage.xml",
                b"<!DOCTYPE HTML PUBLIC '-//W3C//DTD HTML 4.01//EN'><html><body></body></html>",
                "html",
            ),
        ]
        for fname, raw_bytes, expected_sub in cases:
            p = self.root / fname
            p.write_bytes(raw_bytes)
            with self.assertRaises(DataValidationError) as ctx:
                import_file(p, self.db_path)
            self.assertIn(expected_sub.lower(), str(ctx.exception).lower())

    def test_4_corrupted_and_truncated_files_and_atomic_rollback(self) -> None:
        """П.4: Оборванные .xlsx, .json, .xml, бинарный .csv с \\x00 и атомарный откат транзакции SQLite."""
        # 4.1. Оборванный ZIP-контейнер .xlsx
        bad_zip_xlsx = self.root / "truncated_zip.xlsx"
        bad_zip_xlsx.write_bytes(b"PK\x03\x04\x14\x00\x00\x00\x08\x00truncated_bytes")
        with self.assertRaises(DataValidationError) as ctx_bzip:
            import_file(bad_zip_xlsx, self.db_path)
        self.assertIn("повреждён", str(ctx_bzip.exception).lower())

        # 4.2. Валидный ZIP .xlsx, но битый XML внутри xl/worksheets/sheet1.xml
        corrupt_sheet_xlsx = self.root / "corrupt_sheet.xlsx"
        corrupt_sheet_xlsx.write_bytes(
            _build_minimal_xlsx_bytes(
                [
                    ["global_id", "Cemetery", "Inscription"],
                    ["2606331001", "Алексеевское", "Иванов Иван,год 1900,год 1970"],
                ],
                corrupt_xml=True,
            )
        )
        with self.assertRaises(DataValidationError) as ctx_xml_xlsx:
            import_file(corrupt_sheet_xlsx, self.db_path)
        self.assertIn("повреждён или обрезан", str(ctx_xml_xlsx.exception).lower())
        self.assertEqual(get_db_meta(self.db_path)["total_plots"], 0)

        # 4.3. Оборванный посередине JSON data.mos.ru (проверка атомарного отката!)
        # Сначала запишем больше BATCH_SIZE (2000) валидных участков, а затем оборвём JSON на середине строки
        lines = ["["]
        for idx in range(2100):
            gid = 2700000000 + idx
            lines.append(
                json.dumps(
                    {
                        "global_id": gid,
                        "Cemetery": "Алексеевское",
                        "GraveType": "гробом в землю",
                        "HasTombstone": "да",
                        "Inscription": [
                            {"Inscription": f"Тестовый Человек {idx},год 1910,год 1980"}
                        ],
                    },
                    ensure_ascii=False,
                )
                + ","
            )
        lines.append(
            '{"global_id": 2700009999, "Cemetery": "Ваганьковское", "Inscription": "Оборванная запись'
        )
        truncated_json = self.root / "truncated_dump.json"
        truncated_json.write_text("\n".join(lines), encoding="utf-8")

        with self.assertRaises(DataValidationError) as ctx_tjson:
            import_file(truncated_json, self.db_path)
        self.assertIn("обрезан", str(ctx_tjson.exception).lower())
        # Несмотря на то, что первые 2000 участков уже прошли через _flush_batch,
        # транзакция должна полностью откатиться (в БД 0 участков)!
        meta_after_rollback = get_db_meta(self.db_path)
        self.assertEqual(meta_after_rollback["total_plots"], 0)
        self.assertEqual(meta_after_rollback["total_persons"], 0)

        # 4.4. Оборванный .xml (незакрытый тег)
        truncated_xml = self.root / "truncated.xml"
        truncated_xml.write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<root><item><global_id>2606331002</global_id><Cemetery>Алексеевское</Cemetery></item>"
            "<item><global_id>2606331003</global_id><Cemetery>Незакрытый",
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError) as ctx_txml:
            import_file(truncated_xml, self.db_path)
        self.assertIn("xml", str(ctx_txml.exception).lower())
        self.assertEqual(get_db_meta(self.db_path)["total_plots"], 0)

        # 4.5. CSV с нулевыми байтами \x00
        nul_csv = self.root / "binary_nulls.csv"
        nul_csv.write_bytes(
            b"global_id;Cemetery;Inscription\n2606331004;\xd0\x90\x00\x00\xd0\xb1;Test\n"
        )
        with self.assertRaises(DataValidationError) as ctx_nul:
            import_file(nul_csv, self.db_path)
        self.assertIn("нулевые байты", str(ctx_nul.exception).lower())

    def test_5_foreign_valid_files_and_empty_json_array(self) -> None:
        """П.5: Чужие валидные файлы (.xlsx, .csv, .json, .xml) без колонки/полей global_id и пустой []."""
        # Чужой .xlsx с колонками ID, Name, Price
        foreign_xlsx = self.root / "price_list.xlsx"
        foreign_xlsx.write_bytes(
            _build_minimal_xlsx_bytes(
                [
                    ["ID", "Name", "Price"],
                    ["1", "Товар 1", "100.00"],
                    ["2", "Товар 2", "200.00"],
                ]
            )
        )
        with self.assertRaises(DataValidationError) as ctx_fxlsx:
            import_file(foreign_xlsx, self.db_path)
        self.assertIn("global_id", str(ctx_fxlsx.exception))
        self.assertIn("ID, Name, Price", str(ctx_fxlsx.exception))

        # Чужой .csv с колонками id;name;value
        foreign_csv = self.root / "foreign.csv"
        foreign_csv.write_text(
            "id;name;value\n1;foo;bar\n2;baz;qux\n", encoding="utf-8"
        )
        with self.assertRaises(DataValidationError) as ctx_fcsv:
            import_file(foreign_csv, self.db_path)
        self.assertIn("global_id", str(ctx_fcsv.exception))
        self.assertIn("id, name, value", str(ctx_fcsv.exception))

        # Чужой .json (включая нестандартные производные форматы без global_id)
        for bad_json_body in (
            '[{"foo": "bar"}, {"baz": 123}]',
            '[{"id": "2606331479", "line": "Тест,год 1900,год 1970", "🗺️": "Алексеевское"}]',
        ):
            foreign_json = self.root / "foreign.json"
            foreign_json.write_text(bad_json_body, encoding="utf-8")
            with self.assertRaises(DataValidationError) as ctx_fjson:
                import_file(foreign_json, self.db_path)
            self.assertIn("неизвестную структуру", str(ctx_fjson.exception).lower())

        # Пустой JSON-массив []
        empty_arr_json = self.root / "empty_array.json"
        empty_arr_json.write_text("[\n]\n", encoding="utf-8")
        with self.assertRaises(DataValidationError) as ctx_ejson:
            import_file(empty_arr_json, self.db_path)
        self.assertIn("не найдено ни одной записи", str(ctx_ejson.exception).lower())

        # Чужой .xml
        foreign_xml = self.root / "foreign.xml"
        foreign_xml.write_text(
            '<?xml version="1.0" encoding="utf-8"?><root><item><name>Тест</name></item></root>',
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError) as ctx_fxml:
            import_file(foreign_xml, self.db_path)
        self.assertIn("не найдено записей", str(ctx_fxml.exception).lower())

    def test_6_zero_plots_protection_and_russian_headers_support(self) -> None:
        """П.6: Защита при plots_seen == 0, сохранность import_history и поддержка русских заголовков / UTF-16."""
        # Таблица с валидной шапкой global_id;Cemetery, но без строк данных (plots_seen == 0)
        header_only_csv = self.root / "header_only.csv"
        header_only_csv.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id\n",
            encoding="utf-8",
        )
        with self.assertRaises(DataValidationError) as ctx_zero:
            import_file(header_only_csv, self.db_path)
        self.assertIn("не найдено ни одной записи", str(ctx_zero.exception).lower())

        # Проверим, что в import_history нет ни одной записи после всех ошибочных попыток
        sources = list_input_sources(self.root, self.db_path)
        self.assertEqual(len(sources["history"]), 0)

        # Проверим успешный импорт CSV в кодировке UTF-16 с русскими заголовками на 1-й строке
        ru_utf16_csv = self.root / "ru_headers_utf16.csv"
        ru_utf16_csv.write_bytes(
            (
                "Номер места (участка) захоронения;Тип захоронения на участке;"
                "Наличие надмогильного сооружения;Надпись на надмогильном сооружении;Кладбище;global_id\n"
                "ЗИ/002/3.3/1667;урной в землю;да;Щукина Людмила Александровна,16.03.1954,18.12.2015;"
                "Алексеевское;2606331479\n"
            ).encode("utf-16")
        )
        st = import_file(ru_utf16_csv, self.db_path)
        self.assertEqual(st.plots_seen, 1)
        self.assertEqual(st.persons_seen, 1)

        # Если после успешного импорта попытаться импортировать битый файл, существующие данные в БД не страдают
        bad_csv = self.root / "bad_after_good.csv"
        bad_csv.write_text("col1;col2\n1;2\n", encoding="utf-8")
        with self.assertRaises(DataValidationError):
            import_file(bad_csv, self.db_path)

        meta = get_db_meta(self.db_path)
        self.assertEqual(meta["total_plots"], 1)
        self.assertEqual(meta["total_persons"], 1)
        sources_after = list_input_sources(self.root, self.db_path)
        self.assertEqual(len(sources_after["history"]), 1)

    def test_7_upload_endpoint_rejects_bad_files_without_polluting_input(self) -> None:
        """П.7: POST /api/import/upload отклоняет битый/чужой файл, не сохраняет его в input/ и фиксирует ошибку."""
        in_dir = self.root / "web_input"
        tmp_dir = self.root / "web_tmp"
        srv = create_http_server(
            self.db_path,
            host="127.0.0.1",
            port=0,
            input_dir=in_dir,
            tmp_dir=tmp_dir,
        )
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://{host}:{port}"
            bad_payload = b"id;name;price\n1;Apple;100\n"
            req = urllib.request.Request(
                f"{base}/api/import/upload?filename=wrong_table.csv",
                data=bad_payload,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(bad_payload)),
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_http:
                urllib.request.urlopen(req)
            try:
                self.assertEqual(ctx_http.exception.code, 400)
                err_body = json.loads(ctx_http.exception.read().decode("utf-8"))
            finally:
                ctx_http.exception.close()
            self.assertIn("global_id", err_body["error"])

            # В папке input/ не должно остаться мусорного файла wrong_table.csv
            self.assertEqual(list(in_dir.iterdir()), [])

            # Эндпоинт /api/import/status также должен вернуть осмысленное описание ошибки
            st = json.loads(
                urllib.request.urlopen(f"{base}/api/import/status")
                .read()
                .decode("utf-8")
            )
            self.assertFalse(st["running"])
            self.assertEqual(st["phase"], "error")
            self.assertIn("global_id", st["error"])
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("data.csv", b"global_id;Cemetery\n1;A\n")
            encrypted = bytearray(archive.getvalue())
            encrypted[6] |= 1
            encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
            for name, payload in (
                ("encrypted.zip", bytes(encrypted)),
                ("bad.xml", b'<?xml version="1.0" encoding="no-such-codec"?><test/>'),
            ):
                with self.subTest(name=name):
                    request = urllib.request.Request(
                        f"{base}/api/import/upload?filename={name}", data=payload
                    )
                    with self.assertRaises(urllib.error.HTTPError) as failure:
                        urllib.request.urlopen(request, timeout=3)
                    with failure.exception as error:
                        self.assertEqual(error.code, 400)
                    with urllib.request.urlopen(f"{base}/api/import/status") as status:
                        self.assertFalse(json.load(status)["running"])
            self.assertEqual(list(in_dir.iterdir()), [])
            self.assertEqual(list(tmp_dir.iterdir()), [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_8_minified_single_line_json_across_chunks_and_truncated(self) -> None:
        """П.8: Минифицированный однострочный JSON крупнее буфера/чанка и оборванный однострочный JSON."""
        records = []
        for idx in range(120):
            records.append(
                {
                    "PlaceNumber": f"ЗИ/002/3.3/{1667 + idx}",
                    "GraveType": "урной в землю",
                    "HasTombstone": "да",
                    "Inscription": [
                        {
                            "Inscription": f"Щукина Людмила Александровна {idx},16.03.1954,18.12.2015"
                        },
                        {
                            "Inscription": f"Щукина Людмила Александровна {idx},16.03.1954"
                        },
                    ],
                    "Cemetery": "Алексеевское",
                    "global_id": 2606331479 + idx,
                    "geoData": {
                        "coordinates": [
                            [
                                [37.646275566, 55.817814509],
                                [37.646255936, 55.817816769],
                                [37.646258643, 55.817824005],
                                [37.64627797, 55.817821853],
                                [37.646275566, 55.817814509],
                            ]
                        ],
                        "type": "Polygon",
                    },
                    "geodata_center": "",
                }
            )
        minified_text = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        self.assertNotIn("\n", minified_text)

        minified_path = self.root / "minified_single_line.json"
        minified_path.write_text(minified_text, encoding="utf-8")

        # Размер файла (~45 КБ) превышает и чанк (4 КБ), и лимит буфера (16 КБ):
        # раньше однострочный файл крупнее JSON_MAX_BUFFER_SIZE падал с синтаксической ошибкой.
        # Вложенные with, а не with (...): скобочная форма — синтаксис 3.10+, тесты идут и на 3.8.
        with patch("src.importer.JSON_READ_CHUNK_SIZE", 4096):
            with patch("src.importer.JSON_MAX_BUFFER_SIZE", 16384):
                stats = import_file(minified_path, self.db_path)

        self.assertEqual(stats.plots_seen, 120)
        self.assertEqual(stats.plots_inserted, 120)
        meta = get_db_meta(self.db_path)
        self.assertEqual(meta["total_plots"], 120)

        # Проверяем, что координаты и площадь извлеклись из geoData при пустом geodata_center
        res = search_plots(self.db_path, SearchQuery(global_id=2606331479))
        self.assertEqual(len(res.results), 1)
        plot = res.results[0]
        self.assertEqual(plot.cemetery_name, "Алексеевское")
        self.assertEqual(plot.place_number, "ЗИ/002/3.3/1667")
        self.assertIsNotNone(plot.lon)
        self.assertIsNotNone(plot.lat)
        self.assertIsNotNone(plot.area)

        # Оборванный однострочный JSON (обрыв посреди объекта) должен отклоняться с откатом
        clear_db(self.db_path)
        truncated_path = self.root / "truncated_single_line.json"
        truncated_path.write_text(minified_text[:-30], encoding="utf-8")
        with patch("src.importer.JSON_READ_CHUNK_SIZE", 4096):
            with self.assertRaises(DataValidationError) as ctx_trunc:
                import_file(truncated_path, self.db_path)
        self.assertIn("обрезан", str(ctx_trunc.exception).lower())
        self.assertEqual(get_db_meta(self.db_path)["total_plots"], 0)


class PlotGeometryTest(unittest.TestCase):
    """Извлечение, кодирование и слияние контуров участков."""

    RING = [
        (37.646275566, 55.817814509),
        (37.646255936, 55.817816769),
        (37.646258643, 55.817824005),
        (37.64627797, 55.817821853),
    ]

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "geo.db"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    @staticmethod
    def _poi(ring: list[tuple[float, float]]) -> str:
        """Строка geoData в формате Apache POI (как в xlsx/csv-выгрузках)."""
        closed = [*ring, ring[0]]
        pts = ", ".join(f"[{lon}, {lat}]" for lon, lat in closed)
        return f"{{coordinates=[[{pts}]], type=Polygon}}"

    def _write_csv(self, name: str, ring: list[tuple[float, float]] | None) -> Path:
        path = self.root / name
        geo = self._poi(ring) if ring is not None else ""
        path.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id;geoData\n"
            f'"ЗИ/002/3.3/1667";"гробом в землю";"да";"";"Алексеевское";"2606331479";"{geo}"\n',
            encoding="utf-8",
        )
        return path

    def _stored_ring(self) -> list[tuple[float, float]] | None:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT ring FROM plot_geometry WHERE global_id = 2606331479"
            ).fetchone()
        finally:
            conn.close()
        return decode_ring(row[0]) if row else None

    def _assert_ring_close(self, got, expected) -> None:
        self.assertEqual(len(got), len(expected))
        for (lon, lat), (elon, elat) in zip(got, expected):
            self.assertAlmostEqual(lon, elon, delta=1e-7)
            self.assertAlmostEqual(lat, elat, delta=1e-7)

    def test_encode_decode_roundtrip_is_compact(self) -> None:
        """Кодирование без потерь сверх 1e-7° и укладывается в ~20–30 байт."""
        blob = encode_ring(self.RING)
        self.assertLessEqual(len(blob), 30)
        self._assert_ring_close(decode_ring(blob), self.RING)
        west = [(-0.1, -51.5), (-0.1000001, -51.5000002), (-0.09, -51.49)]
        self._assert_ring_close(decode_ring(encode_ring(west)), west)

    def test_broken_blob_and_short_ring_raise(self) -> None:
        """Обрезанные данные и кольцо меньше трёх вершин — ошибка, а не тихий мусор."""
        blob = encode_ring(self.RING)
        with self.assertRaises(ValueError):
            decode_ring(blob[:-1])
        with self.assertRaises(ValueError):
            encode_ring(self.RING[:2])

    def test_plot_geometry_ring_formats(self) -> None:
        """Polygon (dict и строка POI), MultiPolygon (наибольший), Point и мусор."""
        closed = [list(pt) for pt in [*self.RING, self.RING[0]]]
        poly = {"type": "Polygon", "coordinates": [closed]}
        self.assertEqual(extract_plot_geometry(poly).ring, self.RING)
        self.assertEqual(extract_plot_geometry(self._poi(self.RING)).ring, self.RING)

        small = [[37.0, 55.0], [37.00001, 55.0], [37.0, 55.00001], [37.0, 55.0]]
        multi = {"type": "MultiPolygon", "coordinates": [[small], [closed]]}
        big = [[37.0, 55.0], [37.001, 55.0], [37.0, 55.001], [37.0, 55.0]]
        multi_big_first = {"type": "MultiPolygon", "coordinates": [[big], [closed]]}
        self.assertEqual(extract_plot_geometry(multi).ring, self.RING)
        self.assertEqual(len(extract_plot_geometry(multi_big_first).ring), 3)

        point = {"type": "Point", "coordinates": [37, 55]}
        degenerate = {"type": "Polygon", "coordinates": [[[1, 2]]]}
        self.assertIsNone(extract_plot_geometry(point).ring)
        self.assertIsNone(extract_plot_geometry(degenerate).ring)
        self.assertIsNone(extract_plot_geometry("").ring)
        self.assertIsNone(extract_plot_geometry(None).ring)

    def test_xml_flat_geodata_is_imported(self) -> None:
        """XML data.mos.ru: windows-1251, XML 1.1, плоский список <coordinates> в geoData."""
        closed = [*self.RING, self.RING[0]]
        coords = "".join(
            f"<coordinates>{lon}</coordinates><coordinates>{lat}</coordinates>"
            for lon, lat in closed
        )
        xml_text = (
            '<?xml version="1.1" encoding="windows-1251"?><catalog><array><item>'
            "<PlaceNumber>ЗИ/002/3.3/1667</PlaceNumber><GraveType>урной в землю</GraveType>"
            "<HasTombstone>да</HasTombstone>"
            "<Inscription><Inscription>Щукина Людмила Александровна,16.03.1954,18.12.2015"
            "</Inscription></Inscription>"
            "<Cemetery>Алексеевское</Cemetery><global_id>2606331479</global_id>"
            f"<geoData>{coords}<type>Polygon</type></geoData><geodata_center></geodata_center>"
            "</item></array></catalog>"
        )
        xml_path = self.root / "data-64023-2025-01-05.xml"
        xml_path.write_bytes(xml_text.encode("cp1251"))

        import_file(xml_path, self.db_path)
        self._assert_ring_close(self._stored_ring(), self.RING)
        plot = search_plots(self.db_path, SearchQuery(global_id=2606331479)).results[0]
        self.assertAlmostEqual(plot.lon, 37.646267, delta=1e-6)
        self.assertAlmostEqual(plot.lat, 55.817819, delta=1e-6)
        self.assertGreater(plot.area, 0)

    def test_xml_geo_obj_splits_rings_and_rejects_garbage(self) -> None:
        """Плоские кольца режутся по точке замыкания; нечётное число чисел — не геометрия."""
        import xml.etree.ElementTree as ET

        from src.importer import _xml_geo_to_obj

        def geo(values: list[float], gtype: str) -> ET.Element:
            body = "".join(f"<coordinates>{v}</coordinates>" for v in values)
            return ET.fromstring(f"<geoData>{body}<type>{gtype}</type></geoData>")

        sq = [0, 0, 1, 0, 1, 1, 0, 1, 0, 0]
        tri = [5, 5, 6, 5, 5, 6, 5, 5]
        multi = _xml_geo_to_obj(geo(sq + tri, "MultiPolygon"))
        self.assertEqual(len(multi["coordinates"]), 2)
        self.assertEqual(multi["coordinates"][1][0][0], [5.0, 5.0])
        # Кольцо внутри внешнего — дыра того же полигона, а не отдельный полигон
        big = [0, 0, 4, 0, 4, 4, 0, 4, 0, 0]
        hole = [1, 1, 2, 1, 2, 2, 1, 2, 1, 1]
        holed = _xml_geo_to_obj(geo(big + hole + tri, "MultiPolygon"))
        self.assertEqual([len(p) for p in holed["coordinates"]], [2, 1])
        self.assertEqual(holed["coordinates"][0][1][0], [1.0, 1.0])
        # Дыра, касающаяся внешнего кольца вершиной, — тоже дыра
        touching = [4, 2, 3, 3, 3, 1, 4, 2]
        self.assertEqual(
            [len(p) for p in _xml_geo_to_obj(geo(big + touching, "MultiPolygon"))["coordinates"]],
            [2],
        )
        # Соседняя (общее ребро), совпадающая и пересекающая части — отдельные полигоны
        neighbour = [0, 0, -3, 0, -3, 3, 0, 3, 0, 0]
        overlap = [3, 3, 6, 3, 6, 6, 3, 6, 3, 3]
        for other in (neighbour, big, overlap):
            parts = _xml_geo_to_obj(geo(big + other, "MultiPolygon"))["coordinates"]
            self.assertEqual([len(p) for p in parts], [1, 1])
        # Остров внутри дыры — отдельный полигон
        island = [1.2, 1.2, 1.8, 1.2, 1.8, 1.8, 1.2, 1.8, 1.2, 1.2]
        parts = _xml_geo_to_obj(geo(big + hole + island, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p) for p in parts], [2, 1])
        # Кольцо, вершины которого внутри вогнутого внешнего, а ребро выходит наружу, — не дыра
        u_shape = [0, 0, 3, 0, 3, 3, 2, 3, 2, 1, 1, 1, 1, 3, 0, 3, 0, 0]
        bridge = [0.5, 2, 2.5, 2, 2.5, 2.5, 0.5, 2.5, 0.5, 2]
        parts = _xml_geo_to_obj(geo(u_shape + bridge, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p) for p in parts], [1, 1])
        # Треугольник в вырезе Г-образной дыры лежит вне её: это вторая дыра, а не остров
        frame = [0, 0, 10, 0, 10, 10, 0, 10, 0, 0]
        l_hole = [1, 1, 5, 1, 5, 3, 3, 3, 3, 5, 1, 5, 1, 1]
        notch = [3, 3, 5, 3, 3, 5, 3, 3]
        parts = _xml_geo_to_obj(geo(frame + l_hole + notch, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p) for p in parts], [3])
        # Вершина дыры на наклонном ребре, округлённая до 1e-9°, — на границе, а не снаружи
        outer = [37.646462030, 55.817170187, 37.646449234, 55.817172472,
                 37.646446949, 55.817159676, 37.646459745, 55.817157391,
                 37.646462030, 55.817170187]
        t_hole = [37.646454148, 55.817171595, 37.646452107, 55.817167557,
                  37.646454667, 55.817167101, 37.646454148, 55.817171595]
        parts = _xml_geo_to_obj(geo(outer + t_hole, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p) for p in parts], [2])
        # nan / inf — геометрии нет, импорт не падает
        for bad in ("nan", "inf", "1e999"):
            self.assertIsNone(_xml_geo_to_obj(geo([0, 0, 1, 0, bad, 1, 0, 0], "Polygon")), bad)
        # Вырожденное кольцо A, B, A не поглощает следующее кольцо
        degenerate = [37.6, 55.8, 37.61, 55.8, 37.6, 55.8]
        square = [37.7, 55.9, 37.7001, 55.9, 37.7001, 55.9001, 37.7, 55.9001, 37.7, 55.9]
        parts = _xml_geo_to_obj(geo(degenerate + square, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p[0]) for p in parts], [5])
        # Задвоенная замыкающая вершина не начинает лишнее кольцо
        doubled = square + [37.7, 55.9]
        far = [37.8, 55.9, 37.8001, 55.9, 37.8001, 55.9001, 37.8, 55.9]
        parts = _xml_geo_to_obj(geo(doubled + far, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p[0]) for p in parts], [5, 4])
        self.assertEqual(parts[1][0][0], [37.8, 55.9])
        # Части, касающиеся в замыкающей вершине: следующее кольцо начинается с неё же
        touching_parts = [0, 0, 1, 0, 1, 1, 0, 0, 0, 0, -1, 0, -1, -1, 0, 0]
        parts = _xml_geo_to_obj(geo(touching_parts, "MultiPolygon"))["coordinates"]
        self.assertEqual([len(p[0]) for p in parts], [4, 4])

        poly = _xml_geo_to_obj(geo(sq + tri, "Polygon"))
        self.assertEqual(len(poly["coordinates"]), 2)
        self.assertEqual(_xml_geo_to_obj(geo([37, 55], "Point"))["coordinates"], [37.0, 55.0])
        self.assertIsNone(_xml_geo_to_obj(geo([37, 55, 38], "Polygon")))
        self.assertIsNone(_xml_geo_to_obj(geo([], "Polygon")))

    def test_out_of_range_coordinates_mean_no_geometry(self) -> None:
        """NaN, Infinity и 1e308 в geoData / geodata_center: геометрии нет, импорт не падает."""
        good = [[37.6, 55.8], [37.6001, 55.8], [37.6001, 55.8001], [37.6, 55.8]]
        bad_rings = [
            [[37.6, 55.8], [float("inf"), 55.8], [37.7, 55.9], [37.6, 55.8]],
            [[37.6, 55.8], [float("nan"), 55.8], [37.7, 55.9], [37.6, 55.8]],
            [[37.6, 55.8], [1e308, 55.8], [37.7, 55.9], [37.6, 55.8]],
        ]
        records = [
            {
                "global_id": 9300001 + i,
                "Cemetery": "Введенское",
                "PlaceNumber": f"ЗИ/005/1/{i}",
                "geoData": {"type": "Polygon", "coordinates": [ring]},
            }
            for i, ring in enumerate(bad_rings)
        ]
        records.append(
            {
                "global_id": 9300010,
                "Cemetery": "Введенское",
                "PlaceNumber": "ЗИ/005/1/10",
                "geoData": {"type": "Polygon", "coordinates": [good]},
                "geodata_center": {"type": "Point", "coordinates": [float("inf"), float("nan")]},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "geo_2025-01-01.json"
            src.write_text(json.dumps(records), encoding="utf-8")
            db_path = Path(tmp) / "geo.db"
            import_file(src, db_path)
            conn = sqlite3.connect(db_path)
            rows = dict(
                (gid, (lon, lat))
                for gid, lon, lat in conn.execute("SELECT global_id, lon, lat FROM plots")
            )
            rings = {gid for (gid,) in conn.execute("SELECT global_id FROM plot_geometry")}
            conn.close()
        for i in range(len(bad_rings)):
            self.assertEqual(rows[9300001 + i], (None, None))
            self.assertNotIn(9300001 + i, rings)
        # Повреждённый центр игнорируется, координаты берутся из контура
        lon, lat = rows[9300010]
        self.assertAlmostEqual(lon, 37.60005, places=4)
        self.assertAlmostEqual(lat, 55.80005, places=4)
        self.assertIn(9300010, rings)

    def test_import_merge_follows_freshness_rules(self) -> None:
        """Контур сливается по тем же правилам, что lon/lat/area."""
        shifted = [(lon + 0.00001, lat) for lon, lat in self.RING]
        no_geo_new = self._write_csv("dump_2025-01-01.csv", None)
        old_geo = self._write_csv("dump_2024-01-01.csv", self.RING)
        new_geo = self._write_csv("dump_2026-01-01.csv", shifted)

        # Свежий источник без контура, затем старый с контуром — старый дополняет пустое.
        import_file(no_geo_new, self.db_path)
        self.assertIsNone(self._stored_ring())
        st = import_file(old_geo, self.db_path)
        self.assertEqual(st.plots_updated, 1)
        self._assert_ring_close(self._stored_ring(), self.RING)

        # Ещё более свежий источник с другим контуром — перезаписывает.
        import_file(new_geo, self.db_path)
        self._assert_ring_close(self._stored_ring(), shifted)

        # Повторный импорт старого — контур не трогает и обновлений не считает.
        st = import_file(old_geo, self.db_path)
        self.assertEqual(st.plots_updated, 0)
        self._assert_ring_close(self._stored_ring(), shifted)

        # Очистка базы удаляет и контуры.
        clear_db(self.db_path)
        self.assertIsNone(self._stored_ring())

    def test_geometry_api_and_map_page(self) -> None:
        """/api/cemetery/<id>/geometry отдаёт контуры (gzip), страница карты и Leaflet раздаются."""
        csv_path = self.root / "dump_2025-01-01.csv"
        csv_path.write_text(
            "PlaceNumber;GraveType;HasTombstone;Inscription;Cemetery;global_id;geoData\n"
            f'"ЗИ/002/3.3/1667";"урной в землю";"да";"Inscription:Щукина Людмила,1954,2015";'
            f'"Алексеевское";"2606331479";"{self._poi(self.RING)}"\n'
            '"ЗИ/002/3.3/1668";"колумбарий";"нет";"";"Алексеевское";"2606331480";""\n',
            encoding="utf-8",
        )
        import_file(csv_path, self.db_path)
        # База старой версии: таблицы контуров нет — сервер создаёт её при запуске.
        old_db = self.root / "old.db"
        shutil.copy(self.db_path, old_db)
        conn = sqlite3.connect(old_db)
        conn.execute("DROP TABLE plot_geometry")
        conn.commit()
        conn.close()

        def fetch_geometry(base: str, cid: int) -> dict:
            req = urllib.request.Request(
                f"{base}/api/cemetery/{cid}/geometry",
                headers={"Accept-Encoding": "gzip"},
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                return json.loads(gzip.decompress(resp.read()).decode("utf-8"))

        for db, expected_rings in ((self.db_path, 1), (old_db, 0)):
            srv = create_http_server(db, host="127.0.0.1", port=0)
            host, port = srv.server_address[:2]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://{host}:{port}"
                cid = json.loads(urllib.request.urlopen(f"{base}/api/meta").read())[
                    "cemeteries"
                ][0]["id"]
                data = fetch_geometry(base, cid)
                self.assertEqual(data["name"], "Алексеевское")
                self.assertEqual(data["plots_total"], 2)
                self.assertEqual(len(data["gid"]), expected_rings)
                if expected_rings:
                    self.assertEqual(data["gid"], [2606331479])
                    self.assertEqual(data["number"], ["1667"])
                    self.assertEqual(data["sections"], ["3.3"])
                    blob = base64.b64decode(data["rings"])
                    self.assertEqual(len(blob), data["ring_len"][0])
                    self._assert_ring_close(decode_ring(blob), self.RING)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/cemetery/999999/geometry")
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()

                with urllib.request.urlopen(f"{base}/map") as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("/static/map.js", html)
                self.assertNotIn("{{APP_VERSION}}", html)
                for path in (
                    "/static/map.js",
                    "/static/map.css",
                    "/static/vendor/leaflet/leaflet.js",
                    "/static/vendor/leaflet/leaflet.css",
                    "/static/vendor/leaflet/images/layers.png",
                ):
                    with urllib.request.urlopen(f"{base}{path}") as resp:
                        self.assertEqual(resp.status, 200, path)
            finally:
                srv.shutdown()
                srv.server_close()



class PlotMetricsTest(unittest.TestCase):
    """Площадь и центр участка: точность, невыпуклые, самопересекающиеся, дыры, MultiPolygon."""

    LON0, LAT0 = 37.6, 55.8
    KX, KY = geometry.meters_per_degree(55.8)

    def _deg(self, pts: list[tuple[float, float]]) -> list[list[float]]:
        """Точки в метрах от (LON0, LAT0) → замкнутое кольцо [lon, lat] в градусах.

        Первая точка должна быть (0, 0): проекция строится от первой вершины.
        """
        ring = [[self.LON0 + x / self.KX, self.LAT0 + y / self.KY] for x, y in pts]
        return [*ring, ring[0]]

    def _m(self, lon: float, lat: float) -> tuple[float, float]:
        """Градусы → метры от (LON0, LAT0)."""
        return (lon - self.LON0) * self.KX, (lat - self.LAT0) * self.KY

    def _polygon(self, *rings: list[tuple[float, float]]) -> dict:
        return {"type": "Polygon", "coordinates": [self._deg(r) for r in rings]}

    @staticmethod
    def _in_rect(pt: tuple[float, float], x0: float, y0: float, x1: float, y1: float) -> bool:
        return x0 < pt[0] < x1 and y0 < pt[1] < y1

    def test_small_area_is_exact(self) -> None:
        """Площадь участка 0,7 × 0,7 м считается без потери точности в больших числах."""
        geo = self._polygon([(0, 0), (0.7, 0), (0.7, 0.7), (0, 0.7)])
        part = geometry._Part(geometry._polygons(geo)[0])
        self.assertAlmostEqual(part.area, 0.49, delta=1e-9)
        self.assertEqual(extract_plot_geometry(geo).area, 0.49)

    def test_area_real_plot_matches_geodesic(self) -> None:
        """Участок 2606333301: старый расчёт (шнурок в абсолютных метрах, градус широты
        111 132,92 м) давал 6,94 м², геодезическая площадь WGS84 (pyproj) — 6,9586 м²."""
        geo = {"type": "Polygon", "coordinates": [[
            [37.6462731, 55.8182865], [37.6462342, 55.8182895],
            [37.646241, 55.8183149], [37.64628, 55.8183111], [37.6462731, 55.8182865],
        ]]}
        self.assertEqual(extract_plot_geometry(geo).area, 6.96)

    def test_meters_per_degree_matches_geodesic(self) -> None:
        """Длины градуса на широте Москвы совпадают с геодезическими WGS84 (pyproj) до 1e-6."""
        for lat, per_lon, per_lat in ((55.2, 63675.419, 111327.210), (55.75, 62794.933, 111337.277), (56.0, 62392.771, 111341.829)):
            got_lon, got_lat = geometry.meters_per_degree(lat)
            self.assertAlmostEqual(got_lon / per_lon, 1, delta=1e-6)
            self.assertAlmostEqual(got_lat / per_lat, 1, delta=1e-6)

    def test_center_is_area_centroid_not_vertex_mean(self) -> None:
        """Г-образный участок: центр — центроид по площади, а не среднее вершин."""
        # Г: квадрат 4×4 без верхнего правого квадрата 2×2; центроид (5/3, 5/3) внутри
        geo = self._polygon([(0, 0), (4, 0), (4, 2), (2, 2), (2, 4), (0, 4)])
        lon, lat, area = extract_plot_geometry(geo)[:3]
        x, y = self._m(lon, lat)
        self.assertAlmostEqual(x, 5 / 3, delta=1e-6)
        self.assertAlmostEqual(y, 5 / 3, delta=1e-6)
        self.assertEqual(area, 12.0)

    def test_center_outside_shape_moves_inside(self) -> None:
        """П-образный участок: центроид в вырезе, центр — внутри фигуры."""
        # П: 6×6, вырез 2×4 снизу посередине; центроид (3; 92/28 ≈ 3,29) попадает в вырез
        geo = self._polygon([(0, 0), (2, 0), (2, 4), (4, 4), (4, 0), (6, 0), (6, 6), (0, 6)])
        lon, lat, area = extract_plot_geometry(geo)[:3]
        pt = self._m(lon, lat)
        self.assertEqual(area, 28.0)
        self.assertFalse(self._in_rect(pt, 2, 0, 4, 4), pt)
        self.assertTrue(
            self._in_rect(pt, 0, 0, 2, 6) or self._in_rect(pt, 4, 0, 6, 6) or self._in_rect(pt, 0, 4, 6, 6),
            pt,
        )
        # Центр на горизонтали центроида, если она пересекает фигуру
        self.assertAlmostEqual(pt[1], 92 / 28, delta=1e-6)

    def test_widest_segment_is_chosen(self) -> None:
        """Центроид в вырезе: центр — середина более широкого отрезка на его горизонтали."""
        # 6×6 с вырезом x ∈ [2; 3,5], y ∈ [0; 4]: центроид (3,05; 3,2) в вырезе, на y = 3,2
        # отрезки [0; 2] и [3,5; 6] — шире правый
        geo = self._polygon([(0, 0), (2, 0), (2, 4), (3.5, 4), (3.5, 0), (6, 0), (6, 6), (0, 6)])
        x, y = self._m(*extract_plot_geometry(geo)[:2])
        self.assertAlmostEqual(x, 4.75, delta=1e-6)
        self.assertAlmostEqual(y, 3.2, delta=1e-6)

    def _assert_well_inside(self, geo: dict, lon: float, lat: float) -> None:
        """Центр внутри фигуры и не ближе CENTER_MARGIN_M к её границе."""
        part = geometry._Part(geometry._polygons(geo)[0])
        pt = ((lon - part.lon0) * part.kx, (lat - part.lat0) * part.ky)
        self.assertTrue(geometry._inside(pt, part.rings), pt)
        self.assertGreaterEqual(geometry._boundary_distance(pt, part.rings), geometry.CENTER_MARGIN_M, pt)

    def test_real_bowtie_center_is_not_on_crossing(self) -> None:
        """Участок 2755593621 («бабочка»): центроид — точка пересечения, центр — внутри крыла."""
        geo = {"type": "Polygon", "coordinates": [[
            [37.455116356, 55.658520828], [37.45514814, 55.658520875],
            [37.455116281, 55.658537], [37.455148065, 55.658537047],
            [37.455116356, 55.658520828],
        ]]}
        result = extract_plot_geometry(geo)
        self.assertGreater(result.area, 1.5)
        self._assert_well_inside(geo, result.lon, result.lat)

    def test_figure_eight_center_is_not_on_pinch(self) -> None:
        """«Восьмёрка», касающаяся себя в вершине: центр не в точке касания."""
        geo = self._polygon([(0, 0), (2, 2), (4, 0), (4, 4), (2, 2), (0, 4)])
        result = extract_plot_geometry(geo)
        self.assertEqual(result.area, 8.0)
        self._assert_well_inside(geo, result.lon, result.lat)

    def test_figure_eight_with_horizontal_edges(self) -> None:
        """«Восьмёрка» из двух треугольников с горизонтальными основаниями: центр — в
        середине полосы одного из них, а не на точке касания или основании."""
        geo = self._polygon([(0, 0), (2, 0), (1, 1), (2, 2), (0, 2), (1, 1)])
        result = extract_plot_geometry(geo)
        self.assertEqual(result.area, 2.0)
        self._assert_well_inside(geo, result.lon, result.lat)

    def test_degenerate_threshold(self) -> None:
        """Часть не больше MIN_AREA_M2 — среднее вершин; чуть больше — точка внутри фигуры,
        хотя площадь после округления до 0,01 м² равна 0 и не хранится."""
        # Треугольник 1 мм × 1 мм: 0,5 мм² ≤ 1 мм² — вырожден
        tiny = self._polygon([(0, 0), (0.001, 0), (0, 0.001)])
        result = extract_plot_geometry(tiny)
        self.assertIsNone(result.area)
        x, y = self._m(result.lon, result.lat)
        self.assertAlmostEqual(x, 0.001 / 3, delta=1e-9)  # среднее вершин = центроид треугольника
        # Г-образный уголок 3 × 3 мм без квадрата 2 × 2 мм: 5 мм² — не вырожден, площадь 0,00
        corner = self._polygon([(0, 0), (0.003, 0), (0.003, 0.001), (0.001, 0.001), (0.001, 0.003), (0, 0.003)])
        result = extract_plot_geometry(corner)
        self.assertIsNone(result.area)
        x, y = self._m(result.lon, result.lat)
        # Не среднее вершин (≈ 1,33 мм; 1,33 мм — вне уголка), а точка внутри фигуры
        # (запаса 1 см у миллиметровой фигуры нет, поэтому точка не обязательно центроид)
        self.assertTrue(self._in_rect((x, y), 0, 0, 0.003, 0.001) or self._in_rect((x, y), 0, 0, 0.001, 0.003), (x, y))

    def test_short_ring_gives_center_only(self) -> None:
        """Кольцо из двух точек — не контур, но центр (среднее вершин) у участка есть."""
        geo = {"type": "Polygon", "coordinates": [[[37.0, 55.0], [37.2, 55.4], [37.0, 55.0]]]}
        self.assertEqual(tuple(extract_plot_geometry(geo)), (37.1, 55.2, None, None))

    def test_short_ring_center_same_in_xml_and_json(self) -> None:
        """Кольцо из одной-двух точек даёт один и тот же центр в XML (плоский список) и JSON."""
        import xml.etree.ElementTree as ET

        from src.importer import _xml_geo_to_obj

        def xml(points: list[list[float]], gtype: str) -> dict:
            body = "".join(f"<coordinates>{v}</coordinates>" for pt in points for v in pt)
            return _xml_geo_to_obj(ET.fromstring(f"<geoData>{body}<type>{gtype}</type></geoData>"))

        a, b, c, d = [37.0, 55.0], [37.2, 55.4], [38.0, 56.0], [38.2, 56.4]
        cases = [
            ("Polygon", [a, b, a], [[a, b, a]]),
            ("Polygon", [a, b], [[a, b]]),
            ("Polygon", [a, a, b, a], [[a, a, b, a]]),  # XML склеивает задвоенную вершину
            ("Polygon", [a], [[a]]),
            ("MultiPolygon", [a, b, a, c, d, c], [[[a, b, a]], [[c, d, c]]]),
            ("Polygon", [a, b, a, c], [[a, b, a, c]]),  # три разные вершины: вырожденный контур
        ]
        for gtype, flat, nested in cases:
            from_xml = extract_plot_geometry(xml(flat, gtype))
            from_json = extract_plot_geometry({"type": gtype, "coordinates": nested})
            self.assertEqual(tuple(from_xml), tuple(from_json), (gtype, flat))
            self.assertIsNotNone(from_xml.lon, (gtype, flat))
            self.assertIsNone(from_xml.area)
        # Короткое кольцо рядом с настоящим — шум: контур, площадь и центр — по настоящему,
        # даже если в JSON короткое кольцо записано внешним
        square = [[37.0, 55.0], [37.001, 55.0], [37.001, 55.001], [37.0, 55.001], [37.0, 55.0]]
        for gtype, flat, nested in (
            ("Polygon", [a, b, a, *square], [[a, b, a], square]),
            ("Polygon", [*square, a, b, a], [square, [a, b, a]]),
            ("MultiPolygon", [a, b, a, *square], [[[a, b, a]], [square]]),
        ):
            from_xml = extract_plot_geometry(xml(flat, gtype))
            from_json = extract_plot_geometry({"type": gtype, "coordinates": nested})
            self.assertEqual(from_xml[:3], from_json[:3], (gtype, flat))
            self.assertEqual(len(from_json.ring), 4)
            self.assertGreater(from_json.area, 0)
            self.assertAlmostEqual(from_json.lon, 37.0005, delta=1e-9)

    def test_junk_geometry_does_not_raise(self) -> None:
        """Мусор в geoData не ломает extract_plot_geometry: геометрии просто нет."""
        junk = [
            {"type": "Polygon", "coordinates": [[{"a": 1}, [1, 2], [3, 4], [5, 6]]]},
            {"type": "Polygon", "coordinates": [[[10**400, 1], [1, 2], [3, 4]]]},
            {"type": "Point", "coordinates": [10**400, 1]},
            "{coordinates=[[[" + "9" * 5000 + ", 1], [1, 2], [3, 4]]], type=Polygon}",
            '{"type": "Polygon", "coordinates": [[[' + "9" * 5000 + ', 1], [1, 2], [3, 4]]]}',
        ]
        for geo in junk:
            self.assertEqual(tuple(extract_plot_geometry(geo, geo)), (None, None, None, None))

    def test_huge_self_intersecting_ring_is_bounded(self) -> None:
        """Кольцо из сотен вершин со самопересечениями считается без кубического времени."""
        n = 1000
        ring = [((k * 7919 % n) / 10, (k * 104729 % n) / 10) for k in range(n)]
        geo = self._polygon([(0, 0), *ring[1:]])
        self.assertFalse(geometry._Part(geometry._polygons(geo)[0]).exact)
        started = time.monotonic()
        result = extract_plot_geometry(geo)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNotNone(result.lon)

    def test_self_intersecting_bowtie(self) -> None:
        """«Бабочка» (вершины прямоугольника крест-накрест): площадь нарисованной фигуры."""
        # Как участок 2755593621: два треугольника по 1 м², знаковая площадь гасится в 0
        geo = self._polygon([(0, 0), (4, 0), (0, 1), (4, 1)])
        lon, lat, area = extract_plot_geometry(geo)[:3]
        self.assertEqual(area, 2.0)
        x, y = self._m(lon, lat)
        # Строго внутри одного из треугольников: полуширина на высоте y — 4·|y − 0,5|
        self.assertTrue(0 < y < 1 and abs(x - 2) < 4 * abs(y - 0.5), (x, y))

    def test_hole_is_subtracted(self) -> None:
        """Дыра вычитается из площади, центр в неё не попадает."""
        outer = [(0, 0), (10, 0), (10, 10), (0, 10)]
        hole = [(1, 1), (5, 1), (5, 9), (1, 9)]
        lon, lat, area = extract_plot_geometry(self._polygon(outer, hole))[:3]
        self.assertEqual(area, 68.0)
        pt = self._m(lon, lat)
        self.assertFalse(self._in_rect(pt, 1, 1, 5, 9), pt)
        # Центроид ((500 − 96) / 68 ≈ 5,94; 5) — справа от дыры, внутри фигуры
        self.assertAlmostEqual(pt[0], (100 * 5 - 32 * 3) / 68, delta=1e-6)
        self.assertAlmostEqual(pt[1], 5, delta=1e-6)

    def test_multipolygon_center_and_ring_from_same_largest_part(self) -> None:
        """MultiPolygon: центр и контур — из наибольшей по площади части (с учётом дыр)."""
        ring_hole = [
            self._deg([(0, 0), (10, 0), (10, 10), (0, 10)]),
            self._deg([(0.5, 0.5), (9.5, 0.5), (9.5, 9.5), (0.5, 9.5)]),
        ]
        # Вторая часть 5×5 = 25 м² больше первой: 100 − 81 = 19 м², хотя внешнее кольцо меньше
        solid = [[[self.LON0 + (20 + x) / self.KX, self.LAT0 + y / self.KY] for x, y in pts]
                 for pts in [[(0, 0), (5, 0), (5, 5), (0, 5), (0, 0)]]]
        geo = {"type": "MultiPolygon", "coordinates": [ring_hole, solid]}
        result = extract_plot_geometry(geo)
        self.assertEqual(result.area, 44.0)
        x, y = self._m(result.lon, result.lat)
        self.assertAlmostEqual(x, 22.5, delta=1e-6)
        self.assertAlmostEqual(y, 2.5, delta=1e-6)
        self.assertEqual(len(result.ring), 4)
        self.assertAlmostEqual(self._m(*result.ring[0])[0], 20, delta=1e-6)

    def test_degenerate_center_ignores_repeated_vertices(self) -> None:
        """Центр вырожденной части — среднее различных вершин: повторы на него не влияют."""
        geo = self._polygon([(0, 0), (1, 0), (1, 0), (3, 0), (2, 0)])
        result = extract_plot_geometry(geo)
        self.assertIsNone(result.area)
        self.assertAlmostEqual(self._m(result.lon, result.lat)[0], 1.5, delta=1e-6)

    def test_degenerate_polygon(self) -> None:
        """Вырожденный контур: площади нет, центр — среднее вершин, контур сохраняется."""
        geo = self._polygon([(0, 0), (1, 0), (3, 0), (2, 0)])
        result = extract_plot_geometry(geo)
        self.assertIsNone(result.area)
        self.assertAlmostEqual(self._m(result.lon, result.lat)[0], 1.5, delta=1e-6)
        self.assertEqual(len(result.ring), 4)

    def test_center_point_is_not_rounded(self) -> None:
        """geodata_center и Point хранятся как есть; округление — только в ссылках."""
        center = {"type": "Point", "coordinates": [37.123456789, 55.987654321]}
        self.assertEqual(extract_plot_geometry(None, center)[:2], (37.123456789, 55.987654321))
        self.assertEqual(extract_plot_geometry(center)[:2], (37.123456789, 55.987654321))
        self.assertEqual(format_coord(37.123456789), "37.123457")
        ya_url, _ = build_urls(1, 37.123456789, 55.987654321)
        self.assertEqual(
            ya_url,
            "https://yandex.ru/maps/?ll=37.123457%2C55.987654&lang=ru&mode=search&text=55.987654%2C37.123457&z=17",
        )

    def test_trapezoids_match_shoelace_on_simple_rings(self) -> None:
        """Разбиение на трапеции даёт те же площадь и центроид, что формула Гаусса."""
        for n in range(3, 30):
            # Звёздчатый (простой, невыпуклый) многоугольник с радиусами 1..3 м
            ring = [
                (
                    (1 + (k * 7919 % 13) / 6) * math.cos(2 * math.pi * k / n),
                    (1 + (k * 7919 % 13) / 6) * math.sin(2 * math.pi * k / n),
                )
                for k in range(n)
            ]
            self.assertTrue(geometry._is_simple(ring))
            a, mx, my = geometry._ring_moments(ring)
            ta = tx = ty = 0.0
            for t in geometry._trapezoids([ring]):
                da, dx, dy = geometry._trapezoid_moments(t)
                ta, tx, ty = ta + da, tx + dx, ty + dy
            self.assertAlmostEqual(ta, a, delta=1e-9 * a)
            self.assertAlmostEqual(tx / ta, mx / a, delta=1e-9)
            self.assertAlmostEqual(ty / ta, my / a, delta=1e-9)


class TextCleanupTest(unittest.TestCase):
    """Невидимые символы, латинские двойники и дореформенная орфография."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "clean.db"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_clean_text(self) -> None:
        """Невидимые символы удаляются, любые пробелы — обычные одиночные."""
        self.assertEqual(clean_text("Панкратов *\u00a0 Григорьевич"), "Панкратов * Григорьевич")
        self.assertEqual(clean_text("Ива\u00adнов\u200d \ufeffПётр\u200e"), "Иванов Пётр")
        self.assertEqual(clean_text("Иванов\u200bПётр"), "Иванов Пётр")
        self.assertEqual(clean_text("  гробом\tв\u2009землю\x00 "), "гробом в землю")
        self.assertEqual(clean_text("Кокорин(а) А  В"), "Кокорин(а) А В")
        self.assertEqual(clean_text("№ РД/002"), "№ РД/002")

    def test_fix_mixed_script_words(self) -> None:
        """Латинские двойники меняются только в словах, где есть кириллица."""
        cases = {
            "Cергей Артeмов": "Сергей Артемов",
            "Гераcимовна": "Герасимовна",
            "Василiй": "Василій",
            "Jоаннъ": "Іоаннъ",
            "CАИДОВИЧ": "САИДОВИЧ",
            "Пуzкова": "Пуzкова",
            "John Smith, Иванов": "John Smith, Иванов",
            "Анатолїа": "Анатолїа",
            "Бедретдинов Заhир": "Бедретдинов Заһир",
            "Hикитин": "Никитин",
            "Р*даков Iwанн Симеwнович": "Р*даков Іѡанн Симеѡнович",
            "Марbя Андреевна": "Марья Андреевна",
            # иностранные слова с вкраплением кириллицы переводятся в латиницу
            "Jenny Koggе": "Jenny Kogge",
            "Czerniewska Walenсina": "Czerniewska Walencina",
            "Viгgilio": "Virgilio",
            # латинских букв больше — латиница, даже если они все похожи на русские
            "Mеxico Tоkyo": "Mexico Tokyo",
            # отдельная латинская буква в русской строке без латинских слов
            "Строковская E М,год 1894": "Строковская Е М,год 1894",
            "Грязнов А. C.,31.12.1926": "Грязнов А. С.,31.12.1926",
            "Похоронен c женой": "Похоронен с женой",
            # ... но не римская цифра, не буква в номере и не инициал в латинской строке
            "МЗГИ -73 882 - I": "МЗГИ -73 882 - I",
            "СП|144|25a 1 19|0001": "СП|144|25a 1 19|0001",
            "Pilar Larasa A*raz, Иванов": "Pilar Larasa A*raz, Иванов",
            # строчные t, m внутри русского слова; латинское большинство — латиница
            "Пеtров Маmонтов": "Петров Мамонтов",
            "Tоmas": "Tomas",
            "Иванов b": "Иванов b",
            # неоднозначные слова не трогаются
            "Pelaбha": "Pelaбha",
            "Ш*мсен*nар": "Ш*мсен*nар",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(fix_mixed_script_words(raw), expected)

    def test_case_after_lookalike_fix(self) -> None:
        """Регистр ФИО правится и в словах с дореформенными буквами (примеры из реестра)."""
        from src.parser import clean_inscription_line

        cases = {
            "Казанцевъ Василiй iоаннович,10.03.1833,31.05.1908": "Казанцевъ Василій Іоаннович,10.03.1833,31.05.1908",
            "Хотьковский Феодор jоаннович,16.02.1857": "Хотьковский Феодор Іоаннович,16.02.1857",
            "Пѣтровъ ѳома Ильичъ": "Пѣтровъ Ѳома Ильичъ",
            "ІВАНОВЪ ѲЕДОРЪ ІОАННОВИЧЪ": "Івановъ Ѳедоръ Іоанновичъ",
            # «W» двойник только в нижнем регистре: исправляется после смены регистра
            "РЕДАКОВ ІWАНН СИМЕWНОВИЧ": "Редаков Іѡанн Симеѡнович",
            # римские цифры, в том числе кириллическими «І» и «Х», остаются заглавными
            "НИКОЛАЙ ІІ": "Николай ІІ",
            "КАРЛ ХІІ": "Карл ХІІ",
            "ПЕТР XІ": "Петр ХІ",
            "Людовик ХVІІІ": "Людовик ХVІІІ",
            "ЛЮДОВИК XIV": "Людовик XIV",
            # имена из «римских» букв — не цифры
            "MÜLLER LILLI": "Müller Lilli",
            # частица со знаками препинания вокруг — строчная
            "ИВАНОВА (УРОЖД. ПЕТРОВА) АННА": "Иванова (урожд. Петрова) Анна",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_inscription_line(raw), expected)
                # Повторная очистка ничего не меняет: иначе повторный импорт
                # каждый раз переписывал бы участок
                self.assertEqual(clean_inscription_line(expected), expected)

    def test_fold_for_search(self) -> None:
        """Дореформенные и церковнославянские написания сводятся к современным."""
        cases = {
            "Василій": "василий",
            "Василiй": "василий",
            "Іоаннъ": "иоанн",
            "Анатолїа": "анатолиа",
            "Ѳеодоръ Пѣтуховъ": "феодор петухов",
            "Мѵро": "миро",
            "Подъячев Пётр": "подъячев петр",
            "Петровъъ": "петров",
            "Маһмудов": "махмудов",
            "Іѡаннъ Симеѡновичъ": "иоанн симеонович",
            # Заглавные латинские двойники в запросе (у строчных m, t пар нет)
            "Mихаил Tарасов": "михаил тарасов",
            "Hиколай Bасильевич": "николай васильевич",
            "Иванов M.": "иванов м.",
            # Свёртка делает из кириллической буквы двойник латинской: слово
            # дочищается до одного алфавита за один вызов
            "aһmed": "axmed",
            "Koggѣ": "kogge",
            "Pelaбha": "pelaбha",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(fold_for_search(raw), expected)
                # Повторная свёртка ничего не меняет: иначе повторный импорт
                # считал бы такие строки устаревшими каждый раз
                self.assertEqual(fold_for_search(expected), expected)

    def _write_json(self, name: str, inscriptions: list[str], grave_type: str = "гробом в землю") -> Path:
        path = self.root / name
        path.write_text(
            json.dumps(
                [
                    {
                        "global_id": 9100001,
                        "Cemetery": "Ваганьковское\u00a0",
                        "PlaceNumber": "ЗИ/078/3/1\u200b",
                        "GraveType": grave_type,
                        "HasTombstone": "да",
                        "Inscription": [{"Inscription": line} for line in inscriptions],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return path

    def _find(self, fio: str) -> list[str]:
        res = search_plots(self.db_path, SearchQuery(person1=PersonFilter(fio=fio)))
        return [p.raw_line for r in res.results for p in r.persons if p.matched_p1]

    def test_import_cleans_and_search_folds(self) -> None:
        """В базу пишется чистый текст; поиск по современному написанию находит старое."""
        lines = [
            "Cергей Артeмов\u00a0Петрович,год 1900",
            "Родiоновъ Василiй,год 1910",
            "Jоаннъ Jосифовичъ",
            "Анатолїа",
        ]
        import_file(
            self._write_json("dump_2025-01-01.json", lines, grave_type="урной в\u00a0землю"),
            self.db_path,
        )
        plot = search_plots(self.db_path, SearchQuery(global_id=9100001)).results[0]
        self.assertEqual(plot.cemetery_name, "Ваганьковское")
        self.assertEqual(plot.place_number, "ЗИ/078/3/1")
        self.assertEqual(plot.grave_type, 3)
        self.assertEqual(
            [p.raw_line for p in plot.persons],
            [
                "Сергей Артемов Петрович,год 1900",
                "Родіоновъ Василій,год 1910",
                "Іоаннъ Іосифовичъ",
                "Анатолїа",
            ],
        )
        self.assertEqual(self._find("Сергей Артемов"), ["Сергей Артемов Петрович,год 1900"])
        # Заглавная латинская T в запросе, вставленном из другого источника
        self.assertEqual(
            self._find("Сергей Артемов ПЕTРОВИЧ"), ["Сергей Артемов Петрович,год 1900"]
        )
        self.assertEqual(self._find("Родионов Василий"), ["Родіоновъ Василій,год 1910"])
        self.assertEqual(self._find("Иоанн Иосифович"), ["Іоаннъ Іосифовичъ"])
        self.assertEqual(self._find('"Іоаннъ"'), ["Іоаннъ Іосифовичъ"])
        self.assertEqual(self._find("Анатолиа"), ["Анатолїа"])

    def test_reimport_upgrades_lines_from_old_versions(self) -> None:
        """Повторный импорт исправляет строки и поисковую форму, записанные старой версией."""
        lines = ["Cергей Артeмов,год 1900", "Іоаннъ Петровъ,год 1910"]
        path = self._write_json("dump_2025-01-01.json", lines)
        import_file(path, self.db_path)
        # Так эти строки записывала версия 0.2.2: текст как есть, поисковая форма без свёртки
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE persons SET raw_line = 'Cергей Артeмов,год 1900', fio_norm = 'cергей артeмов' "
            "WHERE raw_line LIKE 'Сергей%'"
        )
        # «і» не входила в [а-я], поэтому фамилией становилось «оаннъ»
        conn.execute(
            "UPDATE persons SET fio_norm = 'іоаннъ петровъ', surname = 'оаннъ', "
            "firstname = 'петровъ' WHERE raw_line LIKE 'Іоаннъ%'"
        )
        conn.execute("INSERT INTO persons_fts(persons_fts) VALUES ('rebuild')")
        conn.execute("INSERT INTO persons_trigram(persons_trigram) VALUES ('rebuild')")
        conn.commit()
        conn.close()
        self.assertEqual(self._find("Иоанн Петров"), [])

        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM import_history")
        conn.commit()
        conn.close()
        stats = import_file(path, self.db_path)
        self.assertEqual(stats.plots_updated, 1)
        self.assertEqual(self._find("Сергей Артемов"), ["Сергей Артемов,год 1900"])
        self.assertEqual(self._find("Иоанн Петров"), ["Іоаннъ Петровъ,год 1910"])

    def test_lookalike_dedup_and_raw_text_fold(self) -> None:
        """h/b капсом и строчными — одна надпись; Jan и Ian — разные; исходный текст
        реестра сворачивается так же, как сохранённая строка."""
        from src.parser import clean_inscription_line, deduplicate_inscriptions, normalize_text

        for mixed, caps in (
            ("Ибраhимов Рустам,год 1950", "ИБРАHИМОВ РУСТАМ,год 1950"),
            ("Марbя Петрова", "МАРBЯ ПЕТРОВА"),
        ):
            with self.subTest(line=mixed):
                lines = [clean_inscription_line(mixed), clean_inscription_line(caps)]
                # Остаётся строка, прочитанная по строчной букве, в любом порядке
                self.assertEqual(deduplicate_inscriptions(lines), lines[:1])
                self.assertEqual(deduplicate_inscriptions(lines[::-1]), lines[:1])
        self.assertEqual(
            deduplicate_inscriptions(["Jan Kowalski,год 1900", "Ian Kowalski,год 1900"]),
            ["Jan Kowalski,год 1900", "Ian Kowalski,год 1900"],
        )
        raw = "ТУRNER Джон"
        self.assertEqual(normalize_text(raw), normalize_text(clean_inscription_line(raw)))

    def test_compare_key_ignores_lookalike_script(self) -> None:
        """Строки, различающиеся только латинскими двойниками, — одна надпись."""
        from src.parser import deduplicate_inscriptions, inscription_compare_key

        self.assertEqual(inscription_compare_key("Марі*"), inscription_compare_key("Mapi*"))
        self.assertEqual(
            deduplicate_inscriptions(["Марі*,08.10.1882", "Mapi*,08.10.1882"]),
            ["Марі*,08.10.1882"],
        )
        self.assertNotEqual(inscription_compare_key("Мари"), inscription_compare_key("Марина"))

    def test_reimport_of_caps_line_with_lowercase_only_lookalike_is_stable(self) -> None:
        """Строка капсом с «W» после повторного импорта не задваивается и не переписывается."""
        path = self._write_json("dump_2025-01-01.json", ["РЕДАКОВ ІWАНН СИМЕWНОВИЧ"])
        import_file(path, self.db_path)
        for _ in range(2):
            with closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.execute("DELETE FROM import_history")
            self.assertEqual(import_file(path, self.db_path).plots_updated, 0)
        self.assertEqual(self._stored_lines(), ["Редаков Іѡанн Симеѡнович"])

    def test_reimport_repairs_caps_lookalikes_stored_by_old_version(self) -> None:
        """0.2.2 хранила «ИВАHОВ» как «Иваhов», «ПЕTРОВ» как «Пеtров»: повторный импорт
        той же или более новой выгрузки заменяет их исправленной строкой без дублей."""
        for raw, stored_old, newer in (
            ("ИВАHОВ ПЕТР,год 1900", "Иваhов Петр,год 1900", False),
            ("ПЕTРОВ ИВАН,год 1900", "Пеtров Иван,год 1900", True),
            ("ПЕTРОВ ИВАН,год 1900", "Пеtров Иван,год 1900", False),
        ):
            with self.subTest(raw=raw):
                self.db_path.unlink(missing_ok=True)
                import_file(self._write_json("dump_2025-01-01.json", [raw]), self.db_path)
                expected = self._stored_lines()
                conn = sqlite3.connect(self.db_path)
                conn.execute("UPDATE persons SET raw_line = ?", (stored_old,))
                conn.execute("DELETE FROM import_history")
                conn.commit()
                conn.close()
                name = "dump_2026-01-01.json" if newer else "dump_2025-01-01.json"
                import_file(self._write_json(name, [raw]), self.db_path)
                self.assertEqual(self._stored_lines(), expected)

    def _stored_lines(self) -> list[str]:
        # Соединение закрывается явно: в Windows открытый файл базы нельзя удалить
        conn = sqlite3.connect(self.db_path)
        try:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT raw_line FROM persons WHERE global_id = 9100001 ORDER BY id"
                )
            ]
        finally:
            conn.close()

    def _simulate_space_duplicate(self) -> None:
        """Так база версии 0.2.2 хранила одну надпись дважды, с разницей в пробелах."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE persons SET raw_line = 'Кокорин Андрей  Васильевич,год 1950' "
            "WHERE raw_line LIKE 'Кокорин Андрей Петрович%'"
        )
        conn.execute("INSERT INTO persons_fts(persons_fts) VALUES ('rebuild')")
        conn.execute("INSERT INTO persons_trigram(persons_trigram) VALUES ('rebuild')")
        conn.commit()
        conn.close()

    def test_reimport_removes_space_duplicates_when_stored_lines_are_kept(self) -> None:
        """Дубли из-за пробелов убираются и тогда, когда надписи участка берутся из базы."""
        lines = ["Кокорин Андрей Васильевич,год 1950", "Кокорин Андрей Петрович,год 1951"]
        for older_name, older_lines in (
            ("dump_2024-01-01.json", ["Другой Человек"]),  # выгрузка старше базы
            ("dump_2026-01-01.json", []),  # выгрузка новее, но без надписей участка
        ):
            with self.subTest(source=older_name):
                self.db_path.unlink(missing_ok=True)
                import_file(self._write_json("dump_2025-01-01.json", lines), self.db_path)
                self._simulate_space_duplicate()
                stats = import_file(self._write_json(older_name, older_lines), self.db_path)
                self.assertEqual(stats.plots_updated, 1)
                self.assertEqual(self._stored_lines(), ["Кокорин Андрей Васильевич,год 1950"])
                self.assertEqual(
                    self._find("Кокорин Андрей Васильевич"), ["Кокорин Андрей Васильевич,год 1950"]
                )
                # Повторный импорт той же выгрузки больше ничего не меняет
                conn = sqlite3.connect(self.db_path)
                conn.execute("DELETE FROM import_history")
                conn.commit()
                conn.close()
                stats = import_file(self._write_json(older_name, older_lines), self.db_path)
                self.assertEqual(stats.plots_updated, 0)



class NameVariantsAndStarsTest(unittest.TestCase):
    """Формы имени (церковные, все) и «*» на месте нечитаемых букв."""

    LINES = [
        "Петров Іаковъ Іоанновичъ,год 1900",
        "Карт*ва Раиса Дмитриевна",
        "Р*даков Іоанн Симеонович,13.09.1907",
        "Ванина *и*а Алексеевна",
        "Иоаннов Петр",
        "Сидоров Георгий Павлович",
        "Мельников Осип Иосифович",
        "Зотова Оксана Егоровна",
        "Сидорова Мария Егоровна",
        "Ершов Александр Петрович",
        "Ершов Петр Сергеевич",
        "Ершова Марьяна Петровна",
        "Ершов Иоанникий Петрович",
        "Егоров А***",
        "Антонова А***Алексеевна",
        "Козлова Устинья Петровна",
        "Зотов Даниил Юрьевич",
        "Зотова Параскева Георгиевна",
        "Морозова Федосья Ивановна",
        "Морозов В*В*",
        "МОРОЗОВА А*И*",
        "Морозова Феодосья Павловна",
        "Морозов Федосей Иванович",
        "Морозов Феодосий Петрович",
        "Петров Иван Феодосьевич",
        "Козлов Иустин Петрович",
        "Козлов Петр Устинович",
        "Егоров А*ексей",
        "Колтовской Георгий Митрофанович",
        "Курбангалеева Марьям Мухамеджан к*з*",
        "К*а Анна Константиновна",
        "Петрова Анна Федосьевна",
        "* Ксения Ивановна",
        "*-Шаповалова Анна",
    ]

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "names.db"
        self.src = self.root / "dump_2025-01-01.json"
        self.src.write_text(
            json.dumps(
                [
                    {
                        "global_id": 9200001 + i,
                        "Cemetery": "Введенское",
                        "PlaceNumber": f"ЗИ/005/1/{i}",
                        "GraveType": "гробом в землю",
                        "HasTombstone": "да",
                        "Inscription": [{"Inscription": line}],
                    }
                    for i, line in enumerate(self.LINES)
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        import_file(self.src, self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _find(self, fio: str, names: str = "church", mode: str = "prefix_default") -> list[str]:
        res = search_plots(
            self.db_path,
            SearchQuery(person1=PersonFilter(fio=fio, search_mode=mode, name_variants=names)),
        )
        return [p.raw_line for r in res.results for p in r.persons if p.matched_p1]

    def test_church_name_forms(self) -> None:
        """Иван = Иоанн, Яков = Иаков для имени и отчества; режим «как написано» их не смешивает."""
        line = "Петров Іаковъ Іоанновичъ,год 1900"
        self.assertEqual(self._find("Петров Яков Иванович"), [line])
        self.assertEqual(self._find("Петров Иванович"), [line])
        self.assertEqual(self._find("Петров Яков Иванович", names="exact"), [])
        self.assertEqual(self._find("Петров Иаков Иоаннович", names="exact"), [line])
        self.assertEqual(self._find("Яков Иванович", mode="prefix_no_surname"), [line])
        # Фамилии не расширяются, слова в кавычках — тоже
        self.assertEqual(self._find("Иванов Петр"), [])
        self.assertEqual(self._find('Петров "Яков"'), [])

    def test_initial_and_star_word_break(self) -> None:
        """«А.» находит «А***»; «А***Алексеевна» — два слова для поиска."""
        self.assertEqual(self._find("Егоров А."), ["Егоров А***"])
        self.assertEqual(self._find("Антонова Алексеевна"), ["Антонова А***Алексеевна"])
        self.assertIn(
            "Антонова А***Алексеевна", self._find("Алексеевна", mode="prefix_no_surname")
        )
        # Вставленная строка надписи делится на слова так же и находит сама себя
        self.assertEqual(self._find("Антонова А***Алексеевна"), ["Антонова А***Алексеевна"])
        self.assertEqual(self._find("Морозов В*В*"), ["Морозов В*В*"])
        self.assertEqual(self._find("Морозов В. В."), ["Морозов В*В*"])
        # Регистр и латиница в запросе не мешают: строчными, КАПСОМ, с латинской «A»
        for query in (
            "антонова а***алексеевна",
            "АНТОНОВА А***АЛЕКСЕЕВНА",
            "Антонова A***Алексеевна",
        ):
            for mode in ("prefix_default", "prefix_no_surname"):
                self.assertEqual(
                    self._find(query, mode=mode), ["Антонова А***Алексеевна"], (query, mode)
                )
        self.assertEqual(self._find("морозов в*в*"), ["Морозов В*В*"])
        self.assertEqual(self._find("морозова а*и*"), ["Морозова А*И*"])
        # Слово со звёздочками внутри и в начале находит само себя, а не только маску
        self.assertEqual(self._find("Ванина *и*а Алексеевна"), ["Ванина *и*а Алексеевна"])
        # Инициалы через звёздочки в строке КАПСОМ сохраняют регистр и делятся
        self.assertEqual(self._find("Морозова А. И."), ["Морозова А*И*"])
        # Маска, которой нет в индексе целиком, не делится вслепую: окончание отсекается
        self.assertEqual(self._find("К*лтовский"), ["Колтовской Георгий Митрофанович"])
        # «к*з*» — слово данных, а не инициалы: вставленная строка находит сама себя
        line = "Курбангалеева Марьям Мухамеджан к*з*"
        for query in (line, line.lower(), line.upper()):
            self.assertEqual(self._find(query, mode="prefix_no_surname"), [line], query)
        # «К*А» в строке КАПСОМ — слово с пропуском, а не инициалы
        self.assertEqual(self._find("К*А АННА КОНСТАНТИНОВНА"), ["К*а Анна Константиновна"])
        # Одиночная «*» на месте слова — любое слово, а не нечитаемое слово данных
        self.assertEqual(
            self._find("Ершов * Петрович"),
            ["Ершов Александр Петрович", "Ершов Иоанникий Петрович"],
        )
        # Инициалы через звёздочки не разрывают оператор «|»: одна позиция, две альтернативы
        self.assertEqual(
            [[a.text for a in pos] for pos in _tokenize_fio_query("в*в*|петров")],
            [["в*в*", "петров"]],
        )
        # «*» на месте фамилии не сдвигает имя и отчество в чужие колонки
        self.assertEqual(self._find("* Ксения Ивановна"), ["* Ксения Ивановна"])
        self.assertEqual(self._find("*. Ксения Ивановна"), ["* Ксения Ивановна"])
        # Слово со звёздочкой в начале и дефисом находит само себя
        self.assertEqual(self._find("*-Шаповалова Анна"), ["*-Шаповалова Анна"])
        # «А.» — только имя из одной читаемой буквы, не «А*ексей»
        self.assertEqual(self._find("Егоров А."), ["Егоров А***"])

    def test_split_star_words(self) -> None:
        """Делятся только слова, слитые звёздочками после буквы, и инициалы через звёздочки."""
        cases = {
            "Антонова А***Алексеевна": "Антонова А*** Алексеевна",
            "Морозов В*В*": "Морозов В* В*",
            "*Тополянская София": "*Тополянская София",
            "***Ександр ***сильевич": "***Ександр ***сильевич",
            "Мач**кова Анна": "Мач**кова Анна",
            "Ванина *и*а Алексеевна": "Ванина *и*а Алексеевна",
            "Л*в Петров": "Л*в Петров",
        }
        for raw, expected in cases.items():
            self.assertEqual(split_star_words(raw), expected, raw)

    def test_full_female_forms(self) -> None:
        """Иустина = Устина = Устинья = Устиния."""
        self.assertEqual(self._find("Козлова Иустина"), ["Козлова Устинья Петровна"])
        self.assertEqual(self._find("Козлова Устиния"), ["Козлова Устинья Петровна"])
        fedosya = ["Морозова Федосья Ивановна", "Морозова Феодосья Павловна"]
        for name in ("Федосья", "Федосия", "Феодосия", "Феодосья"):
            self.assertEqual(sorted(self._find(f"Морозова {name}")), fedosya, name)
        # Мужское имя и отчества — отдельно от женских форм
        self.assertEqual(
            sorted(self._find("Морозов Федосий")),
            ["Морозов Федосей Иванович", "Морозов Феодосий Петрович"],
        )
        self.assertEqual(self._find("Петров Иван Федосеевич"), ["Петров Иван Феодосьевич"])
        self.assertEqual(self._find("Петрова Анна Феодосиевна"), ["Петрова Анна Федосьевна"])
        # Женские Иустина/Устина не находят мужское Иустин и отчество Устинович
        for name in ("Иустина", "Устина"):
            self.assertEqual(self._find(f"Козлов {name}"), ["Козлова Устинья Петровна"], name)

    def test_substituted_forms_are_whole_words(self) -> None:
        """Подставленная форма не ищется по началу и без окончания: только целое слово."""
        self.assertEqual(self._find("Ершов Алексей Петрович"), [])
        self.assertEqual(self._find("Ершов Сергей"), [])
        self.assertEqual(self._find("Ершова Мария Петровна"), [])
        self.assertEqual(self._find("Ершов Иван Петрович"), [])
        # Само слово запроса по-прежнему ищется по началу
        self.assertEqual(self._find("Ершов Иоанн"), ["Ершов Иоанникий Петрович"])

    def test_all_name_forms(self) -> None:
        """«Все формы» добавляют Георгий = Егор = Юрий и Иосиф = Осип; «церковные» — нет."""
        line = "Сидоров Георгий Павлович"
        self.assertEqual(self._find("Сидоров Юрий"), [])
        self.assertEqual(self._find("Сидоров Юрий", names="all"), [line])
        self.assertEqual(self._find("Сидоров Егор Павлович", names="all"), [line])
        # Подставленное «Егор» — точное слово: отчество «Егоровна» не находится
        self.assertEqual(self._find("Сидоров Георгий", names="all"), [line])
        osip = "Мельников Осип Иосифович"
        self.assertEqual(self._find("Мельников Иосиф Осипович"), [])
        self.assertEqual(self._find("Мельников Иосиф Осипович", names="all"), [osip])
        # У форм с разным окончанием (Ксени-я / Оксан-а, Георги-й / Егор) оно заменяется,
        # в отчествах — и соединитель (Георги-евна / Егор-овна, Юрь-евич)
        oksana = "Зотова Оксана Егоровна"
        self.assertEqual(self._find("Зотова Ксения Георгиевна", names="all"), [oksana])
        self.assertEqual(self._find("Зотова Ксения Юрьевна", names="all"), [oksana])
        self.assertEqual(self._find("Зотова Ксения Георгиевна"), [])
        daniil = "Зотов Даниил Юрьевич"
        self.assertEqual(self._find("Зотов Данила Георгиевич", names="all"), [daniil])
        self.assertEqual(self._find("Зотов Данила Егорович", names="all"), [daniil])
        paraskeva = "Зотова Параскева Георгиевна"
        self.assertEqual(self._find("Зотова Прасковья Егоровна", names="all"), [paraskeva])
        self.assertEqual(self._find("Зотова Прасковья Юрьевна", names="all"), [paraskeva])

    def test_asterisk_in_data_matches_any_letters(self) -> None:
        """«*» в данных — любые буквы; слово сравнивается целиком, с мужской и женской формой."""
        kartova = "Карт*ва Раиса Дмитриевна"
        self.assertEqual(self._find("Картова Раиса"), [kartova])
        self.assertEqual(self._find("Картов"), [kartova])
        self.assertEqual(self._find("Карт"), [kartova])
        self.assertEqual(self._find("Картошкин"), [])
        self.assertEqual(self._find("Карто"), [])
        # Поля ФИО больше не режутся по «*»: отчество на своём месте
        self.assertEqual(self._find("Ванина Алексеевна"), ["Ванина *и*а Алексеевна"])
        # Две известные буквы из пяти — слишком мало, чтобы считать «*и*а» Ириной
        self.assertEqual(self._find("Ванина Ирина"), [])
        radakov = "Р*даков Іоанн Симеонович,13.09.1907"
        self.assertEqual(self._find("Радаков Иван Симеонович"), [radakov])
        self.assertEqual(self._find("Р*даков"), [radakov])
        self.assertEqual(self._find("Р?даков"), [radakov])
        self.assertEqual(self._find('"Радаков"'), [radakov])
        self.assertEqual(self._find("Радаков$"), [radakov])

    def test_old_database_is_upgraded(self) -> None:
        """Индекс старой версии перестраивается при открытии, поля ФИО — повторным импортом."""
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE persons_vocab")
        conn.execute("DROP TABLE persons_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE persons_fts USING fts5(surname, firstname, patronymic, "
            "fio_norm, content='persons', content_rowid='id', "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        conn.execute("CREATE VIRTUAL TABLE persons_vocab USING fts5vocab(persons_fts, 'row')")
        # Так версия 0.2.2 записывала «Карт*ва Раиса Дмитриевна»
        conn.execute(
            "UPDATE persons SET surname = 'карт', firstname = 'ва', patronymic = 'раиса' "
            "WHERE raw_line LIKE 'Карт*%'"
        )
        conn.execute("INSERT INTO persons_fts(persons_fts) VALUES ('rebuild')")
        conn.execute("DELETE FROM star_terms")
        conn.execute("DELETE FROM import_history")
        conn.commit()
        conn.close()
        self.assertEqual(self._find("Картова Раиса"), [])

        ensure_db_initialized(self.db_path)
        conn = sqlite3.connect(self.db_path)
        fts_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'persons_fts'").fetchone()[0]
        conn.close()
        self.assertIn("tokenchars", fts_sql)
        self.assertEqual(self._find("Р*даков"), ["Р*даков Іоанн Симеонович,13.09.1907"])

        stats = import_file(self.src, self.db_path)
        self.assertEqual(stats.plots_updated, 1)
        self.assertEqual(self._find("Картова Раиса"), ["Карт*ва Раиса Дмитриевна"])

    def test_web_api_names_param(self) -> None:
        """Параметр names1 передаётся из URL в поиск."""
        from src.web_app import parse_search_query_from_qs

        q = parse_search_query_from_qs({"fio1": ["Петров Яков"], "names1": ["exact"]})
        self.assertEqual(q.person1.name_variants, "exact")
        self.assertEqual(parse_search_query_from_qs({"fio1": ["x"]}).person1.name_variants, "church")
        for bad in ("CHURCH", "foo", ""):
            q = parse_search_query_from_qs(
                {"fio1": ["x"], "fio2": ["y"], "names1": [bad], "names2": [bad]}
            )
            self.assertEqual(q.person1.name_variants, "church")
            self.assertEqual(q.person2.name_variants, "church")
        q = parse_search_query_from_qs({"fio1": ["x"], "names1": ["All"]})
        self.assertEqual(q.person1.name_variants, "all")

    def test_read_only_old_database_opens(self) -> None:
        """База старой версии только для чтения открывается без обновления схемы."""
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE star_terms")
        conn.commit()
        conn.close()
        self.db_path.chmod(0o444)
        try:
            with self.assertLogs("src.db", level="WARNING"):
                ensure_db_initialized(self.db_path)
            self.assertEqual(self._find("Петров Яков Иванович"), ["Петров Іаковъ Іоанновичъ,год 1900"])
            self.assertEqual(self._find("Радаков"), [])
        finally:
            self.db_path.chmod(0o644)

    def test_initial_on_old_tokenizer_is_not_broadened(self) -> None:
        """В базе со старым токенизатором (без «*» в словах) «А.» не ищется по началу слова."""
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """DROP TABLE persons_vocab; DROP TABLE persons_fts;
            CREATE VIRTUAL TABLE persons_fts USING fts5(
                surname, firstname, patronymic, fio_norm,
                content='persons', content_rowid='id',
                tokenize="unicode61 remove_diacritics 2");
            CREATE VIRTUAL TABLE persons_vocab USING fts5vocab(persons_fts, 'row');
            INSERT INTO persons_fts(persons_fts) VALUES('rebuild');"""
        )
        conn.commit()
        conn.close()
        self.db_path.chmod(0o444)
        try:
            self.assertEqual(self._find("Ершов А."), [])
            self.assertEqual(self._find("Ершов Александр"), ["Ершов Александр Петрович"])
        finally:
            self.db_path.chmod(0o644)


if __name__ == "__main__":
    unittest.main()
