"""Preserve workspace records before removing their database links."""
import csv
import hashlib
import hmac
import io
import json
import os
import app_paths
from pathlib import Path
import re
import secrets
import shutil
import tempfile

_KEY = secrets.token_bytes(32)
DEFAULT = "Workspace History"


def snapshot(db, wid):
    workspace = db.execute("SELECT * FROM investigation_workspaces WHERE id=?", (wid,)).fetchone()
    if not workspace:
        raise ValueError("Workspace no longer exists.")
    files = db.execute("""SELECT f.id, f.filename, f.path, f.sha256, f.media_type,
                                 wf.added_utc, wf.role, wf.notes
                          FROM workspace_files wf JOIN files f ON f.id=wf.file_id
                          WHERE wf.workspace_id=? ORDER BY f.id""", (wid,))
    notes = db.execute("""SELECT n.*, f.filename FROM workspace_notes n
                          LEFT JOIN files f ON f.id=n.file_id
                          WHERE n.workspace_id=? ORDER BY n.created_utc,n.id""", (wid,))
    return dict(workspace), list(map(dict, files)), list(map(dict, notes))


def signature(database, record, folder, action):
    payload = json.dumps([str(database), record, str(folder), action], sort_keys=True)
    return hmac.new(_KEY, payload.encode(), hashlib.sha256).hexdigest()


def check(database, record, folder, action, token):
    expected = signature(database, record, folder, action)
    if not token.isascii() or not hmac.compare_digest(expected, token):
        raise ValueError("This confirmation expired or the workspace changed. Review the workspace again.")


def csv_cell(value):
    # Neutralize formulas when opened directly in a spreadsheet.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def documents(database, record, timestamp):
    workspace, files, notes = record
    lines = [workspace["title"], workspace["description"] or "", "",
             f"Database: {database}", f"Workspace ID: {workspace['id']}",
             f"Status: {workspace['status']}", f"Created: {workspace['created_utc']}",
             f"Last updated: {workspace['updated_utc']}", f"Deleted: {timestamp}",
             f"Files: {len(files)}", f"Notes: {len(notes)}"]
    for note in notes:
        lines.extend(["", f"--- Note {note['id']} ---", f"Created: {note['created_utc']}",
                      f"Updated: {note['updated_utc']}"])
        if note["file_id"] is not None:
            lines.append(f"File {note['file_id']}: {note['filename']}")
        lines.extend(["", note["note"]])
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["File ID", "Filename", "Original path", "SHA-256", "Type", "Added UTC", "Role", "File notes"])
    columns = ("id", "filename", "path", "sha256", "media_type", "added_utc", "role", "notes")
    for item in files:
        writer.writerow([csv_cell(item[key]) for key in columns])
    return {"Workspace Notes.txt": ("\n".join(lines) + "\n").encode(),
            "File Index.csv": output.getvalue().encode("utf-8-sig")}


def preserve(database, record, folder, timestamp):
    if folder == app_paths.archive_folder(database, DEFAULT):
        folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("The preservation folder is unavailable. Choose another location.")
    name = re.sub(r'[/\\:\x00-\x1f]', '_', record[0]["title"]).strip(' .')[:45] or "Workspace"
    documents_to_save = documents(database, record, timestamp)
    destination = Path(tempfile.mkdtemp(prefix=f"{name} - {timestamp[:10]} - ", dir=folder))
    try:
        for filename, content in documents_to_save.items():
            path = destination / filename
            with path.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        for filename, content in documents_to_save.items():
            if (destination / filename).read_bytes() != content:
                raise OSError(f"Could not verify {filename}")
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return destination


def history(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_history'").fetchone():
        return []
    return db.execute("SELECT * FROM workspace_history ORDER BY id DESC").fetchall()


def delete(db, database, wid, folder, action, token, timestamp):
    if action not in ("preserve", "discard"):
        raise ValueError("Review the workspace before deleting it.")
    db.execute("BEGIN IMMEDIATE")
    record = snapshot(db, wid)
    check(database, record, folder, action, token)
    destination = None
    if action == "preserve":
        destination = preserve(database, record, folder, timestamp)
        db.execute("""CREATE TABLE IF NOT EXISTS workspace_history(
                      id INTEGER PRIMARY KEY, title TEXT NOT NULL, deleted_utc TEXT NOT NULL,
                      folder TEXT NOT NULL UNIQUE)""")
        db.execute("INSERT INTO workspace_history(title,deleted_utc,folder) VALUES(?,?,?)",
                   (record[0]["title"], timestamp, str(destination)))
    if db.execute("DELETE FROM investigation_workspaces WHERE id=?", (wid,)).rowcount != 1:
        raise ValueError("Workspace could not be deleted.")
    return destination


def membership(db, wid, fid):
    """Read the displayed item and all membership rows represented by it."""
    item = db.execute("""SELECT w.id,w.title,w.status,w.created_utc,f.id AS file_id,
                                f.filename,f.path,f.sha256
                         FROM investigation_workspaces w JOIN files f ON f.id=?
                         WHERE w.id=? AND NOT EXISTS (
                            SELECT 1 FROM derivatives WHERE derivative_file_id=f.id AND kind='ocr_pdf')""",
                      (fid, wid)).fetchone()
    if not item or item["status"] != "active":
        raise ValueError("Open an active workspace to remove an item.")
    links = db.execute("""SELECT file_id,added_utc,role,notes FROM workspace_files
                          WHERE workspace_id=?1 AND (file_id=?2 OR file_id IN (
                              SELECT derivative_file_id FROM derivatives
                              WHERE source_file_id=?2 AND kind='ocr_pdf'))
                          ORDER BY file_id""", (wid, fid)).fetchall()
    if not links:
        raise ValueError("This item is no longer in the workspace.")
    return dict(item), list(map(dict, links))


def remove_item(db, database, wid, fid, token, timestamp):
    db.execute("BEGIN IMMEDIATE")
    record = membership(db, wid, fid)
    check(database, record, "", "remove-item", token)
    for link in record[1]:
        # Older archives can store research notes on the membership itself.
        if (link["notes"] or "").strip():
            db.execute("""INSERT INTO workspace_notes(workspace_id,file_id,note,created_utc,updated_utc)
                          VALUES(?,?,?,?,?)""", (wid, link["file_id"], link["notes"], timestamp, timestamp))
        db.execute("DELETE FROM workspace_files WHERE workspace_id=? AND file_id=?", (wid, link["file_id"]))
    db.execute("UPDATE investigation_workspaces SET updated_utc=? WHERE id=?", (timestamp, wid))
