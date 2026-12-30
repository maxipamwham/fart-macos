"""Read-only workspace snapshots and cancellable ZIP exports."""
import csv
from ai_notice import REMINDER
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import threading
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import app_paths
import document_checkpoints
from pathlib import Path

import archive_items
import workspace_history as history
from custom_extraction import source_details

OPTIONS = {"originals": "Original files", "notes": "Workspace and file notes",
           "index": "File index (CSV)", "cards": "Working index cards",
           "analyses": "Saved analyses and transcripts, including original and edited text",
           "ocr": "OCR copies"}
BLOCK = 1024 * 1024


def safe_name(value):
    value = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', unicodedata.normalize("NFC", value)).strip(' .')
    value = value.encode()[:150].decode(errors="ignore").strip(' .') or "Workspace"
    return "_" + value if re.match(r'(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)', value) else value


@dataclass
class Entry:
    name: str
    content: bytes | Path
    size: int
    digest: str

    @classmethod
    def text(cls, name, value):
        data = value.encode("utf-8")
        return cls(name, data, len(data), hashlib.sha256(data).hexdigest())


def collect(db, wid, options, check):
    """Read membership, working copies and their provenance in one SQLite snapshot."""
    archive_items.prepare_views(db)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    workspace, links, notes = history.snapshot(db, wid)
    entries = []
    members = db.execute("""SELECT a.id,a.filename,a.review_status,w.added_utc
                            FROM item_workspaces w JOIN archive_items a ON a.id=w.file_id
                            WHERE w.workspace_id=? ORDER BY a.id""", (wid,)).fetchall()
    if "notes" in options:
        lines = [workspace["title"], workspace["description"] or ""]
        for note in notes:
            lines.extend(["", f"Note {note['id']} · Updated {note['updated_utc']}"])
            if note["filename"]:
                lines.append(f"Linked file: {note['filename']}")
            lines.append(note["note"])
        for link in links:
            if link["notes"]:
                lines.extend(["", "File note · " + link["filename"], link["notes"]])
        entries.append(Entry.text("Workspace Notes.txt", "\n".join(lines) + "\n"))

    index = io.StringIO(newline="")
    writer = csv.writer(index)
    writer.writerow(["Item ID", "Filename", "Type", "Review", "Added UTC", "SHA-256", "Original in ZIP"])
    for member in members:
        check()
        fid = member["id"]
        files = db.execute("""SELECT id,filename,path,sha256,size_bytes,media_type FROM files
                              WHERE id=?1 OR id IN (SELECT derivative_file_id FROM derivatives
                              WHERE source_file_id=?1 AND kind='ocr_pdf') ORDER BY id""", (fid,))
        for row in files:
            oid = row["id"]
            original = oid == fid
            prefix = str(fid) if original else f"{fid}-ocr-{oid}"
            filename = Path(row["filename"])
            stem = safe_name(filename.stem)
            base = f"{prefix} - {stem}"
            folder = "Original Files" if original else "OCR Copies"
            name = f"{folder}/{base}"
            if filename.suffix:
                name += "." + safe_name(filename.suffix[1:]).encode()[:30].decode(errors="ignore")
            include = ("originals" if original else "ocr") in options
            if include:
                entries.append(Entry(name, Path(row["path"]), row["size_bytes"], row["sha256"]))
            if original and "index" in options:
                writer.writerow([history.csv_cell(v) for v in (fid, row["filename"], row["media_type"],
                    member["review_status"], member["added_utc"], row["sha256"], name if include else "")])
            card = db.execute("SELECT * FROM cards WHERE file_id=?", (oid,)).fetchone()
            if "cards" in options and card and card["editable_card"] is not None:
                entries.append(Entry.text(f"Index Cards/{base}.txt", card["editable_card"]))
            if "analyses" not in options:
                continue
            if row["media_type"] == "pdf" and card and card["original_ai_card"]:
                entries.append(Entry.text(f"Analyses/{base} - PDF original.txt", card["original_ai_card"]))
                for edit in db.execute("""SELECT * FROM analysis_pdf_card_edits WHERE card_file_id=?
                                        AND source_file_id IN (?,?) ORDER BY source_file_id""", (oid, fid, oid)):
                    entries.append(Entry.text(f"Analyses/{base} - PDF edit {edit['source_file_id']}.txt",
                                              edit["edited_text"]))
            for output in db.execute("""SELECT a.*,e.edited_text,e.edited_utc,r.settings_json FROM analysis_outputs a
                    LEFT JOIN analysis_output_edits e ON e.output_id=a.id AND e.source_file_id=a.file_id
                    LEFT JOIN processing_runs r ON r.id=a.processing_run_id
                    WHERE a.file_id=? AND a.response_text IS NOT NULL ORDER BY a.id""", (oid,)):
                check()
                kind = output["analysis_kind"]
                folder = "Transcripts" if kind.endswith("_transcript") else "Analyses"
                title = f"{folder}/{base} - {output['id']} {safe_name(kind).encode()[:40].decode(errors='ignore')}"
                meta = [f"Source: {row['filename']}", f"Model: {output['model_id'] or 'Not recorded'}",
                        f"Saved: {output['created_utc']}"]
                if kind == "custom_extraction":
                    meta.extend(source_details(json.loads(output["settings_json"] or "{}")))
                if kind == "document_analysis":
                    source_note = document_checkpoints.provenance(json.loads(output["settings_json"] or "{}"))
                    if source_note:
                        meta.append(source_note)
                if output["prompt"]:
                    meta.append("Prompt: " + output["prompt"])
                header = "\n".join(meta) + "\n"
                entries.append(Entry.text(title + " - original.txt", header + "\n" + output["response_text"]))
                if output["edited_text"] is not None:
                    entries.append(Entry.text(title + " - edited.txt", header +
                        f"Edited: {output['edited_utc']}\n\n" + output["edited_text"]))
    if "index" in options:
        entries.append(Entry.text("File Index.csv", "\ufeff" + index.getvalue()))
    return workspace, entries


