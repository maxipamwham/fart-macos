"""Pinned downloads for the built-in model manager. No archive content enters these requests."""
from dataclasses import dataclass
import hashlib
import http.client
import os
import secrets
from pathlib import Path
import shutil
import tempfile
import threading
import urllib.request

import app_paths

REPO = "https://huggingface.co/ggml-org/Qwen2.5-VL-7B-Instruct-GGUF"
REVISION = "508edd0afaa66bb9e9f40587acc2184f02daf1f6"
FILES = (
    ("Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf", 4683072032,
     "9258bf05b12686d097ff3b6b18d968ab393649780aa2b3cd67fec43d50554392"),
    ("mmproj-Qwen2.5-VL-7B-Instruct-f16.gguf", 1354162912,
     "c24a7f5fcfc68286f0a217023b6738e73bea4f11787a43e8238d4bb1b8604cde"),
)
TOTAL = sum(size for _, size, _ in FILES)
ROOT = app_paths.PREFERENCES.parent / "Models" / "Qwen2.5-VL-7B"
EXISTING = Path.home() / ".lmstudio/models/lmstudio-community/Qwen2.5-VL-7B-Instruct-GGUF"


def available_pair():
    for pair in [(ROOT / FILES[0][0], ROOT / FILES[1][0]),
                 (EXISTING / FILES[0][0], EXISTING / "mmproj-model-f16.gguf")]:
        try:
            if all(p.is_file() and p.stat().st_size == f[1] for p, f in zip(pair, FILES)):
                return pair
        except OSError:
            continue
    return None


def target_pair():
    return available_pair() or tuple(ROOT / name for name, _, _ in FILES)


@dataclass(frozen=True)
class Package:
    title: str
    use: str
    memory: str
    testing: str
    root: Path
    repo: str
    revision: str
    files: tuple

    @property
    def total(self):
        return sum(size for _, size, _ in self.files)

    @property
    def paths(self):
        return tuple(self.root / name for name, _, _ in self.files)

    def installed(self):
        try:
            return all(path.is_file() and path.stat().st_size == size
                       for path, (_, size, _) in zip(self.paths, self.files))
        except OSError:
            return False


def catalog():
    return {
        "vision": Package("Qwen 2.5 VL 7B", "Photos, scanned PDF pages, video frames and text",
                          "8–12 GB", "Tested with an alternate build of these weights",
                          ROOT, REPO, REVISION, FILES),
        "nemotron": Package("Nemotron 3.5 Bolt E4B Artemis", "Document text and readable PDFs",
                            "Tested on a 24 GB Apple silicon Mac", "Check OCR and attribution. Vision quality has not been established.",
                            ROOT.parent / "hf-bf7e5d422dbad16b8c23a0bcb05ac41a6e0055cc9dea818389c22ae766fc9c21",
                            "https://huggingface.co/turintech/Nemotron-3.5-Bolt-E4B-Artemis-GGUF",
                            "05bdadeeeab4678c065cf425ba7368c56f5dd224",
                            (("Nemotron-3.5-Bolt-E4B-Artemis-IQ2_M.gguf", 3480122688,
                              "6afb7f5a2b1c9f00a9c04de930ccebfbcfb6458fdea989741696ab5474bd8a3c"),
                             ("mmproj-F16.gguf", 990373664,
                              "f5bd27685711d5135a2f9336bd2323ed1d2cb96c813e213e41d1abcdf584ba7c"))),
        "text": Package("Qwen 2.5 1.5B Instruct", "Quick text summaries and simple extractions",
                        "2–4 GB", "Tested on four sample documents. Verify dates, references and witness accounts.", ROOT.parent / "Qwen2.5-1.5B",
                        "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF",
                        "91cad51170dc346986eccefdc2dd33a9da36ead9",
                        (("qwen2.5-1.5b-instruct-q4_k_m.gguf", 1117320736,
                          "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"),)),
    }


