import hashlib
from bisect import bisect_right

from src import sharing_codec
from src.sharing_gzip import (
    BLOCK_SIZE, READ_SIZE, IndexedStream, InvalidIndex, _block_count, _position_source, valid_block_index,
)


def _scratch(size):
    try:
        return bytearray(min(BLOCK_SIZE, size))
    except MemoryError as error:
        raise sharing_codec.CodecUnavailable("Cannot allocate Zstandard input buffer") from error


def _frame(source, scratch, length, pace):
    position = 0
    while position < length:
        pace()
        count = min(READ_SIZE, length - position)
        data = source.read(count)
        if not data or len(data) > count:
            raise EOFError("Invalid source length")
        scratch[position:position + len(data)] = data
        position += len(data)
    return sharing_codec.compress_frame(memoryview(scratch)[:length].toreadonly(), pace=pace)


def build_index(source, size, pace, write=None):
    if type(size) is not int or size <= 0:
        raise ValueError("Invalid source size")
    version = sharing_codec.codec_version()
    _position_source(source, 0, pace)
    digest = hashlib.sha256()
    offsets, hashes = [0], []
    scratch = _scratch(size)
    for block in range(_block_count(size)):
        length = min(BLOCK_SIZE, size - block * BLOCK_SIZE)
        frame = _frame(source, scratch, length, pace)
        offsets.append(offsets[-1] + len(frame))
        hashes.append(hashlib.sha256(frame).hexdigest())
        digest.update(frame)
        if write is not None:
            write(frame)
        del frame
    return {"version": 1, "codec": version, "level": 3, "block_size": BLOCK_SIZE, "raw_size": size,
            "size": offsets[-1], "sha256": digest.hexdigest(), "offsets": offsets, "hashes": hashes}


class IndexedZstd(IndexedStream):
    def __init__(self, source, size, index, pace):
        if (not valid_block_index(index, size, 0, 0) or not size
                or index.get("codec") != sharing_codec.codec_version()
                or index.get("level") != 3 or index.get("block_size") != BLOCK_SIZE):
            raise InvalidIndex("Invalid Zstandard index")
        super().__init__(index["size"], index["offsets"])
        self.source, self.raw_size, self.pace = source, size, pace
        self.hashes = index["hashes"]

    def _from(self, offset):
        first = bisect_right(self.offsets, offset) - 1
        skip = offset - self.offsets[first]
        scratch = _scratch(self.raw_size)
        for block in range(first, len(self.hashes)):
            pos = block * BLOCK_SIZE
            _position_source(self.source, pos, self.pace)
            frame = _frame(self.source, scratch, min(BLOCK_SIZE, self.raw_size - pos), self.pace)
            if (len(frame) != self.offsets[block + 1] - self.offsets[block]
                    or hashlib.sha256(frame).hexdigest() != self.hashes[block]):
                raise InvalidIndex("Zstandard frame differs from index")
            yield frame[skip:]
            del frame
            skip = 0
