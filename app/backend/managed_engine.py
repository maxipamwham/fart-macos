"""Manage one optional, local llama.cpp process. Never stop an external server."""
import atexit
import json
import os
import platform
from pathlib import Path
import re
import struct
import secrets
import socket
import subprocess
import model_download
import gguf_layers
import threading
import time
import urllib.request

import app_paths
import context_window

ROOT = (app_paths.RESOURCES if app_paths.FROZEN
        else app_paths.RESOURCES / "build") / "llama.cpp"
CONTEXT = context_window.DEFAULT
BINARY = ROOT / "llama-server"


DRAFT_ERROR = ("Draft model only · requires a compatible main model and speculative decoding. "
               "F.A.R.T. cannot load this file on its own, even with a vision projector")


def draft_name(name):
    return bool(re.search(r"(?:^|[._+-])(?:dspark|dflash|draft|drafter)(?:[._+-]|$)", name, re.I))


def _metadata_string(header, key):
    # GGUF strings have a uint64 length. Bound both the scan and the value.
    marker = struct.pack("<Q", len(key)) + key + struct.pack("<I", 8)
    pos = header.find(marker)
    if pos < 0:
        return b""
    pos += len(marker)
    size = int.from_bytes(header[pos:pos+8], "little")
    if size > 128 or pos + 8 + size > len(header):
        return b""
    return header[pos+8:pos+8+size].lower()


def file_issue(path, *, projector=False):
    with path.open("rb") as stream:
        header = stream.read(65536)
    if not header.startswith(b"GGUF"):
        return "This file does not have a GGUF header"
    kind = _metadata_string(header, b"general.type")
    arch = _metadata_string(header, b"general.architecture")
    if kind == b"adapter":
        return "Adapter only · this adapter requires a base model"
    if arch in (b"dflash", b"dspark") or kind == b"draft":
        return DRAFT_ERROR
    is_visual = arch == b"clip" or kind in (b"mmproj", b"clip-vision")
    if projector:
        if not is_visual and (kind == b"model" or arch in (b"qwen2", b"qwen2vl")):
            return "Expected a vision projector · choose the matching mmproj file"
    elif is_visual or "mmproj" in path.name.lower():
        return "Vision projector only · choose the main model first"
    elif draft_name(path.name):
        return DRAFT_ERROR
    else:
        return gguf_layers.issue(path)
    return ""


def checked_file(value, *, projector=False):
    path = Path(value).expanduser()
    if not path.is_absolute() or path.suffix.lower() != ".gguf" or not path.is_file():
        raise ValueError("Choose an existing local GGUF file.")
    reason = file_issue(path, projector=projector)
    if reason:
        raise ValueError(reason + ". Choose a complete model in Model Manager → Recommended.")
    return str(path.resolve())


class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.child = self.server = self.key = None
        self.context = self.thinking = None
        self.override = self.model_max = self.context_reason = None

    def running(self):
        with self.lock:
            return self.child is not None and self.child.poll() is None

    def stop(self):
        with self.lock:
            if self.running():
                self.child.terminate()
                try:
                    self.child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
            self.child = self.server = self.key = None
            self.context = self.thinking = None
            self.override = self.model_max = self.context_reason = None

    def start(self, server, opener, *, window=0):
        with self.lock:
            model_download.verify_files(server)
            if self.running() and self.server == server and self.override == window:
                return self.key
            if not BINARY.is_file():
                raise ValueError("The built-in engine is missing. Choose an external server in Settings.")
            model = checked_file(server.model)
            projector = checked_file(server.projector, projector=True) if server.projector else None
            with Path(model).open("rb") as stream:
                architecture = _metadata_string(stream.read(65536), b"general.architecture")
            info = context_window.profile(model, projector, architecture)
            if window and info.maximum and window > info.maximum:
                raise ValueError(f"Manual context exceeds the model limit of {info.maximum:,} tokens.")
            reloading = self.child is not None
            self.stop()
            size, reason = context_window.choose(info, window, reloading)
            with socket.socket() as probe:
                try:
                    # A just-stopped local server can still have TIME_WAIT sockets.
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    probe.bind(("127.0.0.1", server.port))
                    probe.listen(1)
                except OSError as error:
                    raise ValueError("The built-in engine port is busy. Choose another port in Settings.") from error
            args = [BINARY, "--offline", "--no-webui", "--host", "127.0.0.1",
                    "--port", str(server.port), "-m", model, "--alias", server.alias,
                    "-c", str(size), "-np", "1"]
            if intel_trial():
                args.extend(["--threads", "4", "--threads-batch", "4"])
            if projector:
                args.extend(["--mmproj", projector])
            else:
                args.append("--no-mmproj")
            self.key = secrets.token_urlsafe(32)
            env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "LANG", "PATH") if k in os.environ}
            env["LLAMA_API_KEY"] = self.key
            self.child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.server = server
            self.context, self.override = size, window
            self.model_max, self.context_reason = info.maximum, reason
            try:
                deadline = time.monotonic() + 120
                while self.running() and time.monotonic() < deadline:
                    try:
                        req = urllib.request.Request(server.base + "/v1/models",
                            headers={"Authorization": "Bearer " + self.key})
                        with opener(req, timeout=2) as response:
                            items = json.load(response)["data"]
                        if any(item.get("id") == server.alias for item in items) and self.running():
                            # Only trust the current slot, never the GGUF training context.
                            props = urllib.request.Request(server.base + "/props",
                                headers={"Authorization": "Bearer " + self.key})
                            try:
                                with opener(props, timeout=5) as response:
                                    info = json.load(response)
                                actual = info["default_generation_settings"]["n_ctx"]
                                if type(actual) is int and actual > 0:
                                    self.context = min(actual, size)
                                self.thinking = "enable_thinking" in (info.get("chat_template") or "")
                            except (OSError, ValueError, KeyError, TypeError):
                                # Older engines can still run with the launch configuration.
                                pass
                            break
                    except (OSError, ValueError, KeyError):
                        pass
                    time.sleep(.3)
                else:
                    code = self.child.poll()
                    if code is None:
                        raise ValueError("Model loading timed out after 120 seconds. Free memory or try a smaller model.")
                    raise ValueError(f"llama.cpp exited during loading (code {code}). "
                                     "Check the GGUF and any paired projector, or try a smaller model.")
                if window and self.context != window:
                    raise ValueError("The model could not supply the requested window. Choose Automatic.")
                return self.key
            except BaseException:
                self.stop()
                raise


engine = Engine()
atexit.register(engine.stop)


def intel_trial():
    return app_paths.FROZEN and platform.machine() == "x86_64"


def available():
    major = platform.mac_ver()[0].split(".")[0]
    if not major.isdigit():
        return False
    supported = (intel_trial() and int(major) >= 11
                 or platform.machine() == "arm64" and int(major) >= 14)
    return supported and BINARY.is_file() and os.access(BINARY, os.X_OK)
