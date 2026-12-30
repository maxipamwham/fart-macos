"""Read-only application resources and per-user storage. Import creates no files."""
import os
from pathlib import Path
import sys


_ROOT = Path(__file__).resolve().parents[2]
FROZEN = getattr(sys, "frozen", False) or (
    _ROOT.name == "Resources" and _ROOT.parent.name == "Contents"
    and (_ROOT / "Runtime/bin/python3.13").is_file())


def resource_root():
    if getattr(sys, "frozen", False):
        root = Path(sys._MEIPASS)
        resources = root.parent / "Resources"
        if root.name == "Frameworks" and resources.is_dir():
            return resources
        return root
    return _ROOT


def research_root(home):
    current = home / "AI Research Archive"
    legacy = home / "AI RESEARCH ARCHIVE"
    if legacy.is_dir() and (not current.exists() or current.samefile(legacy)):
        return legacy
    return current


RESOURCES = resource_root()
SCHEMA = RESOURCES / "db/schema_audio_v1.sql"
BACKEND = RESOURCES / "app/backend"
LEGACY_OUTPUT = None if FROZEN else RESOURCES / "test_output"
HOME = Path.home()
RESEARCH = research_root(HOME)
DATABASES = RESEARCH / "Databases"
PROCESSING = RESEARCH / "Processing"
CACHE = HOME / "Library/Caches/FART"
PREFERENCES = HOME / "Library/Application Support/FART/archives.json"


def archive_folder(database, name):
    beside = database.parent / name
    if database.parent == DATABASES.resolve() and not beside.exists():
        return RESEARCH / name
    return beside


def configure_media(root=None):
    """Limit managed OCR commands to the bundled tools and macOS utilities."""
    if root is None:
        root = RESOURCES / ("MediaTools" if FROZEN else "build/MediaTools")
        if not FROZEN and not root.is_dir():
            return
    tools = root / "bin"
    # In managed environments a missing component must not silently use Homebrew.
    os.environ["PATH"] = os.pathsep.join([str(tools), "/usr/bin:/bin:/usr/sbin:/sbin"])
    data = root / "share/tessdata"
    os.environ["TESSDATA_PREFIX"] = str(data)
