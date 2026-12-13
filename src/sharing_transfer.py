from __future__ import annotations

import base64
import errno
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from src import sharing_codec, sharing_zstd
from src.importer import _find_zip_dataset_member, _is_xlsx_namelist
from src.sharing_archive import check_xlsx, check_zip_directory, plain_zip, single_deflate
from src.sharing_gzip import CompressionUnavailable, IndexedGzip, IndexedStream, InvalidIndex, build_index
from src.sharing_pacing import CompressionPacer
from src.sharing_policy import valid_original_name


BUFFER = 256 * 1024
SEND_BUFFER = 64 * 1024
MAX_REPLY = 1024 * 1024
TIMEOUT = 20
PART_BUFFER_LIMIT = 8 << 20


class Rejected(Exception):
    pass


class Deferred(Exception):
    def __init__(self, delay=0):
        self.delay = delay


class ExpiredGrant(Deferred):
    pass


def _chunks(stream, length, check, block_size=BUFFER):
    remaining = length
    while remaining:
        check()
        chunk = stream.read(min(block_size, remaining))
        if not chunk:
            raise Rejected()
        remaining -= len(chunk)
        yield chunk


class VerifiedFile:
    def __init__(self, file, expected, check, *, pace=None):
        self.file = file
        self.check = check
        self.size = os.fstat(file.fileno()).st_size
        self.block_size = max(BUFFER, (self.size + 131071) // 131072)
        self.position = 0
        self.digests = bytearray()
        self.block_number = -1
        self.block = b""
        digest = hashlib.sha256()
        poll = pace or check
        for offset in range(0, self.size, self.block_size):
            poll()
            block = file.read(min(self.block_size, self.size - offset))
            digest.update(block)
            self.digests.extend(hashlib.sha256(block).digest())
        self.sha256 = digest.hexdigest()
        if not self.size or self.sha256 != expected:
            raise Rejected()

    def tell(self):
        return self.position

    def seekable(self):
        return True

    def seek(self, offset, whence=os.SEEK_SET):
        origin = {os.SEEK_SET: 0, os.SEEK_CUR: self.position, os.SEEK_END: self.size}[whence]
        position = origin + offset
        if position < 0:
            raise OSError(errno.EINVAL, "seek")
        self.position = position
        return position

    def read(self, n=-1):
        self.check()
        length = max(0, self.size - self.position)
        if n >= 0:
            length = min(n, length)
        chunks = []
        while length:
            number, offset = divmod(self.position, self.block_size)
            if self.block_number != number:
                self.check()
                self.file.seek(number * self.block_size)
                block = self.file.read(min(self.block_size, self.size - number * self.block_size))
                expected = self.digests[number * 32:(number + 1) * 32]
                if not block or hashlib.sha256(block).digest() != expected:
                    raise Rejected()
                self.block, self.block_number = block, number
            count = min(length, len(self.block) - offset)
            if count <= 0:
                raise Rejected()
            chunks.append(self.block[offset:offset + count])
            self.position += count
            length -= count
        return b"".join(chunks)


def _open_regular(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
            raise Rejected()
        fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
        raise Rejected() from error
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Rejected()
    return os.fdopen(fd, "rb", buffering=0)


def _legacy_archive(stream, size, target, check):
    output = tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.stem + "-",
                                         suffix=".partial", delete=False)
    partial = Path(output.name)
    try:
        with output:
            with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as zipped:
                for chunk in _chunks(stream, size, check):
                    zipped.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        check()
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _prepare_compressed(stream, size, target, pace, build):
    try:
        free = shutil.disk_usage(target.parent).free
        if free >= size + size // 100 + (8 << 20):
            output = tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.stem + "-",
                                                 suffix=".partial", buffering=0, delete=False)
        else:
            output = None
    except OSError:
        output = None
    if output is None:
        return build(stream, size, pace), False

    partial = Path(output.name)

    def write(data):
        if output.closed:
            return
        try:
            if output.write(data) == len(data):
                return
        except OSError:
            pass
        output.close()
        partial.unlink(missing_ok=True)

    try:
        with output:
            index = build(stream, size, pace, write=write)
            if output.closed:
                return index, False
            pace()
            try:
                os.fsync(output.fileno())
                output.close()
                os.replace(partial, target)
            except OSError:
                return index, False
        return index, True
    finally:
        partial.unlink(missing_ok=True)


