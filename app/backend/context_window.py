"""Plan a single llama.cpp slot. Memory estimates are conservative, not reservations."""
from dataclasses import dataclass
from pathlib import Path
import re
import struct
import subprocess
import time
import threading

GIB = 1 << 30
MIN_CACHE_PER_TOKEN = 32768
MINIMUM = 4096
DEFAULT = 16384
AUTO_MAX = 65536
MAXIMUM = 262144
STEP = 256


def preferences(values):
    mode = values.get("context_mode", "auto")
    raw = str(values.get("context_tokens", DEFAULT)).strip()
    if mode not in ("auto", "manual"):
        raise ValueError("Choose Automatic or Manual for the context window.")
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 6
            and MINIMUM <= int(raw) <= MAXIMUM and int(raw) % STEP == 0):
        raise ValueError(f"Choose a context window from {MINIMUM:,} to {MAXIMUM:,} tokens in steps of {STEP}.")
    return dict(context_mode=mode, context_tokens=int(raw))


def override(values):
    prefs = preferences(values)
    return prefs["context_tokens"] if prefs["context_mode"] == "manual" else 0


@dataclass(frozen=True)
class Profile:
    maximum: int
    cache_per_token: int
    model_bytes: int
    vision: bool


def profile(model, projector, architecture):
    """Read common GGUF uint32 metadata without deserializing tensors or vocabulary."""
    with Path(model).open("rb") as stream:
        header = stream.read(1024 * 1024)
    def number(field):
        key = architecture + b"." + field
        marker = struct.pack("<Q", len(key)) + key + struct.pack("<I", 4)
        offset = header.find(marker)
        end = offset + len(marker)
        if offset < 0 or end + 4 > len(header):
            return 0
        return struct.unpack_from("<I", header, end)[0]

    maximum = number(b"context_length")
    layers = number(b"block_count")
    heads = number(b"attention.head_count")
    kv = number(b"attention.head_count_kv") or heads
    width = number(b"embedding_length") // heads if heads else 0
    key = number(b"attention.key_length") or width
    value = number(b"attention.value_length") or width
    # Assume full attention at every layer and two-byte keys and values.
    # This deliberately overestimates the cache on hybrid architectures.
    cache = layers * kv * (key + value) * 2 if key and value else 0
    size = Path(model).stat().st_size
    if projector:
        size += Path(projector).stat().st_size
    return Profile(maximum, cache, size, bool(projector))


def memory():
    """Sample after the previous model exits. Do not count swap or compressed pages."""
    try:
        def read(*args):
            return subprocess.check_output(args, text=True, timeout=3, stderr=subprocess.DEVNULL)
        total = int(read("/usr/sbin/sysctl", "-n", "hw.memsize"))
        stats = read("/usr/bin/vm_stat")
        page = int(re.search(r"page size of (\d+)", stats)[1])
        pages = sum(int(re.search(r"Pages " + kind + r":\s+(\d+)", stats)[1])
                    for kind in ("free", "inactive", "speculative"))
        return total, min(total, pages * page)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        return None


class MemoryShortage(ValueError):
    pass


def plan(info, available, manual=0):
    if manual:
        preferences(dict(context_mode="manual", context_tokens=manual))
    ceiling = min(info.maximum or DEFAULT, MAXIMUM)
    if ceiling < MINIMUM:
        raise ValueError(f"Model context limit is {ceiling:,} tokens. The minimum context window is "
                         "4,096 tokens. Changing the response limit cannot help. Choose another model.")
    if manual > ceiling:
        raise ValueError(f"Manual context exceeds the model limit of {ceiling:,} tokens."
                         if info.maximum else "Unknown model limit. Use Automatic or at most 16,384 tokens.")
    if available is None:
        ceiling = min(ceiling, DEFAULT)
        reason = "Memory reading unavailable"
    else:
        total, reclaimable = available
        # Leave at least one quarter for macOS, and keep 1 GiB of current headroom.
        room = min(total * 3 // 4, reclaimable - GIB)
        room -= info.model_bytes + (2 if info.vision else 1) * GIB
        cost = max(info.cache_per_token or 524288, MIN_CACHE_PER_TOKEN)
        # Leave a further 20% of the cache budget for runtime allocations.
        capacity = max(0, room) * 4 // (5 * cost)
        ceiling = min(ceiling, capacity)
        reason = "Memory estimate and model limit"
    if not info.cache_per_token or not info.maximum:
        ceiling = min(ceiling, DEFAULT)
        reason = "Limited model metadata"
    ceiling -= ceiling % STEP
    if ceiling < MINIMUM:
        raise MemoryShortage("Too little estimated memory for the minimum context window of 4,096 tokens. "
                             "Changing the response limit cannot help. Close applications or choose a smaller model.")
    if manual:
        if manual > ceiling:
            raise MemoryShortage(f"Manual context exceeds the estimated budget of {ceiling:,} tokens. "
                             "Choose Automatic, lower the context window or free memory.")
        return manual, "Manual override"
    target = min(ceiling, AUTO_MAX)
    return target // 1024 * 1024, reason

def choose(info, manual, reloading):
    # Metal allocations may remain wired briefly after llama-server exits.
    # Measure again on reload instead of treating the old allocation as a new app.
    if reloading:
        time.sleep(0.6)
    for attempt in (1, 2):
        sample = memory()
        try:
            return plan(info, sample, manual)
        except MemoryShortage:
            if attempt == 1:
                time.sleep(1.5)
                continue
            raise
        finally:
            report = getattr(threading.current_thread(), "report_load", None)
            if report:
                cost = max(info.cache_per_token or 524288, MIN_CACHE_PER_TOKEN)
                report(dict(available=sample[1] if sample else None, model=info.model_bytes,
                            overhead=(2 if info.vision else 1) * GIB, ceiling=info.maximum or None,
                            cache=cost * (manual or MINIMUM), tokens=manual or MINIMUM, attempt=attempt))
