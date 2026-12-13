from __future__ import annotations

import os
import posixpath
import struct
import re
import zipfile
import zlib
from xml.parsers import expat


def check_zip_directory(stream):
    position = stream.tell()
    try:
        record = zipfile._EndRecData(stream)
        if (not record or record[zipfile._ECD_ENTRIES_TOTAL] > 4096
                or record[zipfile._ECD_SIZE] > 2 << 20):
            raise ValueError("Invalid ZIP directory")
    finally:
        stream.seek(position)


def _xml_root(zf, entry, full=False):
    parser = expat.ParserCreate(namespace_separator="|")
    root, targets = [], []

    def start(tag, attrs):
        tag = tag.rsplit("|", 1)[-1]
        if not root:
            root.append(tag)
        if full and tag == "Relationship" and attrs.get("TargetMode") != "External":
            targets.append(attrs["Target"])

    def reject(*_):
        raise ValueError("Invalid package XML")

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = reject
    size = zf.getinfo(entry).file_size
    if full and size > 1 << 20:
        raise ValueError("Oversized package relationships")
    try:
        with zf.open(entry) as source:
            consumed = 0
            while full or not root:
                block = source.read(4096)
                consumed += len(block)
                if not root and consumed > 65536:
                    reject()
                parser.Parse(block, not block)
                if not block:
                    break
    except (expat.ExpatError, KeyError) as err:
        raise ValueError("Invalid package XML") from err
    return root[0], targets


_COMPONENTS = (
    (r"\[Content_Types\]\.xml", "Types"),
    (r"xl/workbook\.xml", "workbook"), (r"xl/styles\.xml", "styleSheet"),
    (r"xl/sharedStrings\.xml", "sst"), (r"xl/worksheets/sheet[0-9]+\.xml", "worksheet"),
    (r"docProps/core\.xml", "coreProperties"), (r"docProps/(?:app|custom)\.xml", "Properties"),
    (r"xl/theme/theme[0-9]+\.xml", "theme"), (r"xl/calcChain\.xml", "calcChain"),
    (r"xl/tables/table[0-9]+\.xml", "table"), (r"xl/comments[0-9]+\.xml", "comments"),
    (r"xl/metadata\.xml", "metadata"),
)


