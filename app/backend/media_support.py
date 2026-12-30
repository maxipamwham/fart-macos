"""Use macOS first for local media. Never change the process PATH for an optional decoder."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

import app_paths

HEIF = {".heic", ".heif"}
PREFERENCE = app_paths.PREFERENCES.with_name("media.json")
HELP = "Open Settings → Storage & tools and choose a trusted FFmpeg installation with FFprobe."


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def selection():
    try:
        data = json.loads(PREFERENCE.read_text())
        if isinstance(data, dict) and all(isinstance(data.get(k), str) for k in ("path", "sha256")):
            return data
    except (OSError, ValueError):
        pass
    return None


def select(path):
    if path is None:
        PREFERENCE.unlink(missing_ok=True)
        return
    if not path.is_absolute() or path.name != "ffmpeg" or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Choose the executable named ffmpeg inside your installation’s bin folder.")
    probe_path = path.with_name("ffprobe")
    if not probe_path.is_file() or not os.access(probe_path, os.X_OK):
        raise ValueError("Choose an installation with ffprobe beside ffmpeg.")
    data = {"path": str(path)}
    for tool, key in ((path, "sha256"), (probe_path, "probe_sha256")):
        data[key] = fingerprint(tool)
        try:
            version = subprocess.check_output([tool, "-version"], timeout=15,
                                              stderr=subprocess.DEVNULL, text=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"Could not run {tool.name}.") from exc
        if not version.startswith(tool.name + " version "):
            raise ValueError(f"Could not verify {tool.name}.")
    PREFERENCE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=PREFERENCE.parent, delete=False) as tmp:
        json.dump(data, tmp)
    os.replace(tmp.name, PREFERENCE)


def external(*, probe=False):
    data = selection()
    if data:
        path = Path(data["path"])
        if probe:
            path = path.with_name("ffprobe")
        digest = data.get("probe_sha256" if probe else "sha256")
        try:
            if path.is_absolute() and path.is_file() and os.access(path, os.X_OK) and fingerprint(path) == digest:
                return str(path)
        except OSError:
            pass
        raise ValueError("The selected installation has changed or needs verification. " + HELP)
    raise ValueError("macOS could not read this media. " + HELP)


def native(*args, timeout=60):
    if app_paths.FROZEN:
        command = [app_paths.RESOURCES.parent / "MacOS/NativeMedia"]
    else:
        command = ["/usr/bin/swift", app_paths.RESOURCES / "app/NativeMedia.swift"]
    return subprocess.check_output([*command, *args], text=True, timeout=timeout, stderr=subprocess.DEVNULL)


def external_probe(path, *, groups=False):
    command = [external(probe=True), "-v", "error", "-show_streams", "-show_format", "-of", "json"]
    if groups:
        command.append("-show_stream_groups")
    try:
        return json.loads(subprocess.check_output([*command, path], stderr=subprocess.DEVNULL, timeout=60))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("Neither macOS nor the selected FFprobe could read this file.") from exc


def probe(path, kind=None):
    try:
        info = json.loads(native("probe", path))
        if any(kind is None or stream.get("codec_type") == kind for stream in info.get("streams", [])):
            return info
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return external_probe(path)


def heif_details(path):
    try:
        width, height = map(int, native("info", path).split())
        return width, height
    except (ValueError, OSError, subprocess.SubprocessError):
        # Keep registration independent of the ability to decode pixels.
        info = external_probe(path, groups=True)
        streams = info.get("streams", [])
        if not streams or streams[0].get("codec_name") != "hevc":
            raise ValueError("Unable to identify a HEIC image.")
        for group in info.get("stream_groups", []):
            if group.get("type") == "Tile Grid":
                for grid in group.get("components", []):
                    if grid.get("width") and grid.get("height"):
                        return grid["width"], grid["height"]
        return streams[0].get("width") or None, streams[0].get("height") or None


@contextmanager
def image_path(source):
    if not isinstance(source, (str, os.PathLike)) or Path(source).suffix.lower() not in HEIF:
        yield source
        return
    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder) / "image.jpg"
        try:
            native("image", source, dest)
        except (OSError, subprocess.SubprocessError):
            try:
                subprocess.run([external(), "-nostdin", "-v", "error", "-y", "-i", source,
                                "-frames:v", "1", "-q:v", "2", dest], check=True,
                               capture_output=True, timeout=90)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError("FFmpeg could not read this HEIC image. " + HELP) from exc
        yield dest


def sample(video, directory, interval):
    try:
        native("frames", video, directory, str(interval), timeout=3600)
        if (directory / "frame_001.jpg").is_file():
            return
    except (OSError, subprocess.SubprocessError):
        pass
    for frame in directory.glob("frame_*.jpg"):
        frame.unlink()
    try:
        subprocess.run([external(), "-nostdin", "-v", "error", "-y", "-i", video,
                        "-map", "0:V:0", "-vf", f"fps=1/{interval}:start_time=0:round=up,scale=320:-2",
                        directory / "frame_%03d.jpg"], check=True, capture_output=True, timeout=3600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Neither macOS nor the selected FFmpeg could extract video frames.") from exc


@contextmanager
def speech_pcm(source):
    """Yield a temporary signed 16-bit mono file, or None for silent video."""
    info = probe(source)
    if not any(stream.get("codec_type") == "audio" for stream in info["streams"]):
        yield None
        return
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "speech.pcm"
        try:
            native("audio", source, output, timeout=3600)
            if not output.stat().st_size:
                raise ValueError("Empty native audio")
        except (ValueError, OSError, subprocess.SubprocessError):
            output.unlink(missing_ok=True)
            try:
                subprocess.run([external(), "-nostdin", "-v", "error", "-i", source, "-map", "0:a:0",
                                "-ac", "1", "-ar", "16000", "-f", "s16le", output],
                               capture_output=True, check=True, timeout=3600)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError("Neither macOS nor the selected FFmpeg could decode audio.") from exc
        if not output.is_file() or not output.stat().st_size or output.stat().st_size % 2:
            raise ValueError("No usable speech samples were decoded.")
        yield output


def audio_samples(source):
    with speech_pcm(source) as pcm:
        if pcm is None:
            return None
        import numpy as np
        samples = np.fromfile(pcm, dtype="<i2").astype(np.float32)
        samples /= 32768.0
        return samples
