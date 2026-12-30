"""Build an internal macOS package from isolated, pre-staged runtimes."""
import argparse
import csv
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
NAME = "File Archive Research Tool"
IDENTIFIER = "local.fart.archive"
VERSION = "0.2.0"
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", ".git", ".venv")


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, target, symlinks=True, ignore=IGNORE)
    else:
        shutil.copy2(source, target)


def stage_pillow(packages, target):
    """Omit the unused AVIF plugin and its private codecs from the staged wheel."""
    excluded = shutil.ignore_patterns("AvifImagePlugin.py", "_avif.*", "libavif*.dylib")

    def ignore(folder, names):
        return IGNORE(folder, names) | excluded(folder, names)

    shutil.copytree(packages / "PIL", target / "PIL", symlinks=True, ignore=ignore)
    metadata, = packages.glob("pillow-*.dist-info")
    copy(metadata, target / metadata.name)
    record = target / metadata.name / "RECORD"
    with record.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.reader(stream))
    with record.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows(row for row in rows if not (
            row[0].startswith("PIL/") and not (target / row[0]).is_file()))


def stage_media(prefix, target, *, ocr, lean=False):
    if not ocr:
        return
    from lean_media import select_libraries, relocate
    kept, fixes = select_libraries(prefix, ocr=True)
    for tool in ("python3.13", "tesseract"):
        copy(prefix / "bin" / tool, target / "bin" / tool)
    for library in (prefix / "lib").glob("*.dylib"):
        if library.name not in kept:
            continue
        if library.is_symlink():
            (target / "lib").mkdir(exist_ok=True)
            (target / "lib" / library.name).symlink_to(library.readlink())
        else:
            copy(library, target / "lib" / library.name)
    relocate(target / "lib", fixes)
    if ocr:
        for name in ("lib/python3.13", "share/tessdata"):
            copy(prefix / name, target / name)
        if (prefix / "share/licenses").is_dir():
            copy(prefix / "share/licenses", target / "share/licenses")
        # Conda's script has an absolute build-time shebang. Resolve Python beside it.
        wrapper = target / "bin/ocrmypdf"
        wrapper.write_text('#!/bin/sh\nexec "${0%/*}/python3.13" -I -B -m ocrmypdf "$@"\n')
        wrapper.chmod(0o755)
    inventory = []
    for record in sorted((prefix / "conda-meta").glob("*.json")):
        info = json.loads(record.read_text())
        inventory.append({k: info.get(k) for k in ("name", "version", "build", "sha256", "license")})
        notices = Path(info["extracted_package_dir"]) / "info/licenses"
        if notices.is_dir():
            copy(notices, target / "Notices" / record.stem)
    (target / "inventory.json").write_text(json.dumps(inventory, indent=2))


