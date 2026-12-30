"""Small JPEGs belong to a specific saved analysis, including historical analyses."""
from functools import lru_cache
import hashlib
import hmac
from html import escape
import math
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import tempfile

from registration import sha256

_KEY = secrets.token_bytes(32)
_HEADER = re.compile(r"Sampled every ([\d.eE+-]+) seconds; (\d+) frames\.")
_FRAME = re.compile(r"^frame_(\d+)\.jpg at ([\d.eE+-]+)s \[([a-fA-F0-9]{64})\]: ", re.M)


def exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def enabled(db):
    if not exists(db, "frame_preferences"):
        return True
    row = db.execute("SELECT keep FROM frame_preferences WHERE id=1").fetchone()
    return bool(row[0]) if row else True


def configure(db, keep):
    db.execute("CREATE TABLE IF NOT EXISTS frame_preferences(id INTEGER PRIMARY KEY, keep INTEGER NOT NULL)")
    db.execute("INSERT OR REPLACE INTO frame_preferences VALUES(1,?)", (int(keep),))


def storage(db):
    count, size = (0, 0)
    if exists(db, "frame_images"):
        count, size = db.execute("SELECT count(*),coalesce(sum(length(jpeg)),0) FROM frame_images").fetchone()
    return f"""<section class="panel"><h2>Video frame storage</h2>
<p>{count:,} saved images · {size / 1048576:,.2f} MiB of JPEG data in this archive and its future backups.</p>
<form method="post" action="/frame-preference">
<label><input type="checkbox" name="keep" value="1" {'checked' if enabled(db) else ''}> Keep frames from new video analyses</label>
<button type="submit">Save frame preference</button></form>
<p>Turning this off leaves existing images in place. Open a video's frame gallery to regenerate or remove images without changing descriptions.</p></section>"""


def parse(text):
    header = _HEADER.match(text)
    matches = list(_FRAME.finditer(text))
    if not header or not matches or int(header[2]) != len(matches):
        raise ValueError("This analysis lacks a complete list of sampled timestamps and checksums.")
    interval = float(header[1])
    if not math.isfinite(interval) or interval < .1:
        raise ValueError("Invalid sampling interval.")
    rows = []
    for i, match in enumerate(matches):
        if int(match[1]) != i + 1 or match[2] != f"{i * interval:g}":
            raise ValueError("The frame sequence does not match the saved sampling interval.")
        end = matches[i+1].start() if i+1 < len(matches) else len(text)
        rows.append((match[2], match[3].lower(), text[match.end():end].strip()))
    return interval, rows


def insert(db, output, images):
    db.execute("""CREATE TABLE IF NOT EXISTS frame_images(
        output_id INTEGER NOT NULL REFERENCES analysis_outputs(id) ON DELETE CASCADE,
        position INTEGER NOT NULL, jpeg BLOB NOT NULL, exact INTEGER NOT NULL,
        PRIMARY KEY(output_id,position)) WITHOUT ROWID""")
    db.executemany("INSERT INTO frame_images VALUES(?,?,?,?)",
                   ((output, *image) for image in images))


def store(db, output, checksums, files, regenerate=False):
    if len(files) != len(checksums):
        raise ValueError("The number of extracted frames changed. Existing images were preserved.")

    def images():
        for i, (path, digest) in enumerate(zip(files, checksums)):
            data = path.read_bytes()
            exact = hashlib.sha256(data).hexdigest() == digest
            if not exact and not regenerate:
                raise ValueError("Frame changed before saving.")
            yield i, data, exact
    insert(db, output, images())


def copy_images(db, temporary, output):
    if exists(temporary, "frame_images") and enabled(db):
        insert(db, output, temporary.execute("SELECT position,jpeg,exact FROM frame_images"))


def record(db, output):
    row = db.execute("""SELECT f.id,f.filename,f.path,f.sha256,a.response_text FROM files f
        JOIN analysis_outputs a ON f.id=a.file_id WHERE a.id=? AND f.media_type='video'
        AND a.analysis_kind='video_frame_analysis'""", (output,)).fetchone()
    if not row:
        raise ValueError("Frame analysis unavailable.")
    return tuple(row)


def change(db, output, action):
    from video_controller_original import extract_frames
    original = record(db, output)
    if action == "purge":
        if exists(db, "frame_images"):
            db.execute("DELETE FROM frame_images WHERE output_id=?", (output,))
        return
    if action != "regenerate":
        raise ValueError("Unknown frame action.")
    interval, rows = parse(original[4])
    source = Path(original[2])
    if not source.is_file() or sha256(source) != original[3]:
        raise ValueError("Reconnect the unchanged original video before regenerating frames.")
    with tempfile.TemporaryDirectory() as folder:
        try:
            files = extract_frames(source, Path(folder), interval)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise ValueError("Unable to extract frames. Check media support in Settings.") from exc
        if sha256(source) != original[3]:
            raise ValueError("Video changed during extraction.")
        db.execute("BEGIN IMMEDIATE")
        if record(db, output) != original:
            raise ValueError("Video registration or analysis changed.")
        if exists(db, "frame_images"):
            db.execute("DELETE FROM frame_images WHERE output_id=?", (output,))
        store(db, output, [row[1] for row in rows], files, regenerate=True)


