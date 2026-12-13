from __future__ import annotations

import json
import os
import re
import secrets
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener

from src import __version__
from src.sharing_policy import collection_policy, version_parts


DEFAULT_ENDPOINT = "https://functions.yandexcloud.net/d4e0ao5k7jfd5u1e2i1b"
CHECK_INTERVAL = 3600


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def valid_endpoint(endpoint):
    return bool(re.fullmatch(r"https://functions\.yandexcloud\.net/[a-z0-9-]+", endpoint))


def _source_endpoint():
    if getattr(sys, "frozen", False):
        return DEFAULT_ENDPOINT
    value = os.environ.get("MOSCOW_BURIALS_FUNCTION_ENDPOINT", DEFAULT_ENDPOINT)
    return value if valid_endpoint(value) else ""


FUNCTION_ENDPOINT = _source_endpoint()


def read_control(endpoint):
    if not valid_endpoint(endpoint):
        raise ValueError("Invalid function endpoint")
    nonce = secrets.token_hex(16)
    request = Request(endpoint, headers={"Accept": "application/json", "Cache-Control": "no-cache",
                                         "X-Request-Nonce": nonce})
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        fresh = response.headers.get("X-Request-Nonce") == nonce
        body = response.read(8193)
    if len(body) > 8192:
        raise ValueError("Invalid control response")
    record = json.loads(body)
    if not isinstance(record, dict):
        raise ValueError("Invalid control response")
    release = record.get("release")
    available = None
    if isinstance(release, dict):
        try:
            latest = version_parts(release.get("version"))
            if latest > version_parts(__version__):
                available = ".".join(map(str, latest))
        except ValueError:
            pass
    return available, collection_policy(record.get("collection")) if fresh else None