class Cancelled(Exception):
    pass


@dataclass
class Export:
    database: Path
    wid: int
    options: set
    folder: Path
    key: str = field(default_factory=lambda: secrets.token_hex(16))
    stop: threading.Event = field(default_factory=threading.Event)
    state: str = "checking"
    progress: tuple = ("Reading workspace", 0, 0)
    error: str = ""
    skipped: dict = field(default_factory=dict)
    estimate: int = 0
    count: int = 0
    breakdown: dict = field(default_factory=dict)
    target: Path | None = None
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def __post_init__(self):
        if not self.options or not self.options <= OPTIONS.keys():
            raise ValueError("Select at least one export option.")
        self.folder = self.folder.expanduser().resolve()
        self.default = app_paths.archive_folder(self.database, "Exports")
        if self.folder != self.default and not self.folder.is_dir():
            raise ValueError("Choose an existing destination folder.")
        parent = self.folder if self.folder.exists() else self.folder.parent
        if not parent.is_dir() or not os.access(parent, os.W_OK):
            raise ValueError("Choose a writable destination folder.")
        self.parent = parent
        self.location = self.folder_id()

    def folder_id(self):
        info = self.parent.stat()
        if self.folder.resolve() != self.folder or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Destination changed. Review the export again.")
        return info.st_dev, info.st_ino

    def check(self):
        if self.stop.is_set():
            raise Cancelled()

    def transfer(self, entry, done, total, output=None):
        digest = hashlib.sha256()
        size = 0
        if isinstance(entry.content, Path):
            path = entry.content
            if not path.is_absolute():
                raise ValueError("Unavailable file")
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unavailable file")
            if info.st_size != entry.size:
                raise ValueError("File size changed")
            source = path.open("rb")
        else:
            source = io.BytesIO(entry.content)
        with source:
            while True:
                self.check()
                block = source.read(BLOCK)
                if not block:
                    break
                size += len(block)
                if size > entry.size:
                    raise ValueError("File grew during export")
                digest.update(block)
                if output is not None:
                    output.write(block)
                self.progress = (entry.name, done + size, total)
        if size != entry.size or digest.hexdigest() != entry.digest:
            raise ValueError("Contents changed")

    def prepare(self, workspace, entries):
        media = [e for e in entries if isinstance(e.content, Path)]
        total = sum(e.size for e in media)
        done = 0
        for entry in media:
            self.check()
            try:
                self.transfer(entry, done, total)
            except (OSError, ValueError) as exc:
                self.skipped[entry.name] = (exc.strerror if isinstance(exc, OSError) else str(exc)) or "Unavailable"
            done += entry.size
        self.target = self.folder / (safe_name(workspace["title"]) + ".zip")
        number = 1
        while os.path.lexists(self.target):
            self.check()
            number += 1
            self.target = self.folder / f"{safe_name(workspace['title'])} ({number}).zip"
        self.free = shutil.disk_usage(self.parent).free

    def package(self, workspace, entries):
        entries = [e for e in entries if e.name not in self.skipped]
        if self.skipped and "index" in self.options:
            index = entries.pop()
            revised = io.StringIO(newline="")
            writer = csv.writer(revised)
            for row in csv.reader(io.StringIO(index.content.decode("utf-8-sig"), newline="")):
                if row[-1] in self.skipped:
                    row[-1] = "Omitted · " + self.skipped[row[-1]]
                writer.writerow(row)
            entries.append(Entry.text("File Index.csv", "\ufeff" + revised.getvalue()))
        report = [workspace["title"], f"Workspace {self.wid} · {workspace['status']}",
                  f"Prepared {self.created}", "", "Selected content:"]
        report.extend("- " + label for key, label in OPTIONS.items() if key in self.options)
        report.extend(["", "File numbers identify the same item across folders. OCR copies carry the original item number.",
                       "Text files use UTF-8. Check machine-generated material against the original.",
                       "This research package is not a database backup."])
        if self.skipped:
            report.extend(["", "Files omitted during verification:"])
            report.extend(f"- {name}: {reason}" for name, reason in self.skipped.items())
        entries.append(Entry.text("README.txt", "\n".join(report) + "\n"))
        return entries

    def write(self, entries):
        if self.folder_id() != self.location:
            raise ValueError("The destination changed. Review the export again.")
        if shutil.disk_usage(self.parent).free < self.estimate:
            raise ValueError("Insufficient disk space. Choose a different destination.")
        self.check()
        created_dir = False
        if self.folder == self.default and not self.folder.exists():
            self.folder.mkdir(mode=0o700)
            created_dir = True
        identity = None
        try:
            if self.folder_id() != self.location or not self.folder.is_dir():
                raise ValueError("The destination changed.")
            # Exclusive creation works on removable drives without hard-link support.
            with open(self.target, "x+b", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
                identity = os.fstat(stream.fileno())
                total = sum(e.size for e in entries)
                done = 0
                with zipfile.ZipFile(stream, "w", allowZip64=True) as archive:
                    for entry in entries:
                        self.check()
                        info = zipfile.ZipInfo(entry.name, datetime.now().timetuple()[:6])
                        info.file_size = entry.size
                        info.external_attr = 0o600 << 16
                        info.compress_type = (zipfile.ZIP_DEFLATED if isinstance(entry.content, bytes)
                                              else zipfile.ZIP_STORED)
                        with archive.open(info, "w", force_zip64=entry.size >= 2**31) as output:
                            self.transfer(entry, done, total, output)
                        done += entry.size
                stream.flush()
                os.fsync(stream.fileno())
                self.progress = ("Checking ZIP", 0, total)
                self.state = "verifying"
                done = 0
                with zipfile.ZipFile(stream) as archive:
                    if archive.namelist() != [e.name for e in entries]:
                        raise ValueError("ZIP inventory verification failed.")
                    for entry in entries:
                        digest = hashlib.sha256()
                        with archive.open(entry.name) as source:
                            while True:
                                self.check()
                                block = source.read(BLOCK)
                                if not block:
                                    break
                                digest.update(block)
                                done += len(block)
                                self.progress = (entry.name, done, total)
                        if digest.hexdigest() != entry.digest:
                            raise ValueError("ZIP verification failed for " + entry.name)
            if not os.path.samestat(identity, self.target.stat()):
                raise ValueError("Destination was replaced during export.")
            self.check()
        except BaseException:
            if identity and self.target.exists() and os.path.samestat(identity, self.target.stat()):
                self.target.unlink()
            if created_dir:
                try:
                    self.folder.rmdir()
                except OSError:
                    pass
            raise

    def run(self, connect):
        try:
            checking = self.state == "checking"
            with connect() as db:
                workspace, entries = collect(db, self.wid, self.options, self.check)
            snapshot = history.signature(self.database,
                [workspace, [(e.name, e.size, e.digest, str(e.content) if isinstance(e.content, Path) else "")
                             for e in entries]], self.folder, "export")
            self.check()
            if checking:
                self.title = workspace["title"]
                self.snapshot = snapshot
                self.prepare(workspace, entries)
            elif self.snapshot != snapshot:
                raise ValueError("Workspace contents changed. Review the export again.")
            package = self.package(workspace, entries)
            self.check()
            if checking:
                self.count = len(package)
                self.breakdown = Counter(e.name.split("/")[0] for e in package)
                self.estimate = sum(e.size + 1024 + e.size // 100 for e in package) + 65536
                self.state = "review"
            else:
                self.write(package)
                self.state = "complete"
        except Cancelled:
            self.state = "cancelled"
        except Exception as error:
            self.error = str(error) or "Unable to finish the export."
            self.state = "failed"


def size_label(size):
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:,} bytes" if unit == "bytes" else f"{size:,.2f} {unit}"
        size /= 1024


def options_page(workspace, folder, selected):
    from html import escape
    wid = workspace["id"]
    choices = "".join(f'<p><label><input type="checkbox" name="include" value="{key}"'
                      f'{" checked" if key in selected else ""}> {label}</label></p>'
                      for key, label in OPTIONS.items())
    return f"""<section class="panel jobs"><h1>Export workspace</h1>{REMINDER}
<h2>{escape(workspace["title"])}</h2>
<form method="post" action="/workspace-export">
<input type="hidden" name="workspace_id" value="{wid}">
<fieldset><legend>Include in ZIP</legend>{choices}</fieldset>
<p>A README lists the selected content and any omissions. Check notes, prompts and files for private information before sharing. The ZIP is unencrypted.</p>
<label for="export-folder">Destination folder</label>
<div class="toolbar"><input id="export-folder" name="folder" value="{escape(str(folder))}" style="flex:1;min-width:12rem">
<button type="submit" name="action" value="choose">Choose folder…</button></div>
<p>Verification reads each selected file. Large videos can take time.</p>
<button type="submit" name="action" value="preview">Verify and preview</button>
<a href="/workspace?id={wid}">Cancel</a>
</form></section>"""


def status_page(job):
    from html import escape
    state = job.state
    path = escape(str(job.target or job.folder))
    url = f"/workspace-export?job={job.key}"
    back = f'<a href="/workspace?id={job.wid}">Return to workspace</a>'
    change = f'<a href="/workspace-export?id={job.wid}">Change export options</a>'
    form = f"""<form method="post" action="/workspace-export">
<input type="hidden" name="job" value="{job.key}">"""
    cancel = '<button name="action" value="cancel">Cancel export</button>'
    if state in ("checking", "writing", "verifying"):
        title = {"checking":"Checking workspace files", "writing":"Creating ZIP",
                 "verifying":"Verifying ZIP contents"}[state]
        label, done, total = job.progress
        progress = (f'<progress value="{done}" max="{total}"></progress> {done / total:.0%}'
                    if total else '<progress></progress>')
        body = f"""<h1>{title}</h1><div id="export-progress" data-stage="{state}">
<p>{path}</p><p>{escape(label)}</p>{progress}</div>
{form}{cancel}</form><p><a href="{url}">Refresh status</a></p>
<script>
const progress = document.getElementById('export-progress');
async function refreshExport() {{
  try {{
    const response = await fetch(location.href, {{cache:'no-store'}});
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const next = page.getElementById('export-progress');
    if (!next || next.dataset.stage !== progress.dataset.stage) {{ location.reload(); return; }}
    progress.replaceChildren(...next.childNodes);
  }} catch {{ /* Manual refresh remains available. */ }}
  setTimeout(refreshExport, 1200);
}}
setTimeout(refreshExport, 1200);
</script>"""
    elif state == "review":
        skipped = "".join(f"<li>{escape(name)} · {escape(reason)}</li>" for name,reason in job.skipped.items())
        warning = (f'<h2>Files to omit ({len(job.skipped)})</h2><ul>{skipped}</ul>'
                   '<p>Reconnect missing files or continue with these omissions listed in the README.</p>') if skipped else ""
        button = "Create ZIP without listed files" if skipped else "Create ZIP"
        submit = f'<button name="action" value="create">{button}</button>'
        if job.free < job.estimate:
            submit = '<p role="alert">Insufficient free space. Choose another folder.</p>'
        elif job.count == 1:
            submit = '<p role="alert">No selected content is available. Change the options or reconnect the files.</p>'
        contents = "".join(f"<li>{escape(name)} · {count}</li>" for name, count in job.breakdown.items())
        body = f"""<h1>Review workspace export</h1>{REMINDER}<h2>{escape(job.title)}</h2><p><strong>{path}</strong></p>
<p>{' · '.join(v for k,v in OPTIONS.items() if k in job.options)}</p>
<ul>{contents}</ul>
<p>{job.count} ZIP entries including README · Estimated space needed {size_label(job.estimate)}
 · Available {size_label(job.free)}</p>{warning}
{form}{submit} {cancel}</form><p>{change}</p>"""
    elif state == "complete":
        body = f"""<h1>Workspace ZIP verified</h1><p>{path}</p>
<p>{job.count} entries · {len(job.skipped)} omitted files</p>
{form}<button name="action" value="reveal">Show in Finder</button></form>"""
    elif state == "cancelled":
        body = f"<h1>Export cancelled</h1><p>{change}</p>"
    else:
        body = f'<h1>Export failed</h1><p role="alert">{escape(job.error)}</p><p>{change}</p>'
    return f'<section class="panel jobs" style="overflow-wrap:anywhere">{body}<p>{back}</p></section>'