def stage(work, bundle, arch, *, lean=False, reconstruction=None):
    intel = arch == "x86_64"
    minimum = "11.0" if intel else "13.0"
    python_cpu = "x86_64" if intel else "aarch64"
    contents = bundle / "Contents"
    resources = contents / "Resources"
    binary = contents / "MacOS/Launcher"
    binary.parent.mkdir(parents=True)
    subprocess.run(["xcrun", "swiftc", "-O", "-module-cache-path", work.resolve() / "swift-cache",
                    "-target", f"{arch}-apple-macosx{minimum}", ROOT / "app/Launcher.swift", "-o", binary], check=True)
    helper = binary.with_name("NativeMedia")
    subprocess.run(["xcrun", "swiftc", "-O", "-module-cache-path", work.resolve() / "swift-cache",
                    "-target", f"{arch}-apple-macosx{minimum}", ROOT / "app/NativeMedia.swift", "-o", helper], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", helper], check=True)
    info = dict(CFBundleExecutable="Launcher", CFBundleName=NAME, CFBundleIdentifier=IDENTIFIER,
                CFBundlePackageType="APPL", CFBundleVersion="2", CFBundleShortVersionString=VERSION,
                LSMinimumSystemVersion=minimum, NSPrincipalClass="NSApplication", NSHighResolutionCapable=True)
    if reconstruction:
        info.update(CFBundleVersion=reconstruction.build, CFBundleShortVersionString=reconstruction.version)
    from build_launcher import install_icon
    install_icon(contents, info)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    for name in ("LICENSE", "app/launcher.py", "app/server.py", "app/backend/inbox_registration_sources.zip",
                 "db/schema_audio_v1.sql", "docs/FART_User_Guide.html", "docs/Quill_Provenance.txt",
                 "docs/The_Night_Shift.png", "docs/Quill_Portrait.png"):
        copy(ROOT / name, resources / name)
    for module in (ROOT / "app/backend").glob("*.py"):
        copy(module, resources / "app/backend" / module.name)
    python = work / f"python/cpython-3.13.18-macos-{python_cpu}-none"
    for name in ("bin/python3.13", "lib/libpython3.13.dylib", "lib/python3.13"):
        copy(python / name, resources / "Runtime" / name)
    from installer_paths import relocate_python
    relocate_python(resources / "Runtime")
    packages = work / "core/lib/python3.13/site-packages"
    stage_pillow(packages, resources / "Packages")
    for name in ("pymupdf", "striprtf"):
        copy(packages / name, resources / "Packages" / name)
        metadata, = packages.glob(name + "-*.dist-info")
        copy(metadata, resources / "Packages" / metadata.name)
    if not intel:
        for item in (work / "speech").iterdir():
            if item.name not in ("bin", "__pycache__", ".DS_Store", ".lock"):
                copy(item, resources / "Speech" / item.name)
        engine = resources / "llama.cpp"
        copy(work / "engine" if reconstruction else ROOT / "build/llama.cpp", engine)
    elif reconstruction:
        from build_intel_cpu import stage_engine
        stage_engine(work, resources / "llama.cpp")
    if reconstruction:
        reconstruction.stage_media_and_notices(work, resources)
    else:
        stage_media(work / "media", resources / "MediaTools", ocr=not intel, lean=lean)
    verify_media(resources, ocr=not intel)
    for path in bundle.rglob("*"):
        if path.is_symlink() and (path.readlink().is_absolute() or not path.resolve(strict=True).is_relative_to(bundle)):
            raise ValueError(f"External or broken link: {path}")
        if path.suffix.lower() in {".db", ".sqlite", ".gguf"}:
            raise ValueError(f"Unexpected user data: {path}")
    subprocess.run(["codesign", "--force", "--sign", "-", bundle], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)


def verify_media(resources, *, ocr):
    """Reject stale tools and FFmpeg shared libraries anywhere in the payload."""
    forbidden = ("libavcodec.", "libavdevice.", "libavfilter.", "libavformat.", "libavutil.",
                 "libswresample.", "libswscale.", "libpostproc.", "libx265", "libde265", "libheif",
                 "_pillow_heif", "pillow_heif", "ffmpeg-", "ffprobe-",
                 "libavif.", "libaom.", "libdav1d.")
    for path in resources.parent.rglob("*"):
        name = path.name.lower()
        if (name in {"ffmpeg", "ffprobe", "ffplay"} or name.startswith(forbidden)
                or (name.startswith("_avif.") and path.suffix in {".so", ".dylib"})):
            raise ValueError(f"Unexpected bundled media component: {path.name}")
    media = resources / "MediaTools"
    if ocr:
        for tool in ("tesseract", "ocrmypdf", "python3.13"):
            if not (media / "bin" / tool).is_file():
                raise ValueError(f"Missing OCR tool: {tool}")
        if not list((media / "lib").glob("liblzo2*.dylib")):
            raise ValueError("Missing LZO library")


def verify_arch(bundle, arch):
    contents = bundle / "Contents"
    for name in ("MacOS/Launcher", "MacOS/NativeMedia", "Resources/Runtime/bin/python3.13"):
        subprocess.run(["xcrun", "lipo", contents / name, "-verify_arch", arch], check=True)


def package(bundle, output, version=VERSION):
    if output.exists():
        raise FileExistsError(output)
    from installer_paths import verify
    verify(bundle, [bundle.resolve().parent])
    media = bundle / "Contents/Resources/MediaTools"
    verify_media(media.parent, ocr=(media / "bin/tesseract").exists())
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        root = Path(scratch) / "root"
        copy(bundle, root / bundle.name)
        manifest = Path(scratch) / "components.plist"
        manifest.write_bytes(plistlib.dumps([dict(RootRelativeBundlePath=bundle.name,
            BundleIsRelocatable=False, BundleIsVersionChecked=True, BundleHasStrictIdentifier=True,
            BundleOverwriteAction="upgrade")]))
        temp = Path(scratch) / output.name
        subprocess.run(["pkgbuild", "--root", root, "--install-location", "/Applications",
                        "--identifier", IDENTIFIER, "--version", version,
                        "--component-plist", manifest, "--ownership", "recommended", temp], check=True)
        temp.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--arch", choices=("arm64", "x86_64"), default="arm64")
    parser.add_argument("--lean-media", action="store_true", help="Stage only required media libraries and runtime backends")
    parser.add_argument("--package", action="store_true", help="Package a previously staged and tested app")
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    bundle = work / (NAME + ".app")
    if args.package:
        subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)
        verify_arch(bundle, args.arch)
        label = "intel-bigsur-trial" if args.arch == "x86_64" else "arm64-internal"
        if args.lean_media and args.arch == "arm64":
            from lean_media import select_libraries
            prefix = bundle / "Contents/Resources/MediaTools"
            kept, fixes = select_libraries(prefix, ocr=args.arch == "arm64")
            if fixes or kept != {p.name for p in (prefix / "lib").glob("*.dylib")}:
                parser.error("Stage and test with --lean-media before packaging")
            label += "-lean"
        package(bundle, ROOT / "build" / f"FART-{VERSION}-{label}.pkg")
    else:
        stage(work, bundle, args.arch, lean=args.lean_media)
