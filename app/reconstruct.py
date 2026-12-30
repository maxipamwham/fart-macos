"""Build private trial installers from toolchain outputs without an existing app."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from build_installer import verify_media, NAME, ROOT, copy, package, stage, stage_media, verify_arch
from installer_paths import verify


def run(*args):
    subprocess.run(args, check=True)


def write_notices(resources):
    """Index actual license files in this build. Supplementary review is separate."""
    texts = {}
    for folder in ("Runtime", "Packages", "Speech", "llama.cpp", "MediaTools"):
        for path in sorted((resources / folder).rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            if not ("Notices" in path.parts or "licenses" in path.parts or
                    any(word in path.name.lower() for word in ("license", "copying", "notice", "copyright"))):
                continue
            raw = path.read_bytes()
            if b"\0" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin1")
            texts.setdefault(text, []).append(str(path.relative_to(resources)))
    if not texts:
        raise ValueError("No bundled license texts")
    target = resources / "docs/Third-party-notices.html"
    with target.open("w", encoding="utf-8") as page:
        page.write('<!doctype html><html lang="en"><meta charset="utf-8"><title>Third-party notices</title>'
                   '<style>body{max-width:70rem;margin:2rem auto;font:16px system-ui;overflow-wrap:anywhere}'
                   'summary{cursor:pointer;padding:.5rem}pre{white-space:pre-wrap}</style>'
                   '<h1>Third-party notices</h1><p>Internal build. Bundled texts only. '
                   'Supplementary license and attribution review is pending.</p>')
        for text, paths in texts.items():
            page.write('<details><summary>' + '<br>'.join(map(html.escape, paths)) +
                       '</summary><pre>' + html.escape(text) + '</pre></details>')
        page.write('</html>')


class Reconstruction:
    version = "0.2.4"
    build = "29"

    def __init__(self, label):
        self.label = label
        self.arch = {"intel": "x86_64", "arm64": "arm64"}[label]

    def stage_media_and_notices(self, work, resources):
        if self.label == "arm64":
            target = resources / "MediaTools"
            with tempfile.TemporaryDirectory(dir=work) as scratch:
                media = Path(scratch) / "media"
                # Previously prepared OCR environments may contain an optional HEIF plugin.
                shutil.copytree(work / "media", media, symlinks=True, ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", ".DS_Store", "_pillow_heif*", "pillow_heif*",
                    "pillow-heif-*", "x265-*", "libx265*", "libde265*", "libheif*"))
                stage_media(media, target, ocr=True, lean=True)
            rows = json.loads((target / "inventory.json").read_text())
            if any(r["name"] in ("ffmpeg", "openh264") for r in rows):
                raise ValueError("Unexpected codec package in OCR environment")
        write_notices(resources)

    def check(self, bundle, work):
        verify_arch(bundle, self.arch)
        verify(bundle, [work])
        resources = bundle / "Contents/Resources"
        if not (resources / "docs/Third-party-notices.html").is_file():
            raise ValueError("Missing offline notices")
        engine = resources / "llama.cpp/llama-server"
        run("xcrun", "lipo", engine, "-verify_arch", self.arch)
        run(engine, "--version")
        verify_media(resources, ocr=self.label == "arm64")
        run(sys.executable, "-B", ROOT / "app/verify_installer.py", bundle)

    def build_package(self, work, output):
        bundle = output / NAME
        bundle = bundle.with_suffix(".app")
        package_path = output / f"FART-{self.version}-{self.label}-build{self.build}.pkg"
        if output.exists():
            raise FileExistsError(output)
        stage(work / self.label, bundle, self.arch, reconstruction=self)
        self.check(bundle, work)
        package(bundle, package_path, self.version)
        expanded = output / "expanded"
        run("pkgutil", "--expand-full", package_path, expanded)
        extracted = expanded / "Payload" / bundle.name
        run("diff", "-qr", bundle, extracted)
        self.check(extracted, work)
        with package_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        (output / "SHA256SUMS").write_text(f"{digest}  {package_path.name}\n")
        print(f"Verified {package_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("label", choices=("intel", "arm64"))
    args = parser.parse_args()
    Reconstruction(args.label).build_package(args.work.resolve(strict=True), args.output.resolve())
