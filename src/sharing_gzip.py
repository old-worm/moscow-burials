import hashlib
import operator
import os
import re
import struct
import zipfile
import zlib
from bisect import bisect_right


BLOCK_SIZE = 4 * 1024 * 1024
READ_SIZE = 256 * 1024
HEADER = bytes.fromhex("1f 8b 08 00 00 00 00 00 04 ff")
_SHA256 = re.compile(r"[a-f0-9]{64}")


class InvalidIndex(ValueError):
    pass


class CompressionUnavailable(Exception):
    pass


def _version():
    return "/".join(getattr(zlib, name, "") for name in (
        "ZLIB_VERSION", "ZLIB_RUNTIME_VERSION", "ZLIBNG_VERSION", "ZLIBNG_RUNTIME_VERSION"
    ))


def _zlib_call(operation, *args):
    try:
        return operation(*args)
    except (zlib.error, MemoryError) as error:
        raise CompressionUnavailable() from error


def _deflate(source, length, final, pace, observe=None):
    compressor = _zlib_call(zlib.compressobj, 1, zlib.DEFLATED, -15)
    while length:
        count = min(READ_SIZE, length)
        pace()
        data = source.read(count)
        if not data or len(data) > count:
            raise EOFError("Invalid source length")
        length -= len(data)
        if observe is not None:
            observe(data)
        chunk = _zlib_call(compressor.compress, data)
        if chunk:
            yield chunk, False
    mode = zlib.Z_FINISH if final else zlib.Z_FULL_FLUSH
    yield _zlib_call(compressor.flush, mode), True


def _block_count(size):
    return max(1, (size + BLOCK_SIZE - 1) // BLOCK_SIZE)


def _position_source(source, offset, pace):
    position = source.tell()
    if position == offset:
        return
    if not isinstance(source, zipfile.ZipExtFile):
        source.seek(offset)
        return
    if position > offset:
        position = source.seek(0)
    while position < offset:
        pace()
        next_position = min(position + READ_SIZE, offset)
        position = source.seek(next_position)
        if position != next_position:
            raise EOFError("Invalid source length")


def _trailer(size, crc):
    return struct.pack("<II", crc, size & 0xffffffff)


def build_index(source, size, pace, write=None):
    if type(size) is not int or size < 0:
        raise ValueError("Invalid source size")
    _position_source(source, 0, pace)
    crc = 0
    digest = hashlib.sha256()
    offsets = [len(HEADER)]
    hashes = []

    def observe(data):
        nonlocal crc
        crc = zlib.crc32(data, crc)

    def emit(chunk):
        digest.update(chunk)
        if write is not None:
            write(chunk)

    emit(HEADER)
    count = _block_count(size)
    for block in range(count):
        raw_length = min(BLOCK_SIZE, size - block * BLOCK_SIZE)
        block_digest = hashlib.sha256()
        end = offsets[-1]
        for chunk, _ in _deflate(source, raw_length, block == count - 1, pace, observe):
            block_digest.update(chunk)
            end += len(chunk)
            emit(chunk)
        offsets.append(end)
        hashes.append(block_digest.hexdigest())
    trailer = _trailer(size, crc)
    emit(trailer)
    return {
        "version": 1, "zlib": _version(), "raw_size": size,
        "size": offsets[-1] + len(trailer), "sha256": digest.hexdigest(),
        "crc32": crc, "offsets": offsets, "hashes": hashes,
    }


def valid_block_index(index, size, header_size, trailer_size):
    if not isinstance(index, dict) or type(size) is not int or size < 0:
        return False
    offsets, hashes = index.get("offsets"), index.get("hashes")
    return (type(index.get("version")) is int and index["version"] == 1
            and type(index.get("raw_size")) is int and index["raw_size"] == size
            and type(index.get("size")) is int
            and isinstance(index.get("sha256"), str) and _SHA256.fullmatch(index["sha256"])
            and isinstance(hashes, list) and len(hashes) == _block_count(size)
            and all(isinstance(item, str) and _SHA256.fullmatch(item) for item in hashes)
            and isinstance(offsets, list) and len(offsets) == len(hashes) + 1
            and all(type(pos) is int for pos in offsets)
            and offsets[0] == header_size and offsets[-1] + trailer_size == index["size"]
            and all(offsets[i] < offsets[i + 1] for i in range(len(hashes))))


class IndexedStream:
    def __init__(self, size, offsets):
        self.size = size
        self.offsets = offsets
        self.position = 0
        self._pieces = None
        self._buffer = b""
        self._buffer_start = 0

    def close(self):
        if self._pieces is not None:
            self._pieces.close()
            self._pieces = None
        self._buffer = b""

    def tell(self):
        return self.position

    def seekable(self):
        return True

    def seek(self, offset, whence=os.SEEK_SET):
        offset = operator.index(offset)
        if whence == os.SEEK_CUR:
            offset += self.position
        elif whence == os.SEEK_END:
            offset += self.size
        elif whence != os.SEEK_SET:
            raise ValueError("Invalid seek origin")
        if offset < 0:
            raise ValueError("Negative seek position")
        end = self._buffer_start + len(self._buffer)
        if self._pieces is not None and not self._buffer_start <= offset <= end:
            if offset < end or bisect_right(self.offsets, end) != bisect_right(self.offsets, offset):
                self.close()
        self.position = offset
        return offset

    def read(self, n=-1):
        if n is not None:
            n = operator.index(n)
        end = self.size if n is None or n < 0 else min(self.position + n, self.size)
        parts = []
        while self.position < end:
            if self._pieces is None:
                self._pieces = self._from(self.position)
                self._buffer_start = self.position
                self._buffer = b""
            while self.position >= self._buffer_start + len(self._buffer):
                self._buffer_start += len(self._buffer)
                self._buffer = next(self._pieces, b"")
                if not self._buffer:
                    raise InvalidIndex("Truncated compressed stream")
            start = self.position - self._buffer_start
            count = min(end - self.position, len(self._buffer) - start)
            parts.append(self._buffer[start:start + count])
            self.position += count
        return b"".join(parts)


class IndexedGzip(IndexedStream):
    def __init__(self, source, size, index, pace):
        if (not valid_block_index(index, size, len(HEADER), 8) or index.get("zlib") != _version()
                or type(index.get("crc32")) is not int or not 0 <= index["crc32"] <= 0xffffffff):
            raise InvalidIndex("Invalid gzip index")
        self.source = source
        self.raw_size = size
        super().__init__(index["size"], index["offsets"])
        self.hashes = index["hashes"]
        self.trailer = _trailer(size, index["crc32"])
        self.pace = pace

    def _from(self, offset):
        if offset < len(HEADER):
            yield HEADER[offset:]
            offset = len(HEADER)
        start = bisect_right(self.offsets, offset) - 1
        skip = offset - self.offsets[start]
        for block in range(start, len(self.hashes)):
            raw_start = block * BLOCK_SIZE
            _position_source(self.source, raw_start, self.pace)
            raw_length = min(BLOCK_SIZE, self.raw_size - raw_start)
            expected = self.offsets[block + 1] - self.offsets[block]
            digest = hashlib.sha256()
            written = 0
            for chunk, end in _deflate(self.source, raw_length, block == len(self.hashes) - 1, self.pace):
                written += len(chunk)
                digest.update(chunk)
                if written > expected or (end and (written != expected or digest.hexdigest() != self.hashes[block])):
                    raise InvalidIndex("Gzip data differs from index")
                if skip >= len(chunk):
                    skip -= len(chunk)
                else:
                    yield chunk[skip:]
                    skip = 0
        yield self.trailer[skip:]