def _compressed_payload(stack, job, stream, size, target, check, pace, status):
    previous = job.data.get("payload")
    zstd = target.suffix == ".zst"
    key = "zstd_index" if zstd else "gzip_index"
    build = sharing_zstd.build_index if zstd else build_index
    reader = sharing_zstd.IndexedZstd if zstd else IndexedGzip
    index = job.data.get(key)
    if previous:
        digest = previous["payload_sha256"]
        if not zstd and index is None and not target.is_file():
            _legacy_archive(stream, size, target, pace)
        cached = target.is_file()
    else:
        index, cached = _prepare_compressed(stream, size, target, pace, build)
        digest = index["sha256"]
        job.data[key] = index

    if cached:
        try:
            packed = stack.enter_context(_open_regular(target))
            verified = VerifiedFile(packed, digest, check, pace=pace)
            return verified, verified.size, verified.sha256
        except (OSError, Rejected):
            if not zstd and index is None:
                raise
    try:
        packed = reader(stream, size, index, pace)
    except InvalidIndex:
        stream.seek(0)
        index = build(stream, size, pace)
        packed = reader(stream, size, index, pace)
        job.data[key] = index
    if index["sha256"] != digest:
        raise Rejected()
    stack.callback(packed.close)
    if index["size"] <= PART_BUFFER_LIMIT and not status.get("confirmed"):
        part = io.BytesIO()
        _buffer_part(packed, index["size"], check, part)
        return part, index["size"], digest
    return packed, index["size"], digest


def _buffer_part(stream, size, check, part):
    part.seek(0)
    for data in _chunks(stream, size, check):
        part.write(data)
    part.truncate()
    part.seek(0)


def _open_zip(stream):
    try:
        check_zip_directory(stream)
    except ValueError as error:
        raise Rejected() from error
    return zipfile.ZipFile(stream)


def _check_workbook(stream, pace):
    with _open_zip(stream) as book:
        if not plain_zip(stream, book, pace=pace):
            raise Rejected()
        try:
            check_xlsx(book)
        except ValueError as error:
            raise Rejected() from error
    stream.seek(0)


def _check_gzip(stream, pace):
    header = stream.read(10)
    if len(header) != 10 or header[3] & ~0x0b:
        raise Rejected()
    if header[3] & 8:
        name, end, _ = stream.read(256).partition(b"\0")
        if not end or not valid_original_name(name.decode("latin-1")):
            raise Rejected()
    stream.seek(0)
    if not single_deflate(stream, stream.size, pace):
        raise Rejected()
    stream.seek(0)


def _offers_zstd(status):
    formats = status.get("formats")
    return (status["state"] == "missing" and type(status.get("protocol")) is int
            and status["protocol"] == 2 and isinstance(formats, list) and "zst" in formats)


