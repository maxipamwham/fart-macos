"""Restage a verified Native AVC app with clean conda packages and a rebuilt Intel engine."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
from build_installer import verify_arch
from installer_paths import relocate_python, verify


def restage(original, prefix, output, engine=None):
    original = original.resolve(strict=True)
    target = output.resolve() / original.name
    arch = "x86_64" if engine else "arm64"
    if target.is_relative_to(original) or target.exists():
        raise ValueError("Expected a fresh, separate output folder")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", original], check=True)
    verify_arch(original, arch)
    shutil.copytree(original, target, symlinks=True)
    resources = target / "Contents/Resources"
    media = resources / "MediaTools"
    relocate_python(resources / "Runtime")
    if engine:
        subprocess.run(["xcrun", "lipo", engine, "-verify_arch", arch], check=True)
        binary = resources / "llama.cpp/llama-server"
        shutil.copy2(engine, binary)
        subprocess.run(["codesign", "--force", "--sign", "-", binary], check=True)
    inventory = json.loads((media / "inventory.json").read_text())
    hashes = {p["sha256"] for p in inventory if p.get("sha256")}
    count = 0
    for record in sorted((prefix / "conda-meta").glob("*.json")):
        package = json.loads(record.read_text())
        if package.get("sha256") not in hashes:
            raise ValueError(f"Unmatched package {record.stem}")
        # Only restage files originally relocated by conda. Preserve lean selection.
        paths = json.loads((Path(package["extracted_package_dir"]) / "info/paths.json").read_text())
        for entry in paths["paths"]:
            if not entry.get("prefix_placeholder"):
                continue
            path = Path(entry["_path"])
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Invalid package path")
            dest = media / path
            if not dest.is_file() or dest.is_symlink():
                continue
            if not dest.resolve().is_relative_to(media):
                raise ValueError(f"Unsafe destination {path}")
            if path.name in ("libncurses.6.dylib", "libncursesw.6.dylib"):
                continue  # Already repaired to use @loader_path by the lean builder.
            source = prefix / path
            if source.is_symlink() or not source.resolve(strict=True).is_relative_to(prefix.resolve()):
                raise ValueError(f"Unexpected input {path}")
            shutil.copy2(source, dest)
            if entry.get("file_mode") == "binary":
                subprocess.run(["xcrun", "lipo", dest, "-verify_arch", arch], check=True)
                subprocess.run(["codesign", "--force", "--sign", "-", dest], check=True)
            count += 1
    print(f"Restaged {count} conda files")
    verify_arch(target, arch)
    subprocess.run(["codesign", "--force", "--sign", "-", target], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", target], check=True)
    verify(target, [prefix.resolve().parent.parent, output.resolve()])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("prefix", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--intel-engine", type=Path)
    args = parser.parse_args()
    restage(args.original, args.prefix, args.output, args.intel_engine)
