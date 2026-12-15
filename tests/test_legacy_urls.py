"""Тесты перевода адресов поиска старого формата в адреса программы."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

from src.importer import import_file
from src.legacy_urls import legacy_redirect_target
from src.search import parse_date_filter_expr
from src.web_app import create_http_server, parse_search_query_from_qs

CEMETERIES = {"Алексеевское": 1, "Хованское (Западное)": 7}


def target(url: str) -> str | None:
    """Адрес перенаправления для пути с параметрами (без обращения к базе)."""
    parsed = urllib.parse.urlparse(url)
    return legacy_redirect_target(
        parsed.path,
        urllib.parse.parse_qs(parsed.query, keep_blank_values=True),
        CEMETERIES.get,
    )


def query(url: str | None) -> dict[str, str]:
    assert url is not None
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


class LegacyRedirectTargetTests(unittest.TestCase):
    def test_gid_on_root(self) -> None:
        self.assertEqual(target("/?gid=2635479776"), "/?global_id=2635479776")
        self.assertEqual(target("/index.html?gid=2635479776"), "/?global_id=2635479776")

    def test_own_urls_are_not_redirected(self) -> None:
        self.assertIsNone(target("/"))
        self.assertIsNone(target("/?global_id=1"))
        self.assertIsNone(target("/?fio1=Иванов&fio2=Петров"))
        self.assertIsNone(target("/map?cemetery=1&gid=2"))
        self.assertIsNone(target("/api/search?fio=Иванов&mode=substring"))

    def test_full_search(self) -> None:
        url = target(
            "/?fio=Аверин+Николай&mode=3&year1=1882&year2=9.03.1955"
            "&fio2=Полякова&mode2=2&year3_from=1850&year3_to=1910&year4_to=1990"
            "&cemetery=Хованское+(Западное)&number=ЗИ/002&all=1&page=3"
        )
        self.assertEqual(
            query(url),
            {
                "fio1": "Аверин Николай",
                "mode1": "substring",
                "birth1_exact": "1882",
                "death1_exact": "9.03.1955",
                "fio2": "Полякова",
                "mode2": "prefix_no_surname",
                "birth2_exact": "1850-1910",
                "death2_exact": "-1990",
                "cemetery_id": "7",
                "place_number": "ЗИ/002",
            },
        )

    def test_exact_year_wins_over_range(self) -> None:
        self.assertEqual(
            query(target("/?year1=1900&year1_from=1800&year1_to=1950")),
            {"birth1_exact": "1900"},
        )

    def test_default_mode_and_unknown_values_are_dropped(self) -> None:
        self.assertEqual(
            query(target("/?fio=Иванов&mode=1&cemetery=Нет+такого&gid=abc")),
            {"fio1": "Иванов"},
        )

    def test_service_params_alone_are_not_redirected(self) -> None:
        self.assertIsNone(target("/?all=1&page=104"))
        self.assertIsNone(target("/?ysclid=abc"))
        self.assertIsNone(target("/?geo=55.8,37.6"))

    def test_service_params_are_dropped_on_translation(self) -> None:
        self.assertEqual(
            query(target("/?fio=Иванов&all=1&page=2&dst=10&sort=num&ysclid=abc")),
            {"fio1": "Иванов"},
        )

    def test_own_params_are_kept(self) -> None:
        self.assertEqual(
            query(target("/?gid=5&names1=exact")), {"global_id": "5", "names1": "exact"}
        )

    def test_own_mode2_is_not_redirected_or_lost(self) -> None:
        self.assertIsNone(target("/?fio1=a&fio2=b&mode2=substring"))
        self.assertIsNone(target("/?fio2=b&mode2=prefix_no_surname"))
        self.assertEqual(
            query(target("/?fio=a&fio2=b&mode2=substring")),
            {"fio1": "a", "fio2": "b", "mode2": "substring"},
        )
        self.assertEqual(query(target("/?fio=a&mode2=1")), {"fio1": "a"})
        self.assertEqual(
            query(target("/?fio2=b&mode2=2")), {"fio2": "b", "mode2": "prefix_no_surname"}
        )

    def test_translated_url_is_final(self) -> None:
        for url in (
            "/?fio=a&fio2=b&mode=2&mode2=3&year1=1900&year4_from=1950",
            "/?gid=5&cemetery=Алексеевское&number=ЗИ",
            "/index.html?gid=5",
        ):
            with self.subTest(url=url):
                first = target(url)
                self.assertIsNotNone(first)
                self.assertIsNone(target(first))

    def test_translated_values_are_accepted_by_search(self) -> None:
        url = target(
            "/?fio=Иванов&year1=9.03.1955&year2_from=1850&year3_to=1990"
            "&year4_from=1950&year4_to=1900&cemetery=Алексеевское&number=ЗИ"
        )
        params = query(url)
        self.assertEqual(params["death1_exact"], "1850-")
        self.assertEqual(params["death2_exact"], "1900-1950")
        sq = parse_search_query_from_qs(urllib.parse.parse_qs(urllib.parse.urlparse(url).query))
        for raw in (sq.person1.birth_exact, sq.person1.death_exact,
                    sq.person2.birth_exact, sq.person2.death_exact):
            parse_date_filter_expr(raw)

    def test_bad_years_and_gids_are_dropped(self) -> None:
        self.assertEqual(query(target("/?fio=a&year1_from=abc&gid=%C2%B2")), {"fio1": "a"})
        self.assertEqual(query(target("/?fio=a&year1_from=5&year1_to=0000")), {"fio1": "a"})
        self.assertEqual(query(target("/?year1_from=12&year1_to=1900")), {"birth1_exact": "-1900"})
        self.assertEqual(target("/?gid=99999999999999999999"), "/")

    def test_translated_value_wins_over_own_duplicate(self) -> None:
        self.assertEqual(
            urllib.parse.parse_qsl(urllib.parse.urlparse(target("/?fio=A&fio1=B&mode=3&mode1=x")).query),
            [("fio1", "A"), ("mode1", "substring")],
        )

    def test_other_paths_are_not_redirected(self) -> None:
        for url in (
            "/search/?gid=2606333882",
            "/search/?fio=Иванов",
            "/search/cemetery/x/map/?gid=2606333882",
            "/map?gid=5",
            "/api/search?gid=5&fio=Иванов",
        ):
            with self.subTest(url=url):
                self.assertIsNone(target(url))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


class LegacyRedirectServerTests(unittest.TestCase):
    def test_server_redirects_with_db_lookups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "burials.db"
            csv_path = root / "sample.csv"
            csv_path.write_text(
                "global_id;Cemetery;PlaceNumber;Inscription\n"
                "2606333882;Алексеевское;ЗИ/002/4.5/0240;Квоков Иван Иванович 1932-2008\n",
                encoding="utf-8",
            )
            import_file(csv_path, db_path)
            srv = create_http_server(
                db_path, host="127.0.0.1", port=0,
                input_dir=root / "in", tmp_dir=root / "tmp",
            )
            host, port = srv.server_address[:2]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(_NoRedirect)
            base = f"http://{host}:{port}"

            def location(path: str) -> tuple[int, str]:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(base + path)
                try:
                    return ctx.exception.code, ctx.exception.headers["Location"]
                finally:
                    ctx.exception.close()

            try:
                code, loc = location(
                    "/?cemetery=" + urllib.parse.quote("Алексеевское") + "&gid=2606333882"
                )
                self.assertEqual(code, 302)
                self.assertEqual(query(loc), {"global_id": "2606333882", "cemetery_id": "1"})
                with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                    opener.open(base + "/search/?gid=2606333882")
                self.assertEqual(ctx_404.exception.code, 404)
                ctx_404.exception.close()
                with opener.open(base + "/?global_id=2606333882") as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
