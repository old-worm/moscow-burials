import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from src import updates
from src.updates import UpdateMonitor, read_latest
from src.web_app import create_http_server


def release(tag="v0.3.0", **fields):
    return dict({"tag_name": tag, "draft": False, "prerelease": False}, **fields)


class ReadLatestTests(unittest.TestCase):
    def read(self, record, body=None):
        response = io.BytesIO(json.dumps(record).encode() if body is None else body)
        with patch("src.updates.urlopen", return_value=response) as opener:
            result = read_latest()
            request = opener.call_args[0][0]
            self.assertEqual(request.full_url, updates.RELEASES_URL)
            self.assertIsNone(request.data)
            self.assertNotIn("Authorization", request.headers)
            self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
            self.assertTrue(request.get_header("User-agent").startswith("moscow-burials/"))
            self.assertEqual(opener.call_args[1]["timeout"], 10)
            return result

    def test_github_latest_release_of_the_public_repository(self):
        self.assertEqual(updates.RELEASES_URL,
                         "https://api.github.com/repos/old-worm/moscow-burials/releases/latest")

    @patch("src.updates.__version__", "0.2.9")
    def test_only_newer_stable_numeric_versions(self):
        for tag, expected in [("v0.2.10", "0.2.10"), ("0.3.0", "0.3.0"), ("v0.2.9", None),
                              ("0.1.12", None), ("v0.3.0-beta", None), ("v0.3", None),
                              (None, None), (3, None)]:
            with self.subTest(tag=tag):
                self.assertEqual(self.read(release(tag)), expected)
        for fields in ({"draft": True}, {"prerelease": True}, {"draft": None}, {"prerelease": 0}):
            with self.subTest(fields=fields):
                self.assertIsNone(self.read(release(**fields)))
        for record in ([], "v1.0.0", None, {"tag_name": "v1.0.0"}):
            with self.subTest(record=record):
                self.assertIsNone(self.read(record))

    def test_oversized_or_invalid_response_is_an_error(self):
        with self.assertRaises(ValueError):
            self.read(None, body=b" " * (updates.MAX_RESPONSE + 1))
        with self.assertRaises(ValueError):
            self.read(None, body=b"{")


class MonitorTests(unittest.TestCase):
    def test_skip_and_failures_keep_last_known_version(self):
        monitor = UpdateMonitor()
        self.assertEqual(monitor.poll(), {})
        with patch("src.updates.read_latest", return_value="1.0.0"):
            monitor.refresh()
        self.assertEqual(monitor.poll(), {"version": "1.0.0"})
        self.assertEqual(monitor.poll("1.0.0"), {})
        self.assertEqual(monitor.poll("v1.0.1"), {})
        self.assertEqual(monitor.poll("0.9.9"), {"version": "1.0.0"})
        self.assertEqual(monitor.poll("bad"), {"version": "1.0.0"})
        with patch("src.updates.read_latest", side_effect=TimeoutError()):
            monitor.refresh()
        self.assertEqual(monitor.poll(), {"version": "1.0.0"})
        with patch("src.updates.read_latest", return_value=None):
            monitor.refresh()
        self.assertEqual(monitor.poll(), {})
        monitor.available_version = "1.0.0"
        monitor.stop()
        self.assertEqual(monitor.poll(), {})

    def test_environment_or_empty_url_disables_checks(self):
        with patch.dict("os.environ", {"MOSCOW_BURIALS_UPDATE_CHECK": "0"}):
            self.assertEqual(UpdateMonitor().url, "")
        with patch.dict("os.environ", {"MOSCOW_BURIALS_FUNCTION_ENDPOINT": ""}):
            self.assertEqual(UpdateMonitor().url, "")
        with patch.dict("os.environ", {"MOSCOW_BURIALS_UPDATE_CHECK": "1"}, clear=True):
            self.assertEqual(UpdateMonitor().url, updates.RELEASES_URL)
        with patch("src.updates.threading.Thread") as thread:
            UpdateMonitor("").start()
        thread.assert_not_called()


class PanelEndpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        start = patch("src.web_app.UpdateMonitor.start", lambda monitor: setattr(monitor, "available_version", "9.0.0"))
        start.start()
        self.addCleanup(start.stop)
        server = create_http_server(root / "search.sqlite", input_dir=root / "input", tmp_dir=root / "tmp")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = "http://127.0.0.1:" + str(server.server_port)

    def panel(self, message):
        request = Request(self.base + "/api/panel", data=json.dumps(message).encode(), headers={
            "Origin": self.base, "Content-Type": "application/json"})
        with urlopen(request) as response:
            return json.load(response)

    def test_poll_reports_version_unless_skipped(self):
        self.assertEqual(self.panel({"action": "poll"}), {"version": "9.0.0"})
        self.assertEqual(self.panel({"action": "poll", "skipped": "9.0.0"}), {})
        self.assertEqual(self.panel({"action": "other"}), {})
        with urlopen(Request(self.base + "/api/heartbeat?client_id=main", method="POST")) as response:
            self.assertEqual(json.load(response)["available_version"], "9.0.0")

    def test_foreign_origin_and_host_and_map_page(self):
        for kind, body, code in [
            ("text/plain", b'{"action":"poll"}', 403),
            ("application/json", b"", 400),
            ("application/json", b" " * 2049, 400),
        ]:
            request = Request(self.base + "/api/panel", data=body, headers={
                "Origin": self.base, "Content-Type": kind})
            with self.assertRaises(HTTPError) as error:
                urlopen(request)
            self.assertEqual(error.exception.code, code)
            error.exception.close()
        for origin, host in [("https://example.com", self.base[7:]), (self.base, "other.test"),
                             ("http://other.test", "other.test")]:
            request = Request(self.base + "/api/panel", data=b'{"action":"poll"}', headers={
                "Host": host, "Origin": origin, "Content-Type": "application/json"})
            with self.assertRaises(HTTPError) as error:
                urlopen(request)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        with urlopen(self.base + "/") as response:
            page = response.read()
            self.assertIn(b'id="updateBanner"', page)
        with urlopen(self.base + "/map") as response:
            self.assertNotIn(b"update-banner", response.read())


if __name__ == "__main__":
    unittest.main()
