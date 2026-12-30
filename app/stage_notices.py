"""Stage a private offline notices preview from a verified 0.2.3 trial."""
import argparse
import hashlib
import json
import plistlib
import shutil
import subprocess
import zipfile
from pathlib import Path

from build_installer import NAME, ROOT, verify_arch
from installer_paths import verify

# Review inputs are tied to build 5. Refresh these only after a new payload review.
SOURCES = "c4c5f349d183c7da2df3985af3d0392d29b8025d7d1eccdebfeb5221d0ef3a93"
NOTICES = "9e65956d65e478240a680c519097856560be3f62f883e75caf5fbbeff285b3c7"


def reviewed_member(path, digest, member):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"Unreviewed archive: {path.name}")
        with zipfile.ZipFile(stream) as archive:
            return archive.read(member)


def verify_payload(contents, manifest):
    files, links = {}, {}
    for path in contents.rglob("*"):
        name = path.relative_to(contents).as_posix()
        if path.is_symlink():
            if path.readlink().is_absolute() or not path.resolve(strict=True).is_relative_to(contents.resolve()):
                raise ValueError(f"External link: {name}")
            links[name] = str(path.readlink())
        elif path.is_file():
            with path.open("rb") as stream:
                files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    for actual, expected in ((files, manifest["files"]), (links, manifest["symlinks"])):
        if actual != expected:
            changes = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
            raise ValueError(f"Payload differs from review: {changes[:5]}")


def stage(original, output, review, arch):
    manifest = json.loads(reviewed_member(review / "Application-and-recipes.zip", SOURCES,
                                          f"{arch}/payload.json"))
    notices = reviewed_member(review / "Third-party-notices.zip", NOTICES, "index.html")
    target = output / (NAME + ".app")
    if target.resolve().is_relative_to(original.resolve()):
        raise ValueError("Choose a separate preview directory")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", original], check=True)
    verify_arch(original, "x86_64" if arch == "intel" else "arm64")
    shutil.copytree(original, target, symlinks=True)
    contents = target / "Contents"
    verify_payload(contents, manifest)
    resources = contents / "Resources"
    for name in ("app/server.py", "app/backend/archive_settings.py", "docs/FART_User_Guide.html"):
        shutil.copyfile(ROOT / name, resources / name)
    (resources / "docs/Third-party-notices.html").write_bytes(notices)
    plist = contents / "Info.plist"
    info = plistlib.loads(plist.read_bytes())
    info["CFBundleVersion"] = "6"
    plist.write_bytes(plistlib.dumps(info))
    subprocess.run(["codesign", "--force", "--sign", "-", target], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", target], check=True)
    verify(target, [output.resolve()])
    print(f"Private build 6 preview: {target}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("review", type=Path)
    parser.add_argument("arch", choices=("arm64", "intel"))
    stage(**vars(parser.parse_args()))