@contextmanager
def _payload(job, directory, check, status):
    with ExitStack() as stack:
        source = job.source
        if not source.current():
            raise Rejected()
        raw = stack.enter_context(_open_regular(source.path))
        pace = CompressionPacer(check)
        verified = VerifiedFile(raw, source.sha256, check, pace=pace)
        stream = verified
        size = verified.size
        file_format = source.format
        original_format = source.format
        magic = verified.read(4)
        verified.seek(0)
        if magic.startswith(b"PK"):
            archive = stack.enter_context(_open_zip(verified))
            if _is_xlsx_namelist(archive.namelist()):
                if source.member is not None or file_format != "xlsx":
                    raise Rejected()
                _check_workbook(verified, pace)
                file_format = "xlsx"
            else:
                original_format += ".zip"
                member = _find_zip_dataset_member(archive)
                if member is None or member != source.member:
                    raise Rejected()
                selected = stack.enter_context(archive.open(member))
                if file_format == "xlsx":
                    _check_workbook(selected, pace)
                if len(archive.infolist()) == 1 and plain_zip(verified, archive, pace=pace):
                    file_format = "zip"
                else:
                    stream = selected
                    size = archive.getinfo(member).file_size
        elif source.member is not None:
            raise Rejected()
        elif magic.startswith(b"\x1f\x8b"):
            _check_gzip(verified, pace)
            original_format += ".gz"
            if file_format == "xlsx":
                with gzip.GzipFile(fileobj=verified) as workbook:
                    _check_workbook(workbook, pace)
            file_format = "gz"
        if file_format not in {"xml", "json", "csv", "xlsx", "zip", "gz"} or not size:
            raise Rejected()

        previous = job.data.get("payload")
        if (previous and previous["format"] == "zst" and status["state"] == "missing" and not _offers_zstd(status)
                and not job.data.get("payload_agreed") and not job.data.get("confirmed")
                and "verification_polls" not in job.data and not job.data.get("generation")):
            previous = None
            job.data.pop("payload")
            job.data.pop("zstd_index", None)
            with suppress(OSError):
                (directory / (job.id + ".zst")).unlink(missing_ok=True)
        formats = ()
        if file_format in {"xml", "json", "csv"}:
            if previous:
                if previous["format"] in ("gz", "zst"):
                    formats = (previous["format"],)
            else:
                prefer_zstd = _offers_zstd(status) and sharing_codec.zstd_available()
                formats = ("zst", "gz") if prefer_zstd else ("gz",)
        stream.seek(0)
        digest = None
        for compressed_format in formats:
            archive_path = directory / (job.id + "." + compressed_format)
            try:
                stream, size, digest = _compressed_payload(
                    stack, job, stream, size, archive_path, check, pace, status
                )
            except (CompressionUnavailable, sharing_codec.CodecUnavailable):
                if previous:
                    raise Deferred()
                job.data.pop("zstd_index" if compressed_format == "zst" else "gzip_index", None)
                stream.seek(0)
            else:
                file_format = compressed_format
                break
        if isinstance(stream, VerifiedFile):
            digest = stream.sha256
        elif digest is None:
            hasher = hashlib.sha256()
            for chunk in _chunks(stream, size, pace):
                hasher.update(chunk)
            digest = hasher.hexdigest()
        metadata = {"source_sha256": source.sha256, "payload_sha256": digest,
                    "source_date": source.source_date, "plots_seen": source.plots_seen,
                    "format": file_format, "size": size}
        include_new_fields = status["state"] == "missing" and previous is None
        if include_new_fields or "original_format" in (previous or {}):
            metadata["original_format"] = source.original_format or original_format
        name = source.original_name if source.original_format else source.path.name
        if valid_original_name(name) and (include_new_fields or "original_name" in (previous or {})):
            metadata["original_name"] = name
        if previous is not None and previous != metadata:
            raise Rejected()
        if stream is not verified and isinstance(stream, (VerifiedFile, io.BytesIO)):
            raw.close()
        stream.seek(0)
        yield stream, metadata


class CloudTransport:
    def __init__(self, endpoint):
        self.endpoint = endpoint

    def _http(self, method, url, headers, chunks, storage=False):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if storage:
            allowed = host == "storage.yandexcloud.net" or host.endswith(".storage.yandexcloud.net")
        else:
            allowed = host == "functions.yandexcloud.net"
        if (not allowed or parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment):
            raise Rejected()
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection = http.client.HTTPSConnection(host, timeout=TIMEOUT)
        try:
            connection.request(method, target, body=chunks, headers=headers)
            response = connection.getresponse()
            body = response.read(MAX_REPLY + 1)
            if len(body) > MAX_REPLY:
                raise Deferred()
            if response.status // 100 != 2:
                if storage:
                    if b"<Code>NoSuchBucket</Code>" in body:
                        raise Rejected()
                    if (b"<Code>RequestExpired</Code>" in body or b"<Code>ExpiredToken</Code>" in body
                            or b"request has expired" in body.lower()):
                        raise ExpiredGrant()
                raise Deferred()
            return body
        finally:
            connection.close()

    def command(self, job, action, **data):
        data.update(action=action, job_id=job.id, token=job.credential, protocol=2,
                    generation=job.data.get("generation", 0))
        body = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        response = self._http("POST", self.endpoint, headers, body)
        return json.loads(response)

    def form(self, form, stream, size, check):
        boundary = secrets.token_hex(24)
        fields = []
        for name, value in form["fields"].items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not isinstance(value, str):
                raise Rejected()
            fields.append(('--' + boundary + '\r\nContent-Disposition: form-data; name="'
                           + name + '"\r\n\r\n' + value + '\r\n').encode("utf-8"))
        fields.append(('--' + boundary + '\r\nContent-Disposition: form-data; name="file"; '
                       'filename="data"\r\nContent-Type: application/octet-stream\r\n\r\n').encode("ascii"))
        trailer = ("\r\n--" + boundary + "--\r\n").encode("ascii")

        def body():
            yield from fields
            yield from _chunks(stream, size, check, SEND_BUFFER)
            yield trailer

        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary,
                   "Content-Length": str(sum(map(len, fields)) + size + len(trailer))}
        self._http("POST", form["url"], headers, body(), storage=True)

    def part(self, url, stream, length, md5, check):
        headers = {"Content-Length": str(length), "Content-MD5": md5}
        self._http("PUT", url, headers, _chunks(stream, length, check, SEND_BUFFER), storage=True)


