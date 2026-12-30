"""Exercise the bundled server on a private ephemeral port with a disposable home."""
from contextlib import contextmanager
import html
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler
import zipfile

# The port override belongs to this test process only. Never use the live listener.
BOOT = """
import http.server, runpy, sys
from pathlib import Path
bind = http.server.HTTPServer.server_bind
def ephemeral(self):
    self.server_address = ('127.0.0.1', 0)
    bind(self)
    (Path.home() / 'port').write_text(str(self.server_address[1]))
http.server.HTTPServer.server_bind = ephemeral
runpy.run_path(sys.argv[1], run_name='__main__')
"""


@contextmanager
def isolated(resources, home):
    command = [resources / "Runtime/bin/python3.13", "-I", "-B", "-S", "-c", BOOT,
               resources / "app/launcher.py"]
    env = dict(HOME=str(home), PATH="/usr/bin:/bin:/usr/sbin:/sbin", TMPDIR=str(home))
    with subprocess.Popen(command, env=env, cwd=resources, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            if not select.select([child.stdout], [], [], 35)[0] or child.stdout.readline().strip() != "READY":
                raise RuntimeError("Standalone launch failed")
            port = int((home / "port").read_text())
            assert port != 8766
            client = build_opener(ProxyHandler({}))

            def fetch(path, **fields):
                data = urlencode(fields, doseq=True).encode() if fields else None
                with client.open(f"http://127.0.0.1:{port}" + path, data, timeout=20) as response:
                    return response.read().decode()

            yield fetch
        finally:
            if child.poll() is None:
                child.stdin.write("QUIT\n")
                child.stdin.flush()
                try:
                    child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
            if child.returncode:
                raise RuntimeError("Bundled server exited abnormally")


def verify_pillow(resources):
    """Exercise the bundled interpreter without access to development packages."""
    script = """
import io, sys
sys.path.insert(0, sys.argv[1])
from PIL import Image, features
Image.init()
assert not features.check("avif")
assert "AVIF" not in Image.OPEN and "AVIF" not in Image.SAVE
for fmt in ("JPEG", "PNG", "TIFF", "WEBP"):
    buf = io.BytesIO()
    Image.new("RGB", (72, 36), "orange").save(buf, fmt)
    with Image.open(buf) as image:
        image.load()
        assert image.size == (72, 36) and image.format == fmt
"""
    subprocess.run([resources / "Runtime/bin/python3.13", "-I", "-B", "-S",
                    "-c", script, resources / "Packages"], check=True, timeout=45)


def exercise(bundle, home):
    resources = bundle / "Contents/Resources"
    root = home / "AI Research Archive"
    inbox = root / "Inbox"
    archive = root / "Databases/Trial.db"
    with isolated(resources, home) as get:
        def post(path, **fields):
            token = re.search('name="archive_token" value="([^"]+)"', get('/settings'))[1]
            return get(path, archive_token=token, **fields)

        welcome = get("/settings")
        assert "Welcome to F.A.R.T." in welcome and not root.exists()
        assert "GNU AFFERO" in get("/license") and "Settings" in get("/help")
        notices = resources / "docs/Third-party-notices.html"
        if notices.is_file():
            assert 'href="/notices"' in welcome
            assert get("/notices") == notices.read_bytes().decode("utf-8")
        form = dict(folder=archive.parent, name="Trial", inbox=inbox)
        assert str(archive) in post("/settings/preview", **form) and not root.exists()
        first = post("/settings/create", **form)
        if "AI models are downloaded separately" in welcome:
            assert "<h1>Set up local AI</h1>" in first
            assert "Skip for now and open Inbox" in first and "Review download" in first
            assert "Local AI needs a model" in get("/inbox")
            assert "Set up local AI" in get("/models?setup=1")
            assert not (home / "Library/Application Support/FART/Models").exists()
        assert archive.exists() and inbox.is_dir()
        if notices.is_file():
            assert 'href="/notices"' in get("/settings")
            assert get("/notices") == notices.read_bytes().decode("utf-8")
        for page in ("/settings", "/models", "/processing", "/storage", "/workspaces"):
            assert "Trial.db" in get(page), page
        source = inbox / "Cedar notes.txt"
        source.write_text("Archive check 7429")
        items = re.findall('name="scan_item" value="([^"]+)"', get("/inbox"))
        assert len(items) == 1
        post("/register-inbox", database=archive, folder=inbox, filename=source.name,
             scan_item=html.unescape(items[0]))
        assert source.name in get("/?q=Cedar")
        post("/create-workspace", title="Trial workspace")
        post("/add-selected-to-workspace", workspace_id=1, file_id=1)
        assert "Note 7429" in post("/save-workspace-note", workspace_id=1, note="Note 7429")
        page = post("/workspace-export", workspace_id=1, include=["originals", "notes"], folder=home)
        job = re.search('name="job" value="([^"]+)"', page)[1]
        for action in ("preview", "create"):
            for _ in range(100):
                page = get("/workspace-export?job=" + job)
                if ('value="create"' if action == 'preview' else "Workspace ZIP verified") in page:
                    break
                time.sleep(.1)
            else:
                raise RuntimeError("Export failed at " + action)
            if action == "preview":
                post("/workspace-export", job=job, action="create")
        with zipfile.ZipFile(next(home.glob("*.zip"))) as export:
            assert not export.testzip()
            data = b" ".join(export.read(name) for name in export.namelist())
            assert b"Note 7429" in data and b"Archive check 7429" in data
        assert "Backup verified" in post("/settings/backup", folder=home)
        backup, = home.glob("*.db")
        db = sqlite3.connect(backup.as_uri()+"?mode=ro", uri=True)
        try:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("SELECT count(*) FROM files").fetchone() == (1,)
        finally:
            db.close()
    with isolated(resources, home) as get:
        assert "Trial.db" in get("/settings") and "Note 7429" in get("/workspace?id=1")
    print("Passed launch, setup, registration, search, notes, ZIP, backup, quit and reopening.")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    bundle = Path(sys.argv[1]).resolve(strict=True)
    verify_pillow(bundle / "Contents/Resources")
    with tempfile.TemporaryDirectory(prefix="Archive QA ") as folder:
        exercise(bundle, Path(folder).resolve())
    subprocess.run(["codesign", "--verify", "--deep", "--strict", bundle], check=True)
