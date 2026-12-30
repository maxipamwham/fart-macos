"""Compare a staged MediaTools directory with the matching original, offline."""
import argparse
from pathlib import Path
import subprocess
import tempfile


def run(root, tool, *args):
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TESSDATA_PREFIX": str(root / "share/tessdata")}
    return subprocess.check_output([root / "bin" / tool, *args], env=env, timeout=90)


def reference_listing(expected, option, without_openh264):
    """Only the explicit OpenH264 wrapper entries may disappear."""
    if not without_openh264 or option not in ("-encoders", "-decoders"):
        return expected
    rows = expected.splitlines(keepends=True)
    omitted = [row for row in rows if row.split()[1:2] == [b"libopenh264"]]
    if len(omitted) != 1:
        raise RuntimeError("Expected one OpenH264 entry in the reference build")
    return b"".join(row for row in rows if row not in omitted)


def compare(original, trial, *, without_openh264=False, native_hevc=False, samples=()):
    def compare_sample(source, video):
        same("ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", source)
        same("ffmpeg", "-v", "error", "-i", source, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-")
        if video:
            same("ffmpeg", "-v", "error", "-i", source, "-an", "-vf", "fps=2,scale=160:-2",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
            same("ffmpeg", "-v", "error", "-i", source, "-an", "-vf",
                 "fps=1/1:start_time=0:round=up,scale=320:-2", "-c:v", "mjpeg", "-f", "image2pipe", "-")
        print(f"Matched {source.name} metadata and decoded samples")

    def same(tool, *args):
        expected = run(original, tool, *args)
        if tool == "ffmpeg" and args[0] == "-hide_banner":
            expected = reference_listing(expected, args[-1], without_openh264)
        actual = run(trial, tool, *args)
        if native_hevc and tool == "ffmpeg" and args[0] == "-hide_banner":
            omit = {"-encoders": {b"hevc_videotoolbox", b"hevc_vulkan"},
                    "-decoders": {b"hevc", b"imm5"}, "-filters": {b"yadif_videotoolbox"}}.get(args[-1], set())
            if args[-1] == "-filters" and b"yadif_videotoolbox" in actual:
                omit = set()
            expected = b"".join(row for row in expected.splitlines(keepends=True)
                                if not omit.intersection(row.split()[1:2]))
        if not expected or actual != expected:
            raise RuntimeError(f"Output mismatch for {tool} {args}")

    for option in ("-encoders", "-decoders", "-filters", "-formats", "-protocols", "-hwaccels",
                   "-devices", "-bsfs", "-pix_fmts", "-sample_fmts"):
        same("ffmpeg", "-hide_banner", option)
    print("Matched all ten FFmpeg capability lists" + (" with native HEVC exclusions" if native_hevc else "") + (" except the two OpenH264 entries" if without_openh264 else ""))
    if (original / "bin/tesseract").exists():
        def languages(root):
            return run(root, "tesseract", "--list-langs").splitlines()[1:]
        if not languages(original) or languages(original) != languages(trial):
            raise RuntimeError("OCR language list changed")
        modules = "curses, readline, pikepdf, pypdfium2" + ("" if native_hevc else ", pillow_heif")
        run(trial, "python3.13", "-I", "-B", "-c", "import " + modules)
        print("Matched OCR languages and loaded OCR extensions")
    with tempfile.TemporaryDirectory(prefix="Media comparison ") as scratch:
        # Only the reference tool creates fixtures. The trial decodes identical bytes.
        encoder = ("libopenh264" if b"libopenh264" in run(original, "ffmpeg", "-hide_banner", "-encoders")
                   else "mpeg4")
        if encoder == "mpeg4" and not samples:
            raise ValueError("Supply an H.264 movie with --sample when the reference lacks OpenH264")
        for ext, video, audio in (
            ("mp4", encoder, "aac"), ("mov", "mpeg4", "alac"),
            ("webm", "libvpx-vp9", "libopus"), ("mkv", "ffv1", "flac"),
            ("mp3", None, "libmp3lame"), ("wav", None, "pcm_s16le"),
            ("m4a", None, "aac"), ("flac", None, "flac"),
        ):
            source = Path(scratch) / f"Sample record.{ext}"
            args = ["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440"]
            if video:
                args.extend(["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=8", "-c:v", video])
            run(original, "ffmpeg", *args, "-t", "1", "-c:a", audio, source)
            compare_sample(source, video)
    for sample in samples:
        compare_sample(sample, True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--without-openh264", action="store_true", help="Allow only the removal of the two libopenh264 entries")
    parser.add_argument("--native-hevc", action="store_true", help="Compare a macOS-only HEVC rebuild with the earlier runtime")
    parser.add_argument("--sample", type=Path, action="append", default=[], help="Additional short movie with audio")
    args = parser.parse_args()
    compare(args.original.resolve(strict=True), args.trial.resolve(strict=True),
            without_openh264=args.without_openh264, native_hevc=args.native_hevc, samples=args.sample)
