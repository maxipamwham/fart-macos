"""Inspect GGUF metadata and tensor names without reading tensor payloads."""
from functools import lru_cache
import re

# GGUF v2/v3 primitive type widths. Strings and arrays have their own lengths.
_WIDTH = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
_LIMIT = 128 * 1024 * 1024
MTP_ERROR = ("MTP prediction head only · this file helps a full model predict extra tokens. "
             "It cannot run on its own, even with a vision projector")
INCOMPLETE = "Missing main model layers · choose a complete, single-file GGUF"


def head_name(name):
    # A suffix such as Qwen-with-MTP-Q4 can describe an integrated head.
    return bool(re.match(r"^mtp[._+-]", name, re.I))


def _inspect(stream, size):
    limit = min(size, _LIMIT)

    def read(n):
        if stream.tell() + n > limit:
            raise ValueError
        data = stream.read(n)
        if len(data) != n:
            raise ValueError
        return data

    def skip(n):
        if stream.tell() + n > limit:
            raise ValueError
        stream.seek(n, 1)

    def number(n=8):
        return int.from_bytes(read(n), "little")

    def name():
        n = number()
        if n > 4096:
            raise ValueError
        return read(n)

    if limit < 24 or read(4) != b"GGUF" or number(4) not in (2, 3):
        return None
    tensors, fields = number(), number()
    if tensors > 250000 or fields > 100000:
        raise ValueError
    layers = prediction = 0
    strings_left = 2000000
    for _ in range(fields):
        key, kind = name(), number(4)
        if kind == 8:
            skip(number())
        elif kind == 9:
            element, count = number(4), number()
            if element == 8:
                strings_left -= count
                if strings_left < 0:
                    raise ValueError
                for _ in range(count):
                    skip(number())
            else:
                skip(_WIDTH[element] * count)
        else:
            value = number(_WIDTH[kind])
            if key.endswith(b".block_count"):
                layers = value
            elif key.endswith(b".nextn_predict_layers"):
                prediction = value

    blocks = set()
    has_main_tensor = False
    for _ in range(tensors):
        tensor, dimensions = name(), number(4)
        if dimensions > 4:
            raise ValueError
        skip(8 * dimensions + 12)  # dimensions, type, data offset
        match = re.match(rb"blk\.(\d+)\.", tensor)
        if match:
            blocks.add(int(match[1]))
        if b".nextn." in tensor or b".mtp." in tensor:
            prediction = max(prediction, 1)
        elif match:
            has_main_tensor = True
    if prediction and not has_main_tensor:
        return MTP_ERROR
    if not blocks:
        return None
    if 0 not in blocks:
        return MTP_ERROR if prediction else INCOMPLETE
    if prediction and layers > prediction:
        # The optional prediction layers follow the ordinary transformer blocks.
        required = layers - prediction
        if sum(index < required for index in blocks) < required:
            return INCOMPLETE
    return ""


@lru_cache(maxsize=128)
def _cached(path, device, inode, size, modified, changed):
    with path.open("rb") as stream:
        try:
            return _inspect(stream, size)
        except (KeyError, ValueError):
            return None


def issue(path):
    stat = path.stat()
    result = _cached(path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if result is None and head_name(path.name):
        return MTP_ERROR
    return result or ""