def check_xlsx(zf):
    files = [entry.filename for entry in zf.infolist() if not entry.is_dir()]
    if len(files) != len(set(files)) or not any(re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", n) for n in files):
        raise ValueError("Invalid workbook")
    content = set()
    links = {}
    for name in files:
        directory, filename = posixpath.split(name)
        if posixpath.basename(directory) == "_rels" and filename.endswith(".rels"):
            owner = posixpath.join(posixpath.dirname(directory), filename[:-5])
            root, targets = _xml_root(zf, name, full=True)
            if root != "Relationships":
                raise ValueError("Invalid relationships")
            base = posixpath.dirname(owner)
            links[owner] = {posixpath.normpath(posixpath.join(base, target)).lstrip("/") for target in targets}
            continue
        required = next((tag for pattern, tag in _COMPONENTS if re.fullmatch(pattern, name)), None)
        if not required or _xml_root(zf, name)[0] != required:
            raise ValueError("Unsupported workbook component")
        content.add(name)
    if links:
        seen, pending = {""}, [""]
        while pending:
            for target in links.get(pending.pop(), ()):
                if target not in seen:
                    seen.add(target)
                    pending.append(target)
        if content - {"[Content_Types].xml"} != seen - {""} or set(links) - seen:
            raise ValueError("Unreferenced workbook component")
    else:
        minimal = {"xl/workbook.xml", "xl/sharedStrings.xml", "xl/styles.xml", "[Content_Types].xml",
                   "xl/worksheets/sheet1.xml"}
        if not content <= minimal:
            raise ValueError("Incomplete workbook relationships")


def _safe_extra(extra, info):
    sizes = [info.file_size, info.compress_size, info.header_offset]
    while extra:
        if len(extra) < 4:
            return False
        kind, n = struct.unpack_from("<HH", extra)
        data, extra = extra[4:4+n], extra[4+n:]
        if len(data) != n:
            return False
        if kind == 1:
            fields = ((sizes[0],), (sizes[1],), (sizes[2],), tuple(sizes[:2]),
                      (sizes[0], sizes[2]), tuple(sizes[1:]), tuple(sizes))
            if not any(data == struct.pack("<" + "Q" * len(values), *values) for values in fields):
                return False
        elif kind == 0x5455:
            if n not in (5, 9, 13) or data[0] & ~7:
                return False
        else:
            return False
    return True


def single_deflate(stream, size, pace=None, info=None):
    decoder = zlib.decompressobj(-15 if info else 31)
    if info and info.compress_type == zipfile.ZIP_STORED:
        decoder = None
    remaining = size
    decoded = crc = 0
    pending = b""
    while remaining or pending:
        if pace:
            pace()
        if not pending:
            pending = stream.read(min(remaining, 64 << 10))
            if not pending:
                return False
            remaining -= len(pending)
        data = decoder.decompress(pending, 256 << 10) if decoder else pending
        decoded += len(data)
        if (decoder and decoder.unused_data) or (info and decoded > info.file_size):
            return False
        if info:
            crc = zlib.crc32(data, crc)
        pending = decoder.unconsumed_tail if decoder else b""
    return ((decoder is None or decoder.eof)
            and (info is None or (decoded == info.file_size and crc == info.CRC)))


def plain_zip(stream, archive, *, pace=None):
    end = zipfile._EndRecData(stream)
    stream.seek(0, os.SEEK_END)
    if (archive.comment or end is None or
            end[zipfile._ECD_LOCATION] + zipfile.sizeEndCentDir != stream.tell()):
        return False
    tail_size = end[zipfile._ECD_LOCATION] - (archive.start_dir + end[zipfile._ECD_SIZE])
    if tail_size not in (0, zipfile.sizeEndCentDir64 + zipfile.sizeEndCentDir64Locator):
        return False
    position = 0
    for info in sorted(archive.infolist(), key=lambda item: item.header_offset):
        if (info.header_offset != position or info.comment or not _safe_extra(info.extra, info)
                or info.filename != info.orig_filename or info.flag_bits & 1
                or (info.is_dir() and info.file_size)
                or (info.compress_type == zipfile.ZIP_STORED and info.compress_size != info.file_size)
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            return False
        stream.seek(position)
        header = stream.read(zipfile.sizeFileHeader)
        if len(header) != zipfile.sizeFileHeader:
            return False
        fields = struct.unpack(zipfile.structFileHeader, header)
        if (fields[0] != zipfile.stringFileHeader or fields[zipfile._FH_GENERAL_PURPOSE_FLAG_BITS] != info.flag_bits
                or fields[zipfile._FH_COMPRESSION_METHOD] != info.compress_type):
            return False
        if not info.flag_bits & 8 and (
            fields[zipfile._FH_CRC] != info.CRC
            or fields[zipfile._FH_COMPRESSED_SIZE] not in (info.compress_size, 0xffffffff)
            or fields[zipfile._FH_UNCOMPRESSED_SIZE] not in (info.file_size, 0xffffffff)
        ):
            return False
        name = stream.read(fields[zipfile._FH_FILENAME_LENGTH])
        if name != info.filename.encode("utf-8" if info.flag_bits & 0x800 else "cp437"):
            return False
        extra = stream.read(fields[zipfile._FH_EXTRA_FIELD_LENGTH])
        if not _safe_extra(extra, info):
            return False
        position = stream.tell() + info.compress_size
        if not single_deflate(stream, info.compress_size, pace, info):
            return False
        if info.flag_bits & 8:
            stream.seek(position)
            prefix = stream.read(4)
            if prefix != b"PK\x07\x08":
                stream.seek(position)
            descriptor_format = "<IQQ" if fields[zipfile._FH_UNCOMPRESSED_SIZE] == 0xffffffff else "<III"
            descriptor = stream.read(struct.calcsize(descriptor_format))
            if (len(descriptor) != struct.calcsize(descriptor_format)
                    or struct.unpack(descriptor_format, descriptor) != (info.CRC, info.compress_size, info.file_size)):
                return False
            position = stream.tell()
    return position == archive.start_dir
