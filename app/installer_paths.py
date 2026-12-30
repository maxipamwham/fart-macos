"""Remove local Python paths during staging and audit macOS release trees."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


def relocate_python(runtime):
    lib = runtime / "lib/libpython3.13.dylib"
    subprocess.run(["install_name_tool", "-id", "@rpath/" + lib.name, lib], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", lib], check=True)
    config, = (runtime / "lib/python3.13").glob("_sysconfigdata*.py")
    source = config.read_text()
    match = re.search(r"""^\s*['"]prefix['"]:\s*['"](/[^'"]+)['"]""", source, re.M)
    if not match:
        raise ValueError("Cannot identify standalone Python prefix")
    # Use the actual bundle location even for an expanded app outside /Applications.
    prefix = match.group(1)
    text = source.replace(prefix, "{runtime_root}")
    if "{runtime_root}" in source or len(prefix.split("/")) < 3:
        raise ValueError("Unexpected Python prefix")
    text += """
from pathlib import Path as _Path
_runtime_root = str(_Path(__file__).resolve().parents[2])
for _key, _value in build_time_vars.items():
    if isinstance(_value, str):
        build_time_vars[_key] = _value.replace("{runtime_root}", _runtime_root)
del _Path, _runtime_root, _key, _value
"""
    compile(text, config.name, "exec")
    config.write_text(text)


def needles(extra=()):
    locations = {str(Path.home()), str(Path(__file__).resolve().parents[1]), *map(str, extra)}
    tmp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    if str(tmp).startswith(("/var/folders/", "/private/var/folders/")):
        locations.add(str(tmp.parent))
    return {s.encode(enc) for s in locations if len(s) > 4 for enc in ("utf8", "utf-16le", "utf-16be")}


def findings(root, extra=()):
    marks = needles(extra)
    def contains(data):
        return any(token in data for token in marks)

    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if contains(os.fsencode(rel)):
            yield rel
        if p.is_symlink():
            if p.readlink().is_absolute() or not p.resolve(strict=True).is_relative_to(root.resolve()):
                raise ValueError(f"Unsafe link: {rel}")
            if contains(os.fsencode(p.readlink())):
                yield rel
        elif p.is_file():
            if contains(p.read_bytes()):
                yield rel
            if p.suffix.lower() == ".zip":
                with zipfile.ZipFile(p) as z:
                    for f in z.infolist():
                        if contains(f.filename.encode()) or contains(z.read(f)):
                            yield rel / f.filename


def verify(root, extra=()):
    matches = list(findings(root, extra))
    if matches:
        raise ValueError(f"Local build paths in {len(matches)} entries: {matches[:6]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--exclude-prefix", action="append", default=[])
    args = parser.parse_args()
    verify(args.root.resolve(strict=True), args.exclude_prefix)
    print("Local path scan passed")