def package(key):
    if key not in catalog():
        raise ValueError("Choose a model from Recommended.")
    return catalog()[key]


class Transfer:
    def __init__(self, key="vision", item=None, manifest=None):
        self.token = secrets.token_urlsafe(16)
        self.key = key
        self.package = item or package(key)
        if key == "nemotron":
            from hf_models import manifest as download_record
            manifest = download_record(self.package)
        self.manifest = manifest
        self.status = "idle"
        self.error = ""
        self.done = 0
        self.cancel = threading.Event()

    def run(self):
        try:
            self.fetch()
            self.status = "complete"
        except InterruptedError:
            self.status = "cancelled"
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.error = str(exc) if isinstance(exc, ValueError) else "Check the network and available disk space."
            self.status = "failed"

    def fetch(self):
        item = self.package
        root = item.root
        if item.installed() or (self.key == "vision" and available_pair()):
            raise ValueError("A matching model is already available.")
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.path.lexists(root):
            raise ValueError("The model folder already exists. Select its GGUF files manually.")
        if shutil.disk_usage(root.parent).free < item.total + 512 * 1024**2:
            raise ValueError("Insufficient disk space. Allow at least 512 MiB beyond the download size.")
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".download-") as folder:
            for name, expected, digest in item.files:
                if self.cancel.is_set():
                    raise InterruptedError
                url = f"{item.repo}/resolve/{item.revision}/{name}"
                checksum = hashlib.sha256()
                size = 0
                with urllib.request.urlopen(url, timeout=60) as response, (Path(folder) / name).open("xb") as output:
                    if not response.geturl().startswith("https://"):
                        raise ValueError("The download requires HTTPS.")
                    while chunk := response.read(1024 * 1024):
                        if self.cancel.is_set():
                            raise InterruptedError
                        size += len(chunk)
                        if size > expected:
                            raise ValueError("Unexpected model file size.")
                        checksum.update(chunk)
                        output.write(chunk)
                        self.done += len(chunk)
                if size != expected or checksum.hexdigest() != digest:
                    raise ValueError("Model verification failed. No files were installed.")
            if self.cancel.is_set():
                raise InterruptedError
            if os.path.lexists(root):
                raise ValueError("The destination changed during download.")
            if self.manifest is not None:
                for path in item.paths:
                    with (Path(folder) / path.name).open("rb") as model:
                        if model.read(4) != b"GGUF":
                            raise ValueError("The downloaded file has no GGUF header.")
                (Path(folder) / "model.json").write_bytes(self.manifest)
            Path(folder).rename(root)


current = Transfer()


# Keep only successful checks for unchanged files in this process. Explicit
# verification always reads the bytes again, even for an already loaded model.
_checked = {}


def verify_files(server, *, fresh=False):
    from hf_models import installed
    references = {}
    for package in [*catalog().values(), *(item for _, item in installed(include_incomplete=True))]:
        for path, (_, size, digest) in zip(package.paths, package.files):
            references[path] = (size, digest)
    results = []
    for role, name in (("Model", server.model), ("Vision projector", server.projector)):
        if not name:
            continue
        path = Path(name)
        expected = references.get(path)
        if expected is None:
            if path.parent.parent == ROOT.parent and path.parent.name.startswith("hf-"):
                raise ValueError(f"{role} download record is missing or invalid. Download the package again.")
            results.append((role, False))
            continue
        size, digest = expected
        def signature():
            stat = path.stat()
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, digest
        stamp = signature()
        if fresh or _checked.get(path) != stamp:
            _checked.pop(path, None)
            if stamp[2] != size:
                raise ValueError(f"{role} integrity check failed. File size changed. Download the package again.")
            checksum = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(4 * 1024 * 1024):
                    checksum.update(chunk)
            if stamp != signature() or checksum.hexdigest() != digest:
                raise ValueError(f"{role} integrity check failed. SHA-256 mismatch or file changed. Download the package again.")
            _checked[path] = stamp
        results.append((role, True))
    return results
