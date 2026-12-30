"""Stage the verified Apple silicon inference engine for an offline build."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

VERSION = "b13269"
URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{VERSION}/llama-{VERSION}-bin-macos-arm64.tar.gz"
SHA256 = "49f83d844a8cdeb0466e40c6abc5cc3c360c890643d8836b3b6c498f55344aaf"


def stage(destination, archive=None):
    destination.parent.mkdir(exist_ok=True, parents=True)
    if destination.exists():
        raise FileExistsError(f"Choose an empty staging location. Already present: {destination}")
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        work = Path(folder)
        if not archive:
            archive = work / "engine.tar.gz"
            with urllib.request.urlopen(URL, timeout=90) as response, archive.open("wb") as f:
                shutil.copyfileobj(response, f)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
            raise ValueError("llama.cpp release checksum mismatch")
        with tarfile.open(archive) as release:
            release.extractall(work, filter="data")
        source = work / f"llama-{VERSION}"
        target = work / "engine"
        target.mkdir()
        for name in ["llama-server", "LICENSE", "libllama-server-impl.dylib",
                     *(path.name for path in source.glob("*.1.dylib") if path.name.count(".") == 2)]:
            shutil.copy2(source / name, target / name)
        subprocess.run([target / "llama-server", "--version"], check=True, timeout=30)
        target.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--destination", type=Path,
                        default=Path(__file__).resolve().parents[1] / "build/llama.cpp")
    args = parser.parse_args()
    stage(args.destination, args.archive)