def _state(response):
    if not isinstance(response, dict):
        raise Deferred()
    state = response.get("state")
    if state in ("rejected", "stopped"):
        raise Rejected()
    if state not in ("missing", "upload", "accepted", "verifying"):
        delay = response.get("retry_after", 0)
        raise Deferred(delay if type(delay) is int and 0 <= delay <= 30 * 86400 else 0)
    return state


class TransferWorker:
    def __init__(self, store, endpoint):
        self.store = store
        self.cloud = CloudTransport(endpoint)
        self.owner = secrets.token_hex(16)
        self.directory = store.directory / "payloads"
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def wake(self):
        self.ready.set()

    def stop(self):
        self.stopped.set()
        self.ready.set()
        if self.thread:
            self.thread.join(timeout=0.25)

    def _clean(self):
        with suppress(OSError):
            for path in self.directory.iterdir():
                match = re.fullmatch(r"([0-9a-f]{32})(\.(?:gz|zst)|-[A-Za-z0-9_-]+\.partial)", path.name)
                if match and self.store.active_id() != match.group(1):
                    path.unlink(missing_ok=True)

    def _run(self):
        while not self.stopped.is_set():
            self.ready.clear()
            try:
                with suppress(OSError):
                    self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if self.directory.is_symlink():
                    return
                self._clean()
                job = self.store.claim(self.owner)
                if job is not None:
                    self._attempt(job)
                    self._clean()
            except Exception:
                pass
            self.ready.wait(30)

    def _observe_upload(self, job, response):
        current = job.data.get("generation", 0)
        received = response.get("generation", 0)
        if type(received) is not int or received not in (0, 1) or received < current:
            raise Deferred()
        changes = {}
        if received != current:
            if "payload" not in job.data:
                raise Rejected()
            changes.update(generation=received, confirmed=[])
        if job.data.get("payload", {}).get("format") == "zst" and not job.data.get("payload_agreed"):
            changes["payload_agreed"] = True
        if changes:
            data = dict(job.data, **changes)
            if not self.store.checkpoint(job.id, self.owner, data):
                raise Deferred()
            job.data.update(data)
        return received != current

    def _finish_upload(self, job):
        if not self.store.await_verification(job, self.owner):
            raise Deferred()
        return _state(self.cloud.command(job, "finish"))

    def _start_upload(self, job, stream, metadata, check):
        for refresh in (False, True):
            check()
            response = self.cloud.command(job, "start", **metadata)
            state = _state(response)
            if state != "upload":
                return state
            changed = self._observe_upload(job, response)
            if refresh and changed:
                raise Deferred()
            check(source_now=True)
            try:
                self._upload(job, stream, metadata, response, check)
            except ExpiredGrant:
                if refresh:
                    raise
                stream.seek(0)
            else:
                check()
                return self._finish_upload(job)

    @staticmethod
    def _complete(job, response):
        size = job.data.get("payload", {}).get("size")
        part_size = response.get("part_size")
        if type(size) is not int or type(part_size) is not int or part_size <= 0:
            return False
        count = (size + part_size - 1) // part_size
        parts = response.get("confirmed")
        return (0 < count <= 10000 and isinstance(parts, list) and len(parts) == count
                and all(type(n) is int for n in parts) and set(parts) == set(range(1, count + 1)))

    def _attempt(self, job):
        next_renew = 0.0
        next_stat = 0.0
        uploading = False

        def check(*, source_now=False):
            nonlocal next_renew, next_stat
            if self.stopped.is_set():
                raise Deferred()
            now = time.monotonic()
            if uploading and (source_now or now >= next_stat):
                if not job.source.current():
                    raise Rejected()
                next_stat = now + 1
            if now >= next_renew:
                if not self.store.renew(job.id, self.owner):
                    raise Deferred()
                next_renew = now + 15

        try:
            check()
            response = self.cloud.command(job, "status")
            state = _state(response)
            if state == "verifying":
                self.store.await_verification(job, self.owner, status_only=True)
                raise Deferred()
            if state != "accepted":
                if state == "upload":
                    self._observe_upload(job, response)
                elif job.data.get("generation", 0):
                    raise Deferred()
                uploading = True
                check()
                if state == "upload" and self._complete(job, response):
                    with _open_regular(job.source.path) as raw:
                        VerifiedFile(raw, job.source.sha256, check, pace=CompressionPacer(check))
                    state = self._finish_upload(job)
                else:
                    if "verification_polls" in job.data:
                        resumed = self.store.resume_upload(job, self.owner)
                        if resumed is None:
                            return
                        job = resumed
                    with suppress(OSError):
                        for partial in self.directory.glob(job.id + "-*.partial"):
                            partial.unlink(missing_ok=True)
                    with _payload(job, self.directory, check, response) as (stream, metadata):
                        job.data["payload"] = metadata
                        if not self.store.checkpoint(job.id, self.owner, job.data):
                            raise Deferred()
                        next_stat = 0.0
                        state = self._start_upload(job, stream, metadata, check)
            if state == "verifying":
                self.store.await_verification(job, self.owner)
            if state != "accepted":
                raise Deferred()
            self.store.finish(job.id, self.owner, "accepted")
        except (Rejected, InvalidIndex, FileNotFoundError, zipfile.BadZipFile, gzip.BadGzipFile,
                EOFError, zlib.error):
            self.store.finish(job.id, self.owner, "rejected")
        except Exception as error:
            self.store.defer(job.id, self.owner, getattr(error, "delay", 0))

    def _upload(self, job, stream, metadata, response, check):
        size = metadata["size"]
        if "form" in response:
            self.cloud.form(response["form"], stream, size, check)
            return
        part_size = response.get("part_size")
        if type(part_size) is not int or part_size <= 0:
            raise Deferred()
        count = (size + part_size - 1) // part_size
        confirmed = set(response["confirmed"])
        if count > 10000 or any(type(i) is not int or i < 1 or i > count for i in confirmed):
            raise Deferred()
        missing = [i for i in range(1, count + 1) if i not in confirmed]
        buffered = isinstance(stream, IndexedStream) and part_size <= PART_BUFFER_LIMIT
        part = io.BytesIO() if buffered else stream
        checksums = {}
        if not buffered:
            pace = CompressionPacer(check)
            for number in missing:
                offset = (number - 1) * part_size
                stream.seek(offset)
                digest = hashlib.md5()
                for chunk in _chunks(stream, min(part_size, size - offset), pace):
                    digest.update(chunk)
                checksums[number] = base64.b64encode(digest.digest()).decode("ascii")
        for number in missing:
            check()
            offset = (number - 1) * part_size
            length = min(part_size, size - offset)
            stream.seek(offset)
            if buffered:
                _buffer_part(stream, length, check, part)
                checksums[number] = base64.b64encode(hashlib.md5(part.getbuffer()).digest()).decode("ascii")
            grant = self.cloud.command(job, "parts", number=number, md5=checksums[number])
            if _state(grant) != "upload":
                raise Deferred()
            self.cloud.part(grant["url"], part, length, checksums[number], check)
            confirmed.add(number)
            job.data["confirmed"] = sorted(confirmed)
            if not self.store.checkpoint(job.id, self.owner, job.data):
                raise Deferred()
