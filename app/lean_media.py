"""Select macOS media libraries at build time. Never modify the input runtime."""
from pathlib import Path
import subprocess

# Runtime-loaded backends are not necessarily recorded in Mach-O load commands.
DYNAMIC = ("libomp.", "libffi.")


def imports(paths):
    """Read load commands, excluding LC_ID_DYLIB even for Python extensions."""
    for start in range(0, len(paths), 40):
        batch = paths[start:start+40]
        output = subprocess.check_output(["otool", "-l", *batch], text=True)
        headers = {str(p) + ":": p for p in batch}
        current = None
        seen = set()
        dependency = False
        for line in output.splitlines():
            if line in headers:
                current = headers[line]
                seen.add(current)
                dependency = False
            elif line.strip().startswith("cmd "):
                cmd = line.split()[1]
                dependency = cmd.endswith("_DYLIB") and cmd != "LC_ID_DYLIB"
            elif dependency and line.strip().startswith("name "):
                if current is None:
                    raise ValueError("Unrecognized Mach-O header")
                yield current, line.strip()[5:].rsplit(" (offset ", 1)[0]
                dependency = False
        if seen != set(batch):
            raise ValueError(f"Unrecognized otool output for {set(batch) - seen}")


def select_libraries(prefix, *, ocr):
    prefix = prefix.resolve(strict=True)
    lib = prefix / "lib"
    tools = ["python3.13", "tesseract"] if ocr else []
    roots = {prefix / "bin" / name for name in tools}
    if ocr:
        roots.update(p.resolve(strict=True) for p in (lib / "python3.13").rglob("*")
                     if p.suffix in (".so", ".dylib"))
    aliases = {}
    for p in lib.glob("*.dylib"):
        real = p.resolve(strict=True)
        if real.parent != lib or not real.is_file() or (p.is_symlink() and p.readlink().is_absolute()):
            raise ValueError(f"Unsafe library path {p}")
        aliases[p] = real
        if ocr and p.name.startswith(DYNAMIC):
            roots.add(real)
    fixes = []
    seen = set()
    while roots:
        seen.update(roots)
        following = set()
        for binary, name in imports(sorted(roots)):
            if name.startswith(("/usr/lib/", "/System/Library/")):
                continue
            if name.startswith("@rpath/"):
                target = lib / name.removeprefix("@rpath/")
            elif name.startswith(("@loader_path/", "@executable_path/")):
                target = binary.parent / name.split("/", 1)[1]
            elif (binary.parent == lib and binary.name.startswith("libncurses")
                  and name.startswith("/") and Path(name).name in ("libtinfo.6.dylib", "libtinfow.6.dylib")):
                target = lib / Path(name).name
                fixes.append((binary.name, name, "@loader_path/" + target.name))
            else:
                raise ValueError(f"Nonrelocatable dependency {binary.name} -> {name}")
            resolved = target.resolve(strict=True)
            if resolved not in seen:
                if resolved.parent != lib or resolved not in aliases:
                    raise ValueError(f"Unstaged dependency {binary.name} -> {name}")
                following.add(resolved)
        roots = following
    kept = {p.name for p, real in aliases.items() if real in seen}
    print(f"Media libraries and aliases retained: {len(kept)} of {len(aliases)}")
    return kept, fixes


def relocate(lib, fixes):
    """Repair known conda re-exports only in the newly staged copy."""
    for filename, old, new in fixes:
        binary = lib / filename
        if binary.is_symlink():
            raise ValueError(f"Refusing to patch alias {filename}")
        subprocess.run(["install_name_tool", "-change", old, new, binary], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", binary], check=True)
        if (binary, new) not in set(imports([binary])):
            raise ValueError(f"Failed to relocate {filename}")


def stage_trial(original, bundle, *, ocr):
    """Clone an expanded app into a fresh trial folder with filtered libraries."""
    import shutil

    media = Path("Contents/Resources/MediaTools")
    lib = original / media / "lib"
    kept, fixes = select_libraries(original / media, ocr=ocr)

    def ignore(folder, files):
        if Path(folder) != lib:
            return set()
        return {n for n in files if n.endswith(".dylib") and n not in kept}

    shutil.copytree(original, bundle, symlinks=True, ignore=ignore)
    relocate(bundle / media / "lib", fixes)
    if select_libraries(bundle / media, ocr=ocr) != (kept, []):
        raise RuntimeError("Staged media dependency check failed")
