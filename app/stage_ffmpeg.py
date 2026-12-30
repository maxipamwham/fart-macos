"""Stage a matching FFmpeg 9.1 rebuild into a separate copy of a lean Mac app."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess

from build_installer import verify_arch
from lean_media import imports, select_libraries

SOURCE_SHA256 = "a7a5c7219a9232e2017f7584922b50e96c1d6d7b55737184f94e394a229d13c7"
FAMILIES = ("libavcodec", "libavdevice", "libavfilter", "libavformat", "libavutil", "libswresample", "libswscale")


def stage(original, prefix, target, arch):
    original = original.resolve(strict=True)
    target = target.resolve()
    if target.resolve().is_relative_to(original):
        raise ValueError("Use a separate output folder")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", original], check=True)
    verify_arch(original, arch)
    media = Path("Contents/Resources/MediaTools")
    old = original / media
    dest = target / media
    names = {"ffmpeg", "ffprobe"}
    libs = {p.name for p in (prefix / "lib").glob("*.dylib")}
    expected = {p.name for p in (old / "lib").glob("*.dylib") if p.name.split(".")[0] in FAMILIES}
    if libs != expected or {n.split(".")[0] for n in libs} != set(FAMILIES):
        raise ValueError(f"Unexpected FFmpeg library versions: {libs ^ expected}")

    def ignore(folder, files):
        if Path(folder) == old / "lib":
            return {f for f in files if f in libs or f.startswith("libopenh264.")}
        if Path(folder) == old / "bin":
            return names
        if Path(folder) == old / "Notices":
            return {f for f in files if f.startswith("openh264-")}
        return set()

    shutil.copytree(original, target, symlinks=True, ignore=ignore)
    for folder, entries in (("bin", names), ("lib", libs)):
        for name in sorted(entries):
            source = prefix / folder / name
            out = dest / folder / name
            if source.is_symlink():
                if str(source.readlink()) not in libs or folder != "lib":
                    raise ValueError(f"Unexpected link {source}")
                out.symlink_to(source.readlink())
                continue
            shutil.copy2(source, out)
            subprocess.run(["xcrun", "lipo", out, "-verify_arch", arch], check=True)
            subprocess.run(["codesign", "--force", "--sign", "-", out], check=True)
    for item in target.rglob("*"):
        if item.is_symlink() and (item.readlink().is_absolute() or not item.resolve(strict=True).is_relative_to(target)):
            raise ValueError(f"Unsafe link: {item}")
    inventory = dest / "inventory.json"
    records = [r for r in json.loads(inventory.read_text()) if r["name"] != "openh264"]
    ffmpeg, = [r for r in records if r["name"] == "ffmpeg"]
    if ffmpeg["version"] != "9.1.0":
        raise ValueError("Expected the FFmpeg 9.1.0 baseline")
    ffmpeg.update(build="local-native-avc", sha256=None, source_sha256=SOURCE_SHA256, license="LGPL-3.0-or-later")
    inventory.write_text(json.dumps(records, indent=2))
    notice, = (dest / "Notices").glob("ffmpeg-*")
    notice.rename(notice.parent / "ffmpeg-9.1.0-local-native-avc")
    libraries = [f for f in dest.rglob("*") if f.suffix in (".dylib", ".so") and not f.is_symlink()]
    for binary, dep in imports(sorted(libraries) + [dest / "bin" / n for n in names]):
        if "openh264" in dep.lower():
            raise ValueError(f"OpenH264 dependency in {binary}")
    _, fixes = select_libraries(dest, ocr=arch == "arm64")
    if fixes or any(dest.rglob("*openh264*")):
        raise ValueError("Unexpected runtime files or relocation needed")
    for option in ("-encoders", "-decoders"):
        listing = subprocess.check_output([dest / "bin/ffmpeg", "-hide_banner", option], text=True)
        if "libopenh264" in listing or (option == "-decoders" and " h264 " not in listing):
            raise ValueError(f"Unexpected H.264 capabilities in {option}")
    subprocess.run(["codesign", "--force", "--sign", "-", target], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", target], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("prefix", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--arch", required=True, choices=("arm64", "x86_64"))
    args = parser.parse_args()
    stage(args.original, args.prefix, args.output / args.original.name, args.arch)