def ticket(database, output):
    return hmac.digest(_KEY, f"{database}:{output}".encode(), "sha256").hex()


def gallery(db, database, output):
    fid, filename, path, digest, text = record(db, output)
    interval, rows = parse(text)
    saved = {}
    if exists(db, "frame_images"):
        saved = dict(db.execute("SELECT position,exact FROM frame_images WHERE output_id=?", (output,)))
    query = f"output={output}&amp;key={ticket(database, output)}"
    form = f'<form method="post" action="/frame-images"><input type="hidden" name="output" value="{output}">'
    body = f"""<section class="panel"><a href="/?id={fid}">Return to video</a> ·
<a href="/saved-analysis?file_id={fid}&amp;output_id={output}">Frame descriptions and edits</a>
<h1>Frame gallery</h1><p>{escape(filename)} · {len(saved)} of {len(rows)} images saved · Every {interval:g} seconds</p>
<p>Original AI descriptions may contain errors. Select a timestamp to play the original here. Playback requires a connected video in a browser-supported format.</p>
{form}<button name="action" value="regenerate">Regenerate frames</button> Uses the original video without running AI.</form>"""
    if saved:
        body += f"""<details><summary>Remove saved frames…</summary>
<p>Remove only these {len(saved)} images. Descriptions and the video remain intact. SQLite can reuse the space inside the database.</p>
{form}<button name="action" value="purge">Remove these images</button></form></details>"""
    body += f"""<video id="frame-player" controls playsinline preload="none" src="/frame-video?{query}"
style="display:block;width:100%;max-height:36vh;background:#111;margin:1rem auto;position:sticky;top:0;z-index:2"></video>
<p id="play-error" role="status"></p>
<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:1.4rem">"""
    cards = []
    for i, (seconds, _, description) in enumerate(rows):
        stamp = float(seconds)
        minutes, sec = divmod(stamp, 60)
        label = f"{int(minutes//60):02}:{int(minutes%60):02}:{sec:06.3f}".rstrip("0").rstrip(".")
        image = (f'<img loading="lazy" style="width:100%;height:180px;object-fit:contain;background:#eee" '
                 f'src="/frame-image?{query}&amp;position={i}" alt="Frame {i+1}">' if i in saved else '')
        note = ' · Regenerated image differs from the analyzed JPEG' if saved.get(i) == 0 else ''
        cards.append(f"""<article style="overflow-wrap:anywhere">{image}
<p><button type="button" data-seek="{seconds}" aria-label="Play at {label}">▶ {label}</button> · Frame {i+1}{note}</p>
<div style="white-space:pre-wrap">{escape(description)}</div></article>""")
    return body + "".join(cards) + """</div></section><script>
(() => {
 const regenerate = document.querySelector('button[value="regenerate"]');
 regenerate.form.addEventListener('submit', () => {
   regenerate.textContent = 'Regenerating frames… Keep this page open';
   regenerate.style.pointerEvents = 'none';
 });
 const player = document.getElementById('frame-player');
 const error = document.getElementById('play-error');
 const failed = () => error.textContent = 'Cannot play this original. Check its location and browser format support.';
 player.addEventListener('error', failed);
 document.querySelectorAll('[data-seek]').forEach(button => button.onclick = () => {
   error.textContent = '';
   const seconds = Number(button.dataset.seek);
   if (player.readyState === 0) {
     player.onloadedmetadata = () => { player.currentTime = seconds; player.onloadedmetadata = null; };
   } else {
     player.currentTime = seconds;
   }
   player.play().catch(failed);
 });
})();
</script>"""


@lru_cache(maxsize=16)
def verified(path, stamp, expected):
    return sha256(path) == expected


def bounds(header, size):
    if not header:
        return 0, size-1
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()):
        raise ValueError
    start = int(match[1]) if match[1] else max(0, size-int(match[2]))
    end = min(size-1, int(match[2])) if all(match.groups()) else size-1
    if start > end:
        raise ValueError
    return start, end


def serve(handler, db, database, route, args):
    output = int(args["output"][0])
    if not hmac.compare_digest(ticket(database, output).encode(), args["key"][0].encode()):
        raise ValueError("Invalid gallery link.")
    if route == "/frame-image":
        row = db.execute("SELECT jpeg FROM frame_images WHERE output_id=? AND position=?",
                         (output, int(args["position"][0]))).fetchone() if exists(db, "frame_images") else None
        if not row:
            raise ValueError("Image unavailable.")
        data = row[0]
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        handler.wfile.write(data)
        return
    _, _, name, digest, _ = record(db, output)
    path = Path(name)
    stat = path.stat()
    stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if not path.is_file() or not verified(path, stamp, digest):
        raise ValueError("Original unavailable.")
    size = stat.st_size
    request = handler.headers.get("Range")
    try:
        start, end = bounds(request, size)
    except ValueError:
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{size}")
        handler.end_headers()
        return
    with path.open("rb") as stream:
        stream.seek(start)
        handler.send_response(206 if request else 200)
        if request:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Type", {".mov":"video/quicktime", ".webm":"video/webm",
                            ".m4v":"video/mp4", ".mp4":"video/mp4"}.get(path.suffix.lower(), "application/octet-stream"))
        handler.send_header("Content-Length", str(end-start+1))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        remaining = end-start+1
        while remaining:
            chunk = stream.read(min(262144, remaining))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)
