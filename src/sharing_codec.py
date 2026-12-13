import sys
from functools import lru_cache
from importlib import import_module, metadata


class CodecUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _backend():
    for name in ("compression.zstd", "backports.zstd", "pyzstd"):
        try:
            return import_module(name)
        except (ImportError, OSError):
            continue
    return None


def zstd_available():
    return _backend() is not None


def codec_module_name():
    module = _backend()
    if module is None:
        raise CodecUnavailable("Zstandard is unavailable")
    return module.__name__


def codec_version():
    name = codec_module_name()
    if name == "compression.zstd":
        version = ".".join(map(str, sys.version_info[:3]))
    else:
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError as exc:
            raise CodecUnavailable("Missing encoder version") from exc
    library = ".".join(map(str, _backend().zstd_version_info))
    return f"{name}/{version}/libzstd/{library}"


def compress_frame(data, pace=None):
    block = memoryview(data).cast("B")
    if not 0 < len(block) <= 4 << 20:
        raise ValueError("Invalid Zstandard frame size")
    name = codec_module_name()
    module = _backend()
    if name == "pyzstd":
        param = module.CParameter
        options = {param.compressionLevel: 3, param.nbWorkers: 0, param.checksumFlag: 1}
    else:
        param = module.CompressionParameter
        options = {param.compression_level: 3, param.nb_workers: 0, param.checksum_flag: 1}
    try:
        encoder = module.ZstdCompressor(options) if name == "pyzstd" else module.ZstdCompressor(options=options)
    except (module.ZstdError, MemoryError) as exc:
        raise CodecUnavailable("Cannot initialize Zstandard") from exc
    pieces = []
    stride = 256 << 10
    for start in range(0, len(block), stride):
        if pace is not None:
            pace()
        try:
            pieces.append(encoder.compress(block[start:start + stride]))
        except (module.ZstdError, MemoryError) as exc:
            raise CodecUnavailable("Cannot encode Zstandard frame") from exc
    if pace is not None:
        pace()
    try:
        pieces.append(encoder.flush())
        return b"".join(pieces)
    except (module.ZstdError, MemoryError) as exc:
        raise CodecUnavailable("Cannot finish Zstandard frame") from exc
