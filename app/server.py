#!/usr/bin/env python3
"""Experimental local archive interface."""

import html
import hashlib
from dataclasses import replace
import re
from contextlib import closing, contextmanager
import os
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent / "backend"))
import app_paths
import media_support
import frame_gallery
import document_analysis
from ai_notice import REMINDER
ROOT = app_paths.RESOURCES
# The server selects an archive after binding the local port.
_database_setting = os.environ.get("FART_DATABASE", "").strip()
DB = None
SESSION = None
TEST_INBOX = app_paths.RESEARCH / "Inbox"
BACKEND = app_paths.BACKEND
import processing_view as jobs_ui
import custom_extraction
import video_options
import text_documents
import document_checkpoints as checkpoints
import archive_storage
import archive_settings as settings
from local_network import sharing
import archive_items
import workspace_history as history
import workspace_export as exports
from unified_inbox import make_plan, apply_plan, load_media_modules
from registration import sha256
import shutil
import pdf_fallback
import diagnostics
import model_responses
import context_window
import local_ai
import model_download
import model_manager
import hf_models
import managed_engine
from pdf_pipeline import EmptyOCR, pdf_highlights, process_pdf, configure_model, generator as pdf_generator, text_coverage
from mixed_processing import enqueue_batch, run_batch, finish_if_settled
from processing_gate import ProcessingGate
from audio_processing import (
    run_audio_job, make_settings as make_audio_settings,
    DEFAULT_WHISPER as AUDIO_WHISPER_MODEL, DEFAULT_SUMMARY as AUDIO_SUMMARY_MODEL,
)
from video_processing import (
    run_video_job, make_settings as make_video_settings,
)
from image_processing import run_image_job, analyze_image, PROMPT as IMAGE_PROMPT, DEFAULT_MODEL as IMAGE_MODEL
from card_editor import load_card, save_card, card_version, CardConflictError
from workspace_notes import list_workspace_notes, save_workspace_note, NoteConflictError

HOST = "127.0.0.1"
PORT = 8766


def now():
    return datetime.now(timezone.utc).isoformat()


def esc(value):
    return html.escape(str(value or ""), quote=True)


def archive_context(fields):
    return {key: fields[key][0] for key in
            ("q", "type", "review", "workspace", "processing", "no_sections", "recent") if fields.get(key)}


def archive_url(source_id, filters):
    return "/?" + urlencode({"id": source_id, **filters})


def filter_inputs(filters):
    return "".join(f'<input type="hidden" name="{key}" value="{esc(value)}">'
                   for key, value in filters.items())


def card_navigation(items, source_id, filters):
    index = next((i for i, row in enumerate(items) if row["id"] == source_id), None)
    if index is None:
        return ""

    def link(offset, label):
        target = index + offset
        if not 0 <= target < len(items):
            return f'<button type="button" disabled>{label}</button>'
        url = archive_url(items[target]["id"], filters)
        return f'<a href="{esc(url)}">{label}</a>'

    return (f'<div class="card-actions" role="navigation" aria-label="File cards">'
            f'{link(-1, "◀ Previous")} <span>{index + 1} of {len(items)}</span> '
            f'{link(1, "Next ▶")}</div>')


def validated_folder(value):
    value = str(value).strip()
    if not value:
        raise ValueError("Choose a folder to scan.")
    try:
        folder = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError("The selected folder is unavailable or cannot be accessed.") from error
    if not folder.is_dir():
        raise ValueError("Selected path is not a folder.")
    return folder


REVIEW_LABELS = {
    "preliminary": "Preliminary",
    "needs_further_review": "Needs further review",
    "reviewed": "Reviewed",
}


def load_saved_analysis(db, file_id, kind, record_id):
    if kind == "output":
        return db.execute("""SELECT f.filename, a.analysis_kind, a.model_id, a.created_utc,
                    a.response_text AS original_text, a.prompt, e.edited_text, e.edited_utc, r.settings_json
                 FROM analysis_outputs a JOIN files f ON f.id=a.file_id
                 LEFT JOIN processing_runs r ON r.id=a.processing_run_id
                 LEFT JOIN analysis_output_edits e ON e.output_id=a.id AND e.source_file_id=f.id
                 WHERE a.id=? AND a.file_id=? AND a.response_text IS NOT NULL""", (record_id,file_id)).fetchone()
    if kind == "pdf_card":
        return db.execute("""SELECT source.filename, 'pdf_card' AS analysis_kind, c.model_id,
                    c.generated_utc AS created_utc, c.original_ai_card AS original_text,
                    NULL AS prompt, e.edited_text, e.edited_utc
                 FROM files source JOIN cards c ON c.file_id=?
                 LEFT JOIN analysis_pdf_card_edits e ON e.source_file_id=source.id AND e.card_file_id=c.file_id
                 WHERE source.id=? AND source.media_type='pdf'
                   AND c.original_ai_card IS NOT NULL AND length(trim(c.original_ai_card))>0
                   AND (c.file_id=source.id OR EXISTS (
                       SELECT 1 FROM derivatives d WHERE d.source_file_id=source.id
                       AND d.derivative_file_id=c.file_id AND d.kind='ocr_pdf'))""", (record_id,file_id)).fetchone()
    raise ValueError("Unknown analysis type.")


def analysis_url(file_id, kind, record_id):
    if kind == "output":
        return "/saved-analysis?" + urlencode({"file_id":file_id,"output_id":record_id})
    return "/saved-pdf-card?" + urlencode({"file_id":file_id,"card_id":record_id})


def pdf_has_saved_work(db, file_id):
    """A card or prior result means a new analysis must not replace work."""
    return bool(db.execute("""SELECT 1 WHERE EXISTS (
        SELECT 1 FROM cards c WHERE c.file_id=? OR c.file_id IN (
            SELECT derivative_file_id FROM derivatives WHERE source_file_id=? AND kind='ocr_pdf'))
        OR EXISTS (SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='pdf_analysis')""",
        (file_id, file_id, file_id)).fetchone())


def format_analysis_time(value):
    if not value:
        return "Not recorded"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return "Unavailable (time zone not recorded)"
        return parsed.astimezone().strftime("%b %d, %Y, %I:%M %p %Z")
    except (ValueError, OverflowError, OSError):
        return "Unavailable (invalid timestamp)"


def saved_analysis_tabs(selected, filters, entries, history, args):
    """Render one run at a time and restrict run selection to this file's history."""
    fid = selected["id"]
    listing = "".join(entries) or "<li>No saved analyses found.</li>"
    analyses = f'<p class="muted">Original machine output requires correction.</p><ul>{listing}</ul>'
    if selected["media_type"] not in ("document", "pdf") and not history:
        return f'<hr><details><summary>Saved analyses ({len(entries)})</summary>{analyses}</details>'

    requested = args.get("sections", [None])[0]
    showing = requested is not None
    current = next((r for r in history if str(r["id"]) == requested), None)
    if requested in (None, "latest") and history:
        current = history[0]
    count = current["sections"] if current else 0
    base = archive_url(fid, filters)
    tabs = []
    for label, url, active in (
        (f"Analyses ({len(entries)})", base, not showing),
        (f"Section summaries ({count})", base + "&sections=latest", showing),
    ):
        state = ' aria-current="page"' if active else ""
        tabs.append(f'<a href="{esc(url)}#saved-analyses"{state}>{label}</a>')
    body = (f'<hr><section id="saved-analyses" data-file="{fid}"><h2>Saved analyses</h2>'
            f'<nav class="analysis-tabs" aria-label="Saved analyses">{"".join(tabs)}</nav>')
    if not showing:
        return body + f'<div class="analysis-list">{analyses}</div></section>'
    if not current:
        notice = ("That run is unavailable for this file. Open the latest run." if history
                  else "No section summaries saved. Choose Detailed for a new analysis with section summaries.")
        return body + f'<p>{notice}</p></section>'

    options = []
    for run in history:
        mode = document_analysis.MODES.get(run["document_mode"], "Quick")
        status = f'{run["sections"]} saved'
        if run["sections"] < run["total"]:
            status = f'Partial · {run["sections"]} of {run["total"]} saved'
        elif run["status"] != "completed":
            status += f' · {run["status"]}'
        text = (f'Job {run["id"]} · {format_analysis_time(run["run_time"])} · {mode} · '
                f'{run["model_id"] or "Unknown model"} · {status}')
        attr = " selected" if run["id"] == current["id"] else ""
        if attr:
            selected_status = status
        options.append(f'<option value="{run["id"]}"{attr}>{esc(text)}</option>')
    owner = current["id"]
    link = f'/document-sections?job={owner}&amp;file_id={current["file_id"]}'
    body += f"""<form class="section-picker" method="get" action="/#saved-analyses">
{filter_inputs(dict(id=fid, **filters))}
<label>Analysis run<select name="sections">{"".join(options)}</select></label>
<button type="submit">Show run</button></form>
<p><strong>{esc(selected_status)}</strong> · <a href="{link}">Open full run and recovery options</a> ·
<a href="{link}&amp;download=1">Download summaries (.txt)</a></p>
<p class="muted">Check AI summaries against the original document.</p>"""
    with connect() as db:
        parts = db.execute("""SELECT c.part,c.summary FROM document_checkpoints c
                              JOIN processing_runs p ON p.id=c.run_id
                              WHERE p.id=? AND p.file_id=? AND c.part<>0
                              ORDER BY c.part<0,abs(c.part)""", (owner,current["file_id"])).fetchall()
    target = args.get("part", [""])[0]
    summaries = []
    for row in parts:
        part, text = row["part"], row["summary"]
        title = f"Section {part}" if part > 0 else f"Intermediate synthesis step {-part}"
        first, _, rest = text.partition("\n")
        if part > 0 and re.fullmatch(r"(Section \d+( · Pages? [\d, ]+| \(continued from page \d+\))?|Page \d+)", first):
            title, text = first, rest
        opened = " open" if target == str(part) else ""
        summaries.append(f'<details class="section-note" id="section-{part}"{opened}>'
                         f'<summary>{esc(title)}</summary><div>{esc(text)}</div></details>')
    return body + "".join(summaries) + "</section>"


def render_card(value):
    """Render common card formatting while escaping all source text."""

    lines = str(value or "No card available.").splitlines()
    output = []
    in_list = False

    def inline(text):
        safe = html.escape(text, quote=True)
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)

    for line in lines:
        stripped = line.strip()

        if stripped.startswith(("- ", "* ")):
            if not in_list:
                output.append("<ul>")
                in_list = True
            output.append(f"<li>{inline(stripped[2:])}</li>")
            continue

        if in_list:
            output.append("</ul>")
            in_list = False

        if not stripped:
            continue

        if stripped in ("---", "***"):
            output.append("<hr>")
        elif stripped.startswith("### "):
            output.append(f"<h4>{inline(stripped[4:])}</h4>")
        elif stripped.startswith("## "):
            output.append(f"<h3>{inline(stripped[3:])}</h3>")
        elif stripped.startswith("# "):
            output.append(f"<h3>{inline(stripped[2:])}</h3>")
        else:
            output.append(f"<p>{inline(stripped)}</p>")

    if in_list:
        output.append("</ul>")
    return "".join(output)


class ArchiveConnection(sqlite3.Connection):
    """Close each request or job connection after its transaction finishes."""
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def connect():
    if SESSION and not SESSION.available(DB):
        raise ValueError("The active database is unavailable. Open Settings.")
    db = sqlite3.connect(DB.as_uri() + "?mode=rw", uri=True, factory=ArchiveConnection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db



def output_root():
    """Keep generated files for different archives separate, even for equal file IDs."""
    key = hashlib.sha256(str(DB).encode()).hexdigest()[:16]
    return app_paths.PROCESSING / key


def frame_root():
    return app_paths.CACHE / output_root().name / "video_frames"


def run_pdf_job(run_id, source, model):
    """Run one PDF job independently of the browser request."""
    try:
        with connect() as db:
            claimed = db.execute(
                """UPDATE processing_runs SET status='running', started_utc=?
                   WHERE id=? AND status='queued'""",
                (now(), run_id),
            )

            if claimed.rowcount != 1:
                return
        with connect() as db:
            registered = db.execute(
                """SELECT f.id, f.path, f.sha256, p.settings_json FROM processing_runs p
                   JOIN files f ON f.id=p.file_id
                   WHERE p.id=?""",
                (run_id,),
            ).fetchone()
            empty = registered and pdf_fallback.known_empty(db, registered["id"])
        if not registered or Path(registered["path"]).resolve(strict=True) != Path(source).resolve(strict=True):
            raise ValueError("PDF source no longer matches its registered file.")
        if sha256(source) != registered["sha256"]:
            raise ValueError("PDF source changed since registration; review it before processing.")
        configure_model(model=model)
        ocr_dir = output_root() / "ocr"
        if empty:
            return pdf_fallback.recover(connect, now, run_id, source, registered["sha256"], model)
        try:
            result = process_pdf(DB, source, ocr_dir=ocr_dir,
                                 checkpoint=checkpoints.Recorder(connect, run_id, registered["sha256"], pdf=True,
                                     mode=json.loads(registered["settings_json"] or "{}").get("document_mode", "quick")))
        except EmptyOCR:
            return pdf_fallback.recover(connect, now, run_id, source, registered["sha256"], model)

        with connect() as db:
            db.execute(
                """UPDATE processing_runs SET status='completed',
                   finished_utc=?, notes=? WHERE id=?""",
                (now(), str(result), run_id),
            )
        print(f"PDF job {run_id} completed: {result}", flush=True)

    except Exception as error:
        with connect() as db:
            db.execute(
                """UPDATE processing_runs SET status='failed',
                   finished_utc=?, error_text=? WHERE id=?""",
                (now(), str(error), run_id),
            )
        print(f"PDF job {run_id} failed: {error}", flush=True)



# Each interface job passes through the same gate; pausing lets the active job finish.
PROCESSING_LOCK = ProcessingGate()


def processing_controls():
    paused, active = PROCESSING_LOCK.snapshot()
    if paused and active:
        message = "Pause requested — the current job will finish before processing pauses."
    elif paused:
        message = "Processing paused — queued jobs will wait until resumed."
    else:
        message = "Processing enabled. Jobs run one at a time."
    if paused:
        action, label = "/resume-processing", "Cancel pause request" if active else "Resume processing"
    else:
        action, label = "/pause-processing", "Pause after current job" if active else "Pause processing"
    return (f'<section class="panel processing-controls"><p role="status"><strong>{esc(message)}</strong></p>'
            f'<form method="post" action="{action}"><button type="submit">{label}</button></form>'
            '<p class="warning"><strong>Before restarting</strong> · Pause and let the current job finish. '
            'Waiting jobs return paused when this archive restarts. Interrupted work appears under '
            '<a href="/processing?tab=failed">Needs attention</a>.</p></section>')

def run_serial_job(function, *args):
    with PROCESSING_LOCK:
        function(*args)

def run_media_reanalysis(run_id, file_id, source, kind, settings):
    """Run a fresh audio/video analysis in a separate checkpoint database."""
    try:
        with connect() as db:
            cursor = db.execute("UPDATE processing_runs SET status='running',started_utc=? WHERE id=? AND status='queued'", (now(),run_id))
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.
            retain_frames = kind == "video" and frame_gallery.enabled(db)
            original = db.execute("SELECT path,filename,media_type,sha256,size_bytes,registered_utc FROM files WHERE id=?", (file_id,)).fetchone()
        if not original or original["media_type"] != kind or Path(original["path"]).resolve(strict=True) != source.resolve(strict=True):
            raise ValueError("Registered source is unavailable or changed.")
        expected = original["sha256"]
        if settings["source_sha256"] != expected or sha256(source) != expected:
            raise ValueError("Source changed since registration.")
        root = output_root() / 'reanalysis_runs'
        root.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix=f'run_{run_id}_', dir=root))
        temp_db = workspace / 'analysis.db'
        schema = app_paths.SCHEMA.read_text(encoding='utf-8')
        with closing(sqlite3.connect(temp_db)) as db, db:
            db.executescript(schema)
            if kind == "video":
                frame_gallery.configure(db, retain_frames)
            db.execute("INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc) VALUES(?,?,?,?,?,?,?)",
                       (file_id,original["path"],original["filename"],kind,expected,original["size_bytes"],original["registered_utc"]))
            temp_run = db.execute("INSERT INTO processing_runs(file_id,job_type,tool,status) VALUES(?,?,?,'queued')", (file_id,kind+'_interface','reanalysis')).lastrowid
        with connect() as db:
            db.execute("UPDATE processing_runs SET notes=? WHERE id=?", (f'Fresh analysis workspace: {workspace}',run_id))
        if kind == 'video':
            run_video_job(temp_db,file_id,source,temp_run,settings,frame_root() / str(file_id))
            required = {video_options.KINDS[k] for k in settings['pending']}
        else:
            run_audio_job(temp_db,file_id,source,temp_run,settings)
            required = {'audio_transcript','audio_summary'}
        with closing(sqlite3.connect(temp_db)) as db, db:
            db.row_factory = sqlite3.Row
            status = db.execute("SELECT status,error_text FROM processing_runs WHERE id=?", (temp_run,)).fetchone()
            outputs = db.execute("SELECT analysis_kind,model_id,prompt,response_text,created_utc FROM analysis_outputs WHERE file_id=? ORDER BY id", (file_id,)).fetchall()
        if not status or status["status"] != 'completed':
            raise ValueError('Fresh analysis did not complete: ' + ((status["error_text"] or status["status"]) if status else 'unknown'))
        if {row["analysis_kind"] for row in outputs} != required or any(not row["response_text"] or not row["response_text"].strip() for row in outputs):
            raise ValueError("Fresh analysis returned incomplete outputs.")
        if sha256(source) != expected:
            raise ValueError("Source changed during analysis.")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type=?", (file_id,kind)).fetchone()
            if not row or row["sha256"] != expected or Path(row["path"]).resolve(strict=True) != source:
                raise ValueError("Source registration changed during analysis.")
            fresh_ids = {}
            for output in outputs:
                inserted = db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                              VALUES(?,?,?,?,?,?,?)""", (file_id,run_id,output["analysis_kind"],output["model_id"],output["prompt"],output["response_text"],output["created_utc"]))
                if output["analysis_kind"] in ("video_transcript", "video_frame_analysis"):
                    fresh_ids[output["analysis_kind"]] = inserted.lastrowid
                if output["analysis_kind"] == "video_frame_analysis":
                    with closing(sqlite3.connect(temp_db)) as temporary:
                        frame_gallery.copy_images(db, temporary, inserted.lastrowid)
            if "custom_extraction" in required:
                db.execute("UPDATE processing_runs SET settings_json=json_set(settings_json,'$.outputs',json(?)) WHERE id=?",
                           (json.dumps(fresh_ids), run_id))
            db.execute("UPDATE processing_runs SET status='completed',finished_utc=?,notes=? WHERE id=?", (now(),f'Separate {kind} analysis saved; working card unchanged. Workspace: {workspace}',run_id))
    except Exception as error:
        with connect() as db:
            db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
        print(f"Media reanalysis job {run_id} failed: {error}", flush=True)
        return

    # Cleanup is separate from completion. A filesystem failure must never fail a saved job.
    try:
        with connect() as db:
            saved = db.execute("""SELECT analysis_kind,model_id,prompt,response_text,created_utc
                FROM analysis_outputs WHERE file_id=? AND processing_run_id=? ORDER BY id""",
                (file_id, run_id)).fetchall()
        if [tuple(r) for r in saved] != [tuple(r) for r in outputs]:
            print(f"Job {run_id}: output verification failed. Retained {workspace}", flush=True)
            return
        if list(workspace.iterdir()) != [temp_db] or temp_db.is_symlink():
            return
        temp_db.unlink()
        workspace.rmdir()
        with connect() as db:
            db.execute("UPDATE processing_runs SET notes=? WHERE id=?",
                       (f"Separate {kind} analysis verified; working card unchanged.", run_id))
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"Job {run_id}: cleanup incomplete: {error}", flush=True)


def run_pdf_reanalysis(run_id, file_id, source, model):
    try:
        with connect() as db:
            cursor = db.execute("UPDATE processing_runs SET status='running',started_utc=? WHERE id=? AND status='queued'", (now(),run_id))
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.
            config = json.loads(db.execute("SELECT settings_json FROM processing_runs WHERE id=?", (run_id,)).fetchone()[0] or "{}")
            selected_pages = config.get("pdf_pages")
            original = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='pdf'", (file_id,)).fetchone()
            derived = db.execute("""SELECT f.path,f.sha256 FROM derivatives d JOIN files f ON f.id=d.derivative_file_id
                                    WHERE d.source_file_id=? AND d.kind='ocr_pdf' ORDER BY d.id DESC LIMIT 1""", (file_id,)).fetchone()
        if not original or Path(original["path"]).resolve(strict=True) != source.resolve(strict=True) or sha256(source) != original["sha256"]:
            raise ValueError("Original PDF changed or is unavailable.")
        if selected_pages:
            return pdf_fallback.recover(connect, now, run_id, source, original["sha256"], model)
        chosen = Path(derived["path"]).resolve(strict=True) if derived else source
        expected = derived["sha256"] if derived else original["sha256"]
        if not chosen.is_file() or sha256(chosen) != expected:
            raise ValueError("The analysis input changed or is unavailable.")
        coverage = text_coverage(chosen)
        missing = [str(i) for i, count in enumerate(coverage, 1) if not count]
        if not coverage or len(missing) == len(coverage):
            configure_model(model=model)
            return pdf_fallback.recover(connect, now, run_id, source, original["sha256"], model)
        configure_model(model=model)
        sections = pdf_generator.sections(chosen, by_page=True)
        if not sections:
            raise ValueError("PDF contains no indexable text.")
        output = pdf_highlights(sections, checkpoints.Recorder(connect, run_id, original["sha256"], pdf=True,
                                                          mode=config.get("document_mode", "quick")))
        if not isinstance(output, str) or not output.strip():
            raise ValueError("PDF model returned an empty response.")
        if missing:
            output = 'INCOMPLETE TEXT — no extractable text on page(s) ' + ', '.join(missing) + '. Inspect the source and OCR copy. Requires correction.\n\n' + output
        if sha256(source) != original["sha256"] or sha256(chosen) != expected:
            raise ValueError("PDF changed during analysis.")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='pdf'", (file_id,)).fetchone()
            if not current or current["sha256"] != original["sha256"] or Path(current["path"]).resolve(strict=True) != source:
                raise ValueError("PDF registration changed during analysis.")
            if derived:
                match = db.execute("""SELECT 1 FROM derivatives d JOIN files f ON f.id=d.derivative_file_id
                                      WHERE d.source_file_id=? AND d.kind='ocr_pdf' AND f.path=? AND f.sha256=?""", (file_id,str(chosen),expected)).fetchone()
                if not match:
                    raise ValueError("OCR derivative registration changed during analysis.")
            prompt = 'Source: OCR copy' if derived else 'Source: original PDF'
            db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                          VALUES (?,?,'pdf_analysis',?,?,?,?)""", (file_id,run_id,model,prompt,output,now()))
            db.execute("UPDATE processing_runs SET status='completed',finished_utc=?,notes=? WHERE id=?", (now(),prompt+'; working card unchanged.',run_id))
    except Exception as error:
        with connect() as db:
            db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
        print(f"PDF reanalysis job {run_id} failed: {error}", flush=True)


def run_image_reanalysis(run_id, file_id, source, model):
    try:
        with connect() as db:
            cursor = db.execute("UPDATE processing_runs SET status='running', started_utc=? WHERE id=? AND file_id=? AND status='queued'", (now(), run_id, file_id))
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.
            registered = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='image'", (file_id,)).fetchone()
        if not registered or Path(registered["path"]).resolve(strict=True) != source.resolve(strict=True):
            raise ValueError("Registered image no longer matches its source.")
        expected = registered["sha256"]
        if sha256(source) != expected:
            raise ValueError("Image source changed since registration.")
        output = analyze_image(source, model)
        if not isinstance(output, str) or not output.strip():
            raise ValueError("Image model returned an empty response.")
        if sha256(source) != expected:
            raise ValueError("Image source changed during analysis.")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            registered = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='image'", (file_id,)).fetchone()
            if not registered or registered["sha256"] != expected or Path(registered["path"]).resolve(strict=True) != source.resolve(strict=True):
                raise ValueError("Image registration changed during analysis.")
            db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                          VALUES (?,?,'image_analysis',?,?,?,?)""", (file_id,run_id,model,IMAGE_PROMPT,output,now()))
            db.execute("UPDATE processing_runs SET status='completed',finished_utc=?,notes=? WHERE id=?",
                       (now(),"Separate reanalysis saved; working card unchanged.",run_id))
    except Exception as error:
        with connect() as db:
            db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
        print(f"Image reanalysis job {run_id} failed: {error}", flush=True)


def video_choices(data, digest, batch=False):
    def value(key):
        return data.get(key, [""])[0]
    settings = make_video_settings(digest, value("frame_interval" if batch else "interval"),
                               value("vision_model" if batch else "vision"),
                               value("whisper_model" if batch else "whisper"),
                               value("summary_model" if batch else "summary"),
                               video_options.parse(data), value("custom_model"), value("video_prompt"))
    if "custom" in settings["video_stages"]:
        settings["source_version"] = value("source_version") or "edited"
    return settings


def required_models(route, data, kinds, stages, custom):
    """Validate only fields used by the submitted task, including mixed batches."""
    if route == "/process-pdf" and "page_action" in data:
        if data["page_action"] == ["vision"]:
            yield "pdf_vision", "vision"
        return
    batch = route == "/batch-start"
    if route == "/custom-extraction":
        yield "model", "vision" if "image" in kinds else "text"
        return
    if batch and custom:
        if kinds - {"image"}:
            yield "extraction_text", "text"
        if "image" in kinds:
            yield "extraction_vision", "vision"
        return
    if kinds & {"pdf", "document"}:
        single = "pdf_model_single" if route == "/process-pdf" else "model"
        yield ("pdf_model" if batch else single), "text"
    if "pdf" in kinds and data.get("pdf_fallback") == ["vision"]:
        yield "pdf_vision", "vision"
    if "image" in kinds:
        yield ("image_model" if batch else "model"), "vision"
    if "audio" in kinds:
        yield ("audio_summary" if batch else "summary"), "text"
    if "frames" in stages:
        yield ("vision_model" if batch else "vision"), "vision"
    if "summary" in stages:
        yield ("summary_model" if batch else "summary"), "text"
    if "custom" in stages:
        yield "custom_model", "text"


def batch_types(ids):
    if not ids:
        raise ValueError("Select at least one archive item.")
    with connect() as db:
        return {row[0] for row in db.execute(
            "SELECT DISTINCT media_type FROM files WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),))}


def setup_problem(route, data):
    """Check the requested stages before queuing work."""
    if route == "/process-pdf" and data.get("page_action") == ["contrast"]:
        return None if shutil.which("tesseract") else "Local OCR is unavailable on this installation."
    intel = managed_engine.intel_trial()
    if route == "/batch-start":
        ids = [int(key) for key in data.get("file_id", [])]
        kinds = batch_types(ids)
    elif route == "/reanalyze-media":
        kinds = set(data.get("kind", []))
    else:
        kinds = {route.rsplit("-", 1)[-1]}
    custom = data.get("batch_mode") == ["custom"]
    stages = video_options.parse(data) if "video" in kinds and not custom else []
    if intel and not custom and ("audio" in kinds or "transcript" in stages):
        return "This Intel trial does not include speech transcription."
    if kinds == {"video"} and stages == ["transcript"]:
        return None
    if route == "/custom-extraction" and local_ai.active.provider == "builtin":
        with connect() as db:
            kinds = {r[0] for r in db.execute("SELECT media_type FROM files WHERE id=?", (data["file_id"][0],))}
    active = local_ai.active
    if active.provider == "builtin":
        if not managed_engine.available():
            return "The built-in engine is unavailable."
        catalog = model_manager.Catalog()
        if not catalog.eligible("text"):
            return "Choose an installed model in Model Manager and click Use and load."
        for field, role in required_models(route, data, kinds, stages, custom):
            name = data.get(field, [""])[0].strip() or catalog.default(role)
            if not name:
                return f"Choose a compatible {role} model on this form or in Settings → Processing defaults."
            if name not in catalog.eligible(role):
                return f"The selected {role} model differs from the available choices. Refresh the form."
            data[field] = [name]
    elif active.provider == "lmstudio":
        try:
            if local_ai.models():
                return None
        except (OSError, ValueError):
            pass
        return "No LM Studio models were found. Start your chosen provider or select a built-in model under Installed."
    return None


def requested_document_mode(data, *, pdf=True):
    value = data.get("document_mode", [None])[0]
    if value is None:
        value = processing_defaults().get("document_mode", "quick")
    return document_analysis.mode(value, pdf=pdf)


def processing_defaults():
    builtins = dict(text=AUDIO_SUMMARY_MODEL, vision=IMAGE_MODEL, whisper=AUDIO_WHISPER_MODEL,
                    interval=video_options.DEFAULT_INTERVAL)
    try:
        archives = settings.read_preferences().get("processing_defaults", {})
        saved = archives.get(settings.defaults_key(DB)) if isinstance(archives, dict) else None
        if isinstance(saved, dict):
            builtins = settings.validate_defaults(saved)
    except (ValueError, OSError):
        pass  # Keep archive forms usable if local preferences are unreadable.
    if local_ai.active.provider == "builtin":
        catalog = model_manager.Catalog()
        # Retain previously entered limits for the advanced override.
        builtins.update(context_window.preferences(builtins))
        builtins.setdefault("token_mode", "auto")
        builtins.setdefault("reasoning", "default")
        builtins.update({role: catalog.default(role) for role in model_manager.ROLES})
    return builtins


def video_controls_html(previous, kinds=(), batch=False, workload=(), preferences=None):
    prefs = preferences or processing_defaults()
    defaults = dict(frame_interval=prefs["interval"], vision_model=prefs["vision"],
                    whisper_model=prefs["whisper"], summary_model=prefs["text"], custom_model=prefs["text"])
    defaults.update(previous)
    if local_ai.active.provider == "builtin":
        defaults.update(vision_model=prefs["vision"], summary_model=prefs["text"], custom_model=prefs["text"])
    return video_options.controls(defaults, kinds, batch, workload)


def dispatch_batch_item(job, settings):
    if job.get("job_type", "").endswith("_reanalysis") or job.get("job_type") == "custom_extraction":
        return run_restored_item(job["run_id"])
    source = Path(job["path"]).resolve(strict=True)
    file_id, run_id, kind = job["file_id"], job["run_id"], job["media_type"]
    if kind == "document":
        text_documents.run(connect, now, run_id)
    elif kind == 'pdf':
        run_pdf_job(run_id, source, settings['pdf_model'])
    elif kind == 'image':
        run_image_job(DB, file_id, source, run_id, settings['image_model'])
    elif kind == 'video':
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT settings_json FROM processing_runs WHERE id=? AND status='queued'", (run_id,)).fetchone()
            if not row:
                return
            video_settings = json.loads(row["settings_json"])
            if "pending" not in video_settings:
                # A paused batch from the previous release requested the full pipeline.
                digest = db.execute("SELECT sha256 FROM files WHERE id=?", (file_id,)).fetchone()[0]
                legacy = make_video_settings(digest, settings["frame_interval"], settings["vision_model"],
                                             settings["whisper_model"], settings["summary_model"])
                video_settings = video_options.plan(db, file_id, legacy)
                db.execute("""UPDATE processing_runs SET settings_json=json_set(?,'$.response_limits',
                           json_extract(settings_json,'$.response_limits'),'$.local_ai',json_extract(settings_json,'$.local_ai')) WHERE id=?""", (json.dumps(video_settings), run_id))
            video_options.remember(db, file_id, video_settings, now())
        run_video_job(DB, file_id, source, run_id, video_settings, frame_root() / str(file_id))
    elif kind == 'audio':
        with connect() as db:
            file_row = db.execute('SELECT sha256 FROM files WHERE id=?', (file_id,)).fetchone()
        if not file_row:
            raise ValueError('Audio file no longer exists in the archive.')
        audio_settings = make_audio_settings(file_row['sha256'], settings.get('audio_whisper') or settings['whisper_model'], settings.get('audio_summary') or settings['summary_model'])
        settings_json = json.dumps(audio_settings, sort_keys=True)
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS audio_interface_configs (
                file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                settings_json TEXT NOT NULL, created_utc TEXT NOT NULL)""")
            if not db.execute("SELECT 1 FROM processing_runs WHERE id=? AND status='queued'", (run_id,)).fetchone():
                return
            saved = db.execute('SELECT settings_json FROM audio_interface_configs WHERE file_id=?', (file_id,)).fetchone()
            partial = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='audio_transcript'", (file_id,)).fetchone()
            if partial and (not saved or saved['settings_json'] != settings_json):
                raise ValueError('Existing partial audio analysis uses different or unknown settings.')
            db.execute("""INSERT INTO audio_interface_configs(file_id,settings_json,created_utc)
                          VALUES(?,?,?) ON CONFLICT(file_id) DO UPDATE SET settings_json=excluded.settings_json""",
                       (file_id,settings_json,now()))
            db.execute("""UPDATE processing_runs SET settings_json=json_set(?,'$.response_limits',
                       json_extract(settings_json,'$.response_limits'),'$.local_ai',json_extract(settings_json,'$.local_ai')) WHERE id=?""", (settings_json,run_id))
        run_audio_job(DB, file_id, source, run_id, audio_settings)
    else:
        raise ValueError(f'{kind} processing is not connected.')


def locate_form(fid, old_path):
    return f"""<div class="panel" style="overflow-wrap:anywhere">
<p class="warning">Original unavailable at {esc(old_path)}</p>
<p>Reconnect the drive and refresh, or locate the file if you moved or renamed it.
Only a file with identical contents can be reconnected.</p>
<form method="post" action="/verify-original">
<input type="hidden" name="file_id" value="{fid}">
<button type="submit" name="choose" value="1">Locate missing original…</button>
</form>
<details><summary>Enter a file path</summary>
<form class="toolbar" method="post" action="/verify-original">
<input type="hidden" name="file_id" value="{fid}">
<label>Full file path <input name="path" required></label>
<button type="submit">Verify this location</button></form></details></div>"""


def held_file_details(item, first_in_scan, db):
    path = Path(item["path"])
    actions = []
    if item["status"] == "enable_documents":
        return (f'<li><strong>{esc(path.name)}</strong> · Document support is disabled in this archive. '
                '<a href="/settings#documents">Enable in Settings</a>, then rescan.</li>')
    if item["status"] == "changed_on_disk":
        match = db.execute("SELECT id, path FROM files WHERE path=?", (str(path),)).fetchone()
        reason = "File changed since registration"
        guidance = ("Compare this file with the archived record. To keep both versions, save the changed "
                    "file under a new name, restore the original at its registered path, then rescan.")
    else:
        match = db.execute("SELECT id, path FROM files WHERE sha256=? ORDER BY id LIMIT 1",
                           (item["sha256"],)).fetchone()
        if match:
            reason = "Identical content already registered"
            guidance = "Use the existing archive record. You can leave this copy where it is."
            if (not Path(match["path"]).is_file()
                    and archive_items.original_ids(db, [match["id"]]) == [match["id"]]
                    and not db.execute("SELECT 1 FROM derivatives WHERE derivative_file_id=?", (match["id"],)).fetchone()):
                guidance = "The registered original is missing. Verify this file to review its new location."
                actions.append(f"""<form method="post" action="/verify-original" target="_blank" rel="noopener">
<input type="hidden" name="file_id" value="{match["id"]}">
<input type="hidden" name="path" value="{esc(path)}">
<button type="submit">Verify this location ↗</button></form>""")
        else:
            reason = "Duplicate in this folder"
            earlier = first_in_scan.get(item["sha256"])
            if earlier and earlier["status"] == "new":
                guidance = f'Only one copy is needed. Select {Path(earlier["path"]).name} under New files.'
                actions.append(f'<button type="button" data-match="{item["sha256"]}">Find in new files</button>')
            else:
                guidance = "Review the changed file in this folder first, then rescan."
    location = ""
    if match:
        location = f'<p>Registered path · {esc(match["path"])}</p>'
        actions.append(f'<a href="/?id={match["id"]}" target="_blank" rel="noopener">View archive record ↗</a>')
    token = history.signature(DB, None, path, "held-file")
    return f"""<li><strong>{esc(path.name)}</strong> · {reason}
{location}<p>{esc(guidance)}</p>
<div class="toolbar">{"".join(actions)}
<form method="post" action="/reveal-held-file">
<input type="hidden" name="path" value="{esc(path)}">
<input type="hidden" name="token" value="{token}">
<button type="submit">Show held file in Finder</button>
</form></div></li>"""


# Track workers even if an external drive disappears and the queue cannot be read.
_workers = set()
_export_job = None


def start_export(job):
    # Independent from model processing, but block database switches while reading.
    thread = threading.Thread(target=job.run, args=(connect,), daemon=True)
    _workers.difference_update([old for old in _workers if not old.is_alive()])
    try:
        thread.start()
    except RuntimeError:
        job.state, job.error = "failed", "Could not start export. Try again."
        return
    _workers.add(thread)


def report_budget(ids, kind, limit):
    """Record only numeric diagnostics for the running item, never prompt text."""
    context = managed_engine.engine.context or managed_engine.CONTEXT
    record = json.dumps(dict(kind=kind, limit=limit, context=context))
    record_diagnostic(ids, "$.last_budget", record)


def record_diagnostic(ids, key, record):
    try:
        with connect() as db:
            db.execute("PRAGMA busy_timeout=0")
            db.execute("""UPDATE processing_runs SET settings_json=
                json_set(settings_json,?,json(?))
                WHERE status='running' AND id IN (SELECT value FROM json_each(?))""",
                (key, record, json.dumps(ids)))
    except sqlite3.OperationalError:
        # A progress update must not interrupt inference during a competing write.
        pass


def start_worker(thread, ids=()):
    # A processing thread owns one submission. All jobs in a batch share its limits.
    if ids:
        run_ids = tuple(ids)
        thread.report_load = lambda sample: record_diagnostic(run_ids, "$.load_estimate", json.dumps(sample))
        thread.report_budget = lambda kind, limit: report_budget(run_ids, kind, limit)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            first = db.execute("SELECT settings_json FROM processing_runs WHERE id=?", (ids[0],)).fetchone()
            job = json.loads(first[0] or "{}") if first else {}
            if job.get("local_ai") and job["local_ai"] != local_ai.active.record():
                raise RuntimeError("Saved AI connection changed. Review Settings before retrying.")
            if local_ai.active.provider == "builtin":
                thread.model_routes = model_manager.Catalog().routes()
            saved = job.get("response_limits")
            thread.response_limits = model_responses.limits(saved if saved is not None else processing_defaults())
            db.executemany("""UPDATE processing_runs SET settings_json=json_set(
                COALESCE(settings_json,'{}'),'$.local_ai',json(?))
                WHERE id=? AND status='queued' AND json_extract(settings_json,'$.local_ai') IS NULL""",
                [(json.dumps(local_ai.active.record()), rid) for rid in ids])
            if saved is None:
                encoded = json.dumps(thread.response_limits)
                db.executemany("""UPDATE processing_runs SET settings_json=
                    json_set(settings_json,'$.response_limits',json(?))
                    WHERE id=? AND status='queued'""", ((encoded, rid) for rid in ids))
    with _request_lock:
        _workers.difference_update([old for old in _workers if not old.is_alive()])
        PROCESSING_LOCK.start(thread, ids)
        _workers.add(thread)


_request_lock = threading.RLock()
_requests = 0
_stopping = False
_submission_lock = threading.Lock()


@contextmanager
def request_slot(exclusive=False):
    """Keep the active DB stable throughout each request and job submission."""
    global _requests
    with _request_lock:
        if _stopping:
            yield False
            return
        if exclusive:
            yield _requests == 0
            return
        _requests += 1
    try:
        yield True
    finally:
        with _request_lock:
            _requests -= 1


class Handler(BaseHTTPRequestHandler):
    def page(self, body, status=200):
        if SESSION:
            field = f'<input type="hidden" name="archive_token" value="{SESSION.token}">'
            body = re.sub(r'<form\b[^>]*method="post"[^>]*>', lambda m: m.group() + field, body)
        active_db = DB if not SESSION or SESSION.available(DB) else None
        if active_db and re.search(r'<textarea[^>]*name="(?:video_prompt|prompt)"', body):
            with connect() as db:
                body += custom_extraction.library_controls(custom_extraction.library(db))
        paused, running = PROCESSING_LOCK.snapshot()
        pause_notice = ""
        if active_db and paused:
            pause_notice = ' · <a href="/processing">' + ("Pause requested" if running else "Processing paused") + ' · Review queue</a>'
        if (active_db and local_ai.active.provider == "builtin" and not local_ai.active.configured
                and urlparse(self.path).path not in ("/settings", "/models")
                and not self.path.startswith("/settings/")
                and not model_manager.Catalog().eligible("text")):
            body = ('<p class="notice"><strong>Local AI needs a model.</strong> '
                    '<a href="/models?setup=1">Set up local AI</a> before analysis. '
                    'You can still register and organize files.</p>') + body
        content = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>File Archive Research Tool · F.A.R.T.</title>
<style>
* {{ box-sizing: border-box; }}
body {{ margin: 0; font: 15px system-ui, sans-serif; background: #f4f3f0; color: #20292e; }}
.masthead {{ background: #26343b; color: white; padding: .75rem 1.5rem; display: flex; flex-wrap: wrap; gap: .8rem 2rem; align-items: center; justify-content: space-between; }}
.brand {{ min-width: 0; display: grid; gap: .15rem; }}
.brand-name {{ font-size: 1.05rem; letter-spacing: .01em; }}
.brand-line {{ display: flex; align-items: center; gap: .65rem; color: #94e1d4; }}
.brand-line strong {{ letter-spacing: .1em; font-size: .9rem; }}
.brand-line svg, .brand-line strong {{ flex: none; }}
.brand-line em {{ font: italic 1rem/1.3 Georgia, serif; color: #e3f5f1; text-wrap: balance; }}
@media (max-width: 600px) {{
  .brand-line {{ flex-wrap: wrap; row-gap: .25rem; }}
  .brand-line em {{ flex-basis: 100%; }}
}}
nav {{ display: flex; flex-wrap: wrap; align-items: center; gap: .65rem clamp(.9rem, 2vw, 2rem); }}
.video-options {{ margin: 1rem 0; min-width: 0; border: 1px solid #cbd7d7; border-radius: 6px; }}
.video-cost {{ margin: 0 0 .8rem; }}
.video-cost p {{ margin: .4rem 0 0; }}
.video-options legend {{ font-weight: 700; }}
.video-options > div {{ padding: .7rem 0; border-top: 1px solid #dae4e4; }}
.video-options [data-stage] {{ padding: .6rem 0 0 1.6rem; }}
.video-options input[type=number] {{ width: 6rem; }}
.video-options textarea {{ display: block; width: 100%; }}
.video-options input[type=checkbox] {{ accent-color: #215a59; }}
.jobs {{ max-width: 1050px; margin: auto; overflow-wrap: anywhere; }}
.jobs-top, .job-tabs, .processing-controls {{ display: flex; gap: .8rem 1.25rem; align-items: center; flex-wrap: wrap; }}
.jobs-top h1 {{ margin: 0 auto 0 0; }}
.jobs-top, .job-tabs {{ margin: 1rem 0; }}
.processing-controls p {{ margin: 0; }}
.processing-controls .warning {{ flex-basis: 100%; }}
.models .primary {{ display: inline-block; padding: .65rem 1rem; background: #185c5b; color: white; border-radius: .35rem; font-weight: 700; }}
.models .panel {{ margin: 1rem 0; padding: 1.25rem; }}
.models .panel h2 {{ margin: .3rem 0; }}
.models .panel > strong {{ color: #185c5b; }}
.models .panel code {{ display: block; margin: .6rem 0; }}
.models .panel summary {{ color: #185c5b; font-weight: 600; cursor: pointer; }}
.models progress {{ width: min(25rem, 100%); margin: .8rem; accent-color: #185c5b; }}
.jobs a {{ color: #185c5b; }}
.job-tabs a[aria-current] {{ background: #194c4d; color: white; padding: .6rem .9rem; border-radius: 5px; text-decoration: none; }}
.job-tabs .cancel-link {{ margin-left: auto; color: #973e26; }}
.job {{ margin-bottom: .7rem; }}
.job h2 {{ margin: .65rem 0 0; font-size: 1.05rem; }}
.job h2 a {{ text-decoration: none; }}
.job h2 a:hover {{ text-decoration: underline; }}
.job p {{ margin: .5rem 0 0; }}
.job-state {{ margin-right: .8rem; }}
.job.running {{ border-left: 5px solid #21716c; background: #f3fcf9; }}
.running .job-stage {{ font-size: 1.15rem; font-weight: 600; color: #164b4c; }}
.job.failed, .job.interrupted {{ border-left: 5px solid #b85a38; }}
 .job.partial {{ border-left: 5px solid #cb860d; background: #fffaec; }}
.job.partial .job-state {{ color: #804800; }}
.job.recovered {{ border-left: 5px solid #21716c; background: #f3fcf9; }}
.job.recovered .job-state {{ color: #155451; }}
.job .switch-advice {{ color: #704100; }}
.job .recovery-actions {{ gap: .8rem 1.1rem; margin: .9rem 0; flex-wrap: wrap; }}
.job .recovery-actions form {{ margin: 0; }}
.job details {{ margin-top: .75rem; }}
.job summary {{ cursor: pointer; }}
.jobs progress {{ margin-top: .45rem; width: 100%; accent-color: #21716c; }}
.settings {{ max-width: 920px; margin: auto; overflow-wrap: anywhere; }}
.settings-tabs[hidden] {{ display: none; }}
.settings-tabs {{ gap: .35rem; margin: 1rem 0; padding: .35rem; background: #e5edec; border-radius: 8px; }}
.settings-tabs a {{ flex: 1 0 auto; text-align: center; font-weight: 600; padding: .65rem .7rem; color: #194c4d; border-radius: 5px; }}
.settings-tabs a[aria-current] {{ background: #194c4d; color: white; }}
.settings .panel {{ margin-bottom: 1rem; padding: 1.25rem; }}
.settings .toolbar {{ margin: .45rem 0 .8rem; align-items: center; }}
.settings input:not([type=hidden]) {{ flex: 1 1 22rem; min-width: 0; max-width: 100%; }}
.settings label {{ font-weight: 600; }}
.archive-preview {{ background: #eef6f4; border-left: 4px solid #215a59; padding: .75rem 1rem; margin-bottom: 1rem; }}
.archive-preview output {{ display: block; margin-top: .3rem; font-family: monospace; white-space: pre-wrap; }}
.settings button[type=submit]:enabled {{ border: 1px solid #215a59; border-radius: 5px; background: #215a59; color: white; }}
.settings .toolbar span {{ flex: 1; min-width: 0; }}
nav a:hover, nav a:focus-visible {{ text-decoration: underline; text-underline-offset: .25em; }}
.inbox-scroll {{ max-height: 50vh; overflow: auto; border: 1px solid #d5d9da; border-radius: 5px; }}
.inbox-table {{ width: 100%; border-collapse: collapse; min-width: 430px; }}
.inbox-table th {{ position: sticky; top: 0; background: #eef1f1; text-align: left; z-index: 1; }}
.inbox-table th, .inbox-table td {{ padding: .65rem; border-bottom: 1px solid #e5e7e7; }}
.inbox-table td:first-child {{ overflow-wrap: anywhere; }}
.inbox-actions {{ display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap; margin-top: 1rem; }}
.inbox-database {{ margin-bottom: 1rem; padding: 1rem 1.2rem; background: #163f42; color: white; border-radius: 6px; overflow-wrap: anywhere; }}
.inbox-database h2 {{ margin: 0 0 .35rem; font-size: 1.3rem; }}
.inbox-database h2 span {{ display: inline-block; color: #163f42; background: #c9f1df; padding: .25rem .55rem; border-radius: 4px; font-size: .85rem; vertical-align: middle; margin-right: .5rem; }}
.inbox-database p {{ margin: .55rem 0 0; }}
.inbox-held {{ margin-top: 1rem; padding: 1rem; background: #fff8e8; border: 1px solid #ead6a8; border-radius: 6px; overflow-wrap: anywhere; }}
.inbox-held summary h2 {{ display: inline; margin: 0; }}
.inbox-held ul {{ list-style: none; padding: 0; margin: 0; }}
.inbox-held li {{ padding-top: .8rem; margin-top: .8rem; border-top: 1px solid #ead6a8; }}
.inbox-held p {{ margin: .45rem 0; }}
.inbox-held .toolbar {{ align-items: center; margin: .5rem 0 0; }}
.inbox-held button {{ padding: .35rem .65rem; }}
.inbox-held a {{ color: #17545a; }}
.inbox-source {{ margin-bottom: 1.25rem; background: #f1f5f5; border-radius: 6px; padding: 1rem; overflow-wrap: anywhere; }}
.inbox-source .toolbar {{ align-items: center; margin: .6rem 0 0; }}
.inbox-source input[name=folder] {{ flex: 1; min-width: 0; }}
.inbox-source p {{ margin: .45rem 0; }}
.inbox-source summary, .inbox-held summary {{ cursor: pointer; }}
.inbox-table input[type=checkbox] {{ width: 1.15rem; height: 1.15rem; accent-color: #215a59; }}
.inbox-table tr:has(input:checked) {{ background: #edf7f4; }}
.inbox-actions button {{ background: #215a59; color: white; border: 0; border-radius: 5px; padding: .75rem 1.1rem; }}
#inbox-form button:disabled {{ cursor: default; opacity: .55; }}
#inbox-form .toolbar {{ align-items: center; }}
#inbox-form .toolbar button {{ padding: .4rem .65rem; }}
#inbox-form .toolbar input[type=search] {{ min-width: min(100%, 14rem); }}
nav a {{ color: white; text-decoration: none; }}
nav .active {{ background: #52636b; padding: .5rem .8rem; border-radius: 5px; }}
.notice {{ padding: .7rem 1.5rem; background: #fff2cb; }}
main {{ max-width: 1400px; margin: auto; padding: 1.5rem; }}
.toolbar {{ display: flex; gap: .6rem; margin-bottom: 1rem; flex-wrap: wrap; }}
input, select, button, textarea {{ font: inherit; padding: .6rem; }}
input[type=search] {{ flex: 1; min-width: 220px; }}
button {{ cursor: pointer; }}
.lm-model-controls {{ display: grid; grid-template-columns: minmax(0, 17rem) max-content; gap: .4rem; width: min(100%, 28rem); align-items: center; margin: .4rem 0; }}
.lm-model-controls select {{ width: 100%; min-width: 0; }}
.lm-model-controls small {{ grid-column: 1 / -1; }}
@media (max-width: 420px) {{ .lm-model-controls {{ grid-template-columns: minmax(0, 1fr); }} }}
.layout {{ display: grid; grid-template-columns: minmax(240px, 32%) 1fr; gap: 1rem; }}
.panel {{ background: white; border: 1px solid #d5d9da; border-radius: 6px; padding: 1rem; }}
.archive-layout {{ height: max(400px, calc(100vh - 210px)); }}
.analysis-tabs {{ display:flex; flex-wrap:wrap; border-bottom:1px solid #bdcfce; gap:.5rem; }}
.analysis-tabs a {{ padding:.6rem .75rem; text-decoration:none; color:#17545a; }}
.analysis-tabs a[aria-current] {{ background:#eef6f4; border-bottom:3px solid #17545a; font-weight:600; }}
.analysis-tabs a:hover {{ text-decoration:underline; }}
.analysis-list {{ max-height:16rem; overflow:auto; }}
.section-picker {{ display:flex; gap:.5rem; align-items:end; flex-wrap:wrap; margin-top:1rem; }}
.section-picker label {{ flex:1 1 18rem; min-width:0; }}
.section-picker select {{ display:block; width:100%; margin-top:.3rem; }}
.section-note {{ padding:.65rem; border-top:1px solid #d5d9da; scroll-margin-top:1rem; }}
.section-note summary {{ cursor:pointer; color:#17545a; font-weight:600; }}
.section-note div {{ white-space:pre-wrap; margin-top:.65rem; }}
.section-note:target {{ background:#eef6f4; }}
.archive-list-panel {{ min-width: 0; display: flex; flex-direction: column; min-height: 0; }}
.archive-list-panel form {{ display: flex; flex-direction: column; flex: 1; min-height: 0; }}
.archive-results {{ flex: 1; min-height: 0; overflow-y: auto; margin: .5rem 0; }}
#detail-bulk:not([hidden]) {{ display: flex; flex-wrap: wrap; gap: .55rem; align-items: center; padding: .75rem; margin-bottom: .75rem; background: #eef6f4; border-left: 4px solid #215a59; }}
#detail-bulk select {{ max-width: 100%; min-width: 0; }}
.archive-layout .add-selection:enabled {{ background: #215a59; color: white; border: 1px solid #215a59; border-radius: 5px; font-weight: 600; }}
.archive-bulk-controls {{ padding-top: .5rem; border-top: 1px solid #ddd; }}
.archive-detail-panel {{ min-width: 0; overflow-wrap: anywhere; min-height: 0; overflow-y: auto; }}
@media (max-width: 700px) {{
  .archive-layout {{ height: auto; }}
  .archive-results {{ max-height: 40vh; flex: none; }}
  .archive-detail-panel {{ max-height: 65vh; }}
}}
.item {{ display: block; padding: .8rem; border-bottom: 1px solid #eee; color: inherit; text-decoration: none; }}
.workspace-row {{ display: flex; align-items: center; flex-wrap: wrap; gap: .5rem; border-bottom: 1px solid #ddd; }}
.workspace-row .item {{ flex: 1 1 18rem; min-width: 0; overflow-wrap: anywhere; border: none; }}
.workspace-edit input, .workspace-edit textarea {{ box-sizing: border-box; width: min(100%, 40rem); }}
.archive-results .item {{ display: flex; gap: .6rem; align-items: flex-start; }}
.archive-results .item a {{ min-width: 0; overflow-wrap: anywhere; color: #17545a; text-decoration: none; }}
.archive-results .item a:hover strong, .archive-results .item a:focus-visible strong {{ text-decoration: underline; }}
.archive-results .muted {{ display: block; font-size: .9rem; margin-top: .2rem; }}
.item.selected {{ background: #e0efed; box-shadow: inset 4px 0 #216661; }}
.archive-selection {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: .4rem; }}
.archive-bulk-controls, .card-actions, .original-actions {{ display: flex; flex-wrap: wrap; gap: .55rem; align-items: center; }}
.archive-bulk-controls select {{ max-width: 100%; min-width: 0; }}
.card-actions {{ margin-top: .75rem; gap: 1rem; }}
.archive-list-panel button:disabled {{ cursor: default; }}
.muted, .lm-model-controls small, .video-options > p {{ color: #243f49; font-weight: 600; line-height: 1.45; }}
.lm-model-controls small {{ font-size: .93rem; }}
.notice, .badge, .inbox-held p, .inbox-database p {{ font-weight: 600; }}
.warning, .ocr-warning, .video-cost, main .notice, .job [role="note"] {{
  background: #fff2cc;
  border-left: 5px solid #ad570a;
  padding: .7rem 1rem;
  color: #522b08;
  font-weight: 650;
  line-height: 1.45;
  overflow-wrap: anywhere;
}}
.warning strong, .video-cost strong, main .notice strong {{ font-weight: 800; }}
main .ai-reminder, main .check-warning {{ color: #a1121b; font-weight: 800; }}
main .ai-reminder {{ background: #fff2f2; border-left-color: #b51a23; }}
.badge {{ display: inline-block; background: #ffe0a3; padding: .3rem .55rem; border-radius: 4px; }}
.pill {{ display: inline-block; background: #e5ecef; padding: .3rem .55rem; border-radius: 4px; margin: .15rem; }}
.card-preview {{
  max-height: 360px;
  overflow-y: auto;
  overflow-wrap: anywhere;
  padding: 1rem 1.2rem;
  border: 1px solid #d5d9da;
  border-radius: 6px;
  background: #fafafa;
  line-height: 1.55;
}}
.card-preview h3, .card-preview h4 {{ margin: .8rem 0 .4rem; }}
.card-preview p {{ margin: .45rem 0; }}
.document-actions {{ display: flex; gap: .6rem; flex-wrap: wrap; }}
h1, h2, h3 {{ margin-top: 0; }}
hr {{ border: 0; border-top: 1px solid #ddd; margin: 1.2rem 0; }}
form.inline {{ display: inline-flex; gap: .5rem; flex-wrap: wrap; }}
#workspace-picker {{ width: min(540px, 90vw); max-height: 80vh; overflow: auto; padding: 1.2rem; border: 1px solid #aeb9bd; border-radius: 8px; }}
#workspace-picker:not([open]) {{ display: none; }}
#workspace-picker.inline-picker[open] {{ position: static; display: block; width: auto; margin: 1rem 0; }}
#workspace-picker::backdrop {{ background: rgba(20,30,35,.45); }}
.workspace-choices {{ max-height: 40vh; overflow-y: auto; border: 1px solid #d5d9da; border-radius: 4px; }}
.workspace-choice {{ display: block; padding: .55rem; border-bottom: 1px solid #eee; overflow-wrap: anywhere; }}
.workspace-dialog-actions {{ display: flex; gap: .5rem; align-items: center; flex-wrap: wrap; margin-top: 1rem; }}
@media (max-width: 700px) {{ .layout {{ grid-template-columns: 1fr; }}  .masthead {{ padding: .8rem 1rem; }} }}
</style>
</head>
<body>
<header class="masthead">
<div class="brand">
<strong class="brand-name">File Archive Research Tool</strong>
<div class="brand-line">
<strong>F.A.R.T.</strong>
<svg width="30" height="18" viewBox="0 0 30 18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round">
<path d="M4 5.5h11a2.3 2.3 0 1 0-2.3-2.3M1 9h24a3 3 0 1 0-3-3M7 12.5h11a2.3 2.3 0 1 1-2.3 2.3"/>
</svg>
<em>Even if it doesn't smell like roses, it can still be a breeze.</em>
</div>
</div>
<nav aria-label="Main">
<a href="/inbox"{(' class="active" aria-current="page"' if urlparse(self.path).path == '/inbox' else '')}>Inbox</a>
<a href="/"{(' class="active" aria-current="page"' if urlparse(self.path).path == '/' and parse_qs(urlparse(self.path).query).get('recent', [''])[0] != '1' else '')}>Archive</a>
<a href="/?recent=1"{(' class="active" aria-current="page"' if urlparse(self.path).path == '/' and parse_qs(urlparse(self.path).query).get('recent', [''])[0] == '1' else '')}>Recently added</a>
<a href="/workspaces">Workspaces</a>
<a href="/processing">Processing</a>
<a href="/settings"{(' class="active" aria-current="page"' if urlparse(self.path).path == '/settings' else '')}>Settings</a>
<a href="/help" target="_blank" rel="noopener">Help ↗</a>
</nav>
</header>
<div class="notice">
Active database <strong title="{esc(active_db or '')}">{esc(active_db.name) if active_db else 'None selected'}</strong> · <a href="/settings">Manage databases</a>{pause_notice}
</div>
<main>{body}</main>
<script>
document.addEventListener("DOMContentLoaded", () => {{
  const list = document.querySelector(".archive-results");
  if (!list) return;
  // Swap only the saved results so selections and draft fields stay intact.
  const savedPanel = document.getElementById("saved-analyses");
  if (savedPanel) {{
    async function switchView(url) {{
      if (savedPanel.hasAttribute("aria-busy")) return;
      savedPanel.setAttribute("aria-busy", "true");
      try {{
        const response = await fetch(url);
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const next = page.getElementById("saved-analyses");
        const token = doc => doc.querySelector('[name="archive_token"]')?.value;
        if (!response.ok || !next || next.dataset.file !== savedPanel.dataset.file ||
            token(document) !== token(page)) throw new Error();
        savedPanel.replaceChildren(...next.childNodes);
        history.replaceState(history.state, "", url);
        savedPanel.querySelector('[aria-current="page"]').focus({{preventScroll:true}});
        savedPanel.scrollIntoView({{block:"nearest"}});
      }} catch {{
        location.assign(url);
      }} finally {{
        savedPanel.removeAttribute("aria-busy");
      }}
    }}
    savedPanel.addEventListener("click", event => {{
      const link = event.target.closest(".analysis-tabs a");
      if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      switchView(link.href);
    }});
    savedPanel.addEventListener("submit", event => {{
      if (!event.target.matches(".section-picker")) return;
      event.preventDefault();
      const url = new URL(event.target.action);
      url.search = new URLSearchParams(new FormData(event.target));
      switchView(url.href);
    }});
  }}
  const selectAll = document.getElementById("archive-select-all");
  const counter = document.getElementById("archive-count");
  const boxes = Array.from(list.querySelectorAll("input[name=file_id]"));
  const actions = document.querySelectorAll(".archive-bulk-controls button");
  const detailBulk = document.getElementById("detail-bulk");
  const destination = document.getElementById("bulk-destination");
  const bulkButtons = document.querySelectorAll(".add-selection");
  const mirror = detailBulk?.querySelector("select");
  if (mirror) {{
    destination.addEventListener("change", () => mirror.value = destination.value);
    mirror.addEventListener("change", () => destination.value = mirror.value);
    detailBulk.querySelector("button").addEventListener("click", event => {{
      if (!mirror.reportValidity()) event.preventDefault();
      else destination.value = mirror.value;
    }});
  }}
  function updateSelection() {{
    const count = boxes.filter(box => box.checked).length;
    selectAll.disabled = !boxes.length;
    selectAll.checked = count > 0 && count === boxes.length;
    selectAll.indeterminate = count > 0 && count < boxes.length;
    counter.textContent = count + " selected";
    bulkButtons.forEach(button => {{
      button.textContent = count ? "Add " + count + " selected " + (count === 1 ? "file" : "files") + " to workspace" : "Add selected files to workspace";
    }});
    if (detailBulk) {{
      detailBulk.hidden = count === 0 || (count === 1 && boxes.some(box => box.checked && box.value === detailBulk.dataset.current));
      if (mirror) mirror.value = destination.value;
    }}
    actions.forEach(button => button.disabled = count === 0);
  }}
  selectAll.addEventListener("change", () => {{
    boxes.forEach(box => box.checked = selectAll.checked);
    updateSelection();
  }});
  list.addEventListener("change", updateSelection);
  window.addEventListener("pageshow", updateSelection);
  updateSelection();

  const params = new URLSearchParams(window.location.search);
  params.delete("id");
  params.delete("added_workspaces");
  params.delete("sections");
  params.delete("part");
  if (params.get("q") === "") params.delete("q");
  for (const name of ["type", "review", "workspace", "processing"]) {{
    if (params.get(name) === "all") params.delete(name);
  }}
  if (params.get("recent") !== "1") params.delete("recent");
  params.sort();
  const key = "archive-list-scroll:" + params.toString();

  try {{
    const saved = sessionStorage.getItem(key);
    if (saved !== null) list.scrollTop = Number(saved);
  }} catch (error) {{
    // The archive remains usable if browser storage is unavailable.
  }}

  const current = list.querySelector(".item.selected");
  if (current && new URLSearchParams(location.search).has("id")) {{
    const bounds = list.getBoundingClientRect();
    const row = current.getBoundingClientRect();
    if (row.bottom <= bounds.top || row.top >= bounds.bottom)
      list.scrollTop += row.top - bounds.top - (list.clientHeight - row.height) / 2;
  }}

  list.addEventListener("scroll", () => {{
    try {{
      sessionStorage.setItem(key, String(list.scrollTop));
    }} catch (error) {{
      // Ignore storage failures.
    }}
  }});
}});
</script>
<script>
document.addEventListener("DOMContentLoaded", () => {{
  const inputs = Array.from(document.querySelectorAll(".lm-model-input"));
  if (!inputs.length) return;
  const builtin = {"true" if local_ai.active.provider == "builtin" else "false"};
  const refreshers = new Map();
  const controls = inputs.map(input => {{
    const wrap = document.createElement("span");
    wrap.className = "lm-model-controls";
    const select = document.createElement("select");
    select.setAttribute("aria-label", input.dataset.purpose + " model");
    let refresh = refreshers.get(input.form);
    if (!refresh) {{
      refresh = document.createElement("button");
      refresh.type = "button"; refresh.textContent = "Refresh available models";
      input.form.prepend(refresh);
      refreshers.set(input.form, refresh);
    }}
    const status = document.createElement("small");
    status.setAttribute("role", "status");
    const link = document.createElement("a");
    link.href = "/models"; link.textContent = "Model Manager"; link.hidden = !builtin;
    if (builtin) input.readOnly = true;
    else status.textContent = "Refresh available models or enter a model name manually.";
    wrap.append(select, status, link); input.parentElement.after(wrap);
    select.addEventListener("change", () => {{
      if (!builtin) {{ if (select.value) input.value = select.value; return; }}
      input.value = select.value;
      status.textContent = select.selectedOptions[0]?.dataset.default === "true" ?
        "Archive default. Loads when needed." : select.value ?
        "For this job only. Your archive defaults stay unchanged." : "Choose a model for this job.";
    }});
    return {{input,select,refresh,status}};
  }});
  async function refreshModels() {{
    controls.forEach(c => {{ c.refresh.disabled = true; c.status.textContent = "Checking available models…"; }});
    try {{
      const response = await fetch("/lm-models?installed=1", {{cache:"no-store"}});
      const payload = await response.json();
      if (!!payload.builtin !== builtin) throw Error();
      controls.forEach(c => {{
        c.select.replaceChildren(new Option(builtin ? "Choose installed model" : "Choose local model", ""));
        const previous = c.input.value;
        const choosing = c.input.hasAttribute("data-choose-model");
        if (builtin && choosing) c.select.required = true;
        if (builtin) c.input.value = "";
        const vision = c.input.dataset.purpose === "vision";
        const unavailable = [];
        let usable = 0;
        for (const model of payload.models || []) {{
          const reason = model.unavailable || (vision && model.vision === false ?
            (builtin ? "No vision projector paired" : "Provider reports no vision support") : "");
          if (reason) unavailable.push(model.id + " — " + reason);
          else usable++;
          const preferred = builtin && model.defaults.includes(c.input.dataset.purpose);
          const suffix = (preferred ? " · default" : "") + (model.loaded ? " · loaded" : "");
          const capability = model.vision === null ? "vision unknown" : model.vision ? "text + vision" : "text only";
          const item = new Option(model.id + (reason ? " — " + reason : " · " + capability) + suffix,
                                  model.id);
          item.disabled = Boolean(reason);
          item.dataset.default = String(preferred);
          c.select.append(item);
          if (builtin && !reason && (previous === model.id || (preferred && !previous && !choosing))) {{
            item.selected = true; c.input.value = model.id;
          }}
        }}
        c.select.parentElement.querySelector(".model-reasons")?.remove();
        if (unavailable.length) {{
          const details = document.createElement("details");
          details.className = "model-reasons";
          const summary = document.createElement("summary");
          summary.textContent = "Unavailable for this task (" + unavailable.length + ")";
          details.append(summary);
          for (const explanation of unavailable) {{
            const line = document.createElement("div");
            line.textContent = explanation;
            details.append(line);
          }}
          c.select.parentElement.append(details);
        }}
        if (builtin) {{
          c.input.placeholder = "No compatible model selected";
          if (c.input.value) c.select.dispatchEvent(new Event("change"));
          else c.status.textContent = usable ? "Choose a model for this job or set a default in Settings." :
            c.input.dataset.purpose === "vision" ? "For image analysis, download a vision model with its projector." :
            "Download a model from Model Manager → Recommended.";
        }} else c.status.textContent = payload.error || (usable + " available from this provider. Select or enter manually.");
      }});
    }} catch(error) {{ controls.forEach(c => {{ c.status.textContent = "Model list unavailable. Reopen this page or check Settings."; }}); }}
    finally {{ controls.forEach(c => {{ c.refresh.disabled = false; }}); }}
  }}
  if (builtin) refreshModels();
  document.querySelectorAll(".video-options").forEach(group => {{
    const cost = group.querySelector(".video-cost");
    const videos = JSON.parse(cost.dataset.workload);
    const interval = group.querySelector('input[type="number"]');
    function estimate() {{
      const seconds = interval.valueAsNumber;
      const title = cost.querySelector("strong");
      if (!Number.isFinite(seconds) || seconds < 0.1) {{
        title.textContent = "Enter an interval of at least 0.1 seconds.";
        return;
      }}
      const fresh = group.querySelector('[name="fresh"]')?.checked || group.closest("form").elements.batch_mode?.value === "fresh";
      const pending = videos.filter(([, saved]) => fresh || !saved);
      const known = pending.filter(([duration]) => duration > 0);
      const unknown = pending.length - known.length;
      const count = known.reduce((total, [duration]) => total + Math.ceil(duration / seconds), 0);
      const rate = Math.ceil(3600 / seconds).toLocaleString();
      if (!pending.length && videos.length) {{
        title.textContent = "Saved frame descriptions will be reused. No new frame analysis.";
      }} else if (!known.length) {{
        title.textContent = "Duration unknown. About " + rate + " sampled frames per hour of video.";
      }} else {{
        title.textContent = "Approximate workload: " + count.toLocaleString() +
          (count === 1 ? " sampled frame" : " sampled frames") +
          (videos.length > 1 ? " across " + known.length + (known.length === 1 ? " video" : " videos") : "") +
          (unknown ? " plus " + unknown + " with unknown duration" : "") + ".";
      }}
    }}
    interval.addEventListener("input", estimate);
    function update() {{
      estimate();
      for (const box of group.querySelectorAll('[name="video_stage"]')) {{
        const section = box.parentElement.nextElementSibling;
        section.hidden = !box.checked;
        section.querySelectorAll("input,textarea,select,button").forEach(el => el.disabled = !box.checked);
      }}
    }}
    group.addEventListener("change", update);
    update();
  }});
  refreshers.forEach(button => button.addEventListener("click", refreshModels));
  const mode = document.querySelector('[name="batch_mode"]');
  if (mode) {{
    function setMode() {{
      const custom = mode.value === "custom";
      const standardFields = document.getElementById("standard-batch");
      const promptFields = document.getElementById("custom-batch");
      standardFields.disabled = standardFields.hidden = custom;
      promptFields.disabled = promptFields.hidden = !custom;
      document.getElementById("fresh-warning").hidden = mode.value !== "fresh";
      standardFields.querySelector('input[type="number"]')?.dispatchEvent(new Event("input"));
    }}
    mode.addEventListener("change", setMode);
    window.addEventListener("pageshow", setMode);
    setMode();
  }}
}});
</script>
</body>
</html>""".encode("utf-8")

        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def model_json(self, payload, status=200):
        content = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def redirect(self, url):
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def deletion_page(self, record, folder, discard=False):
        workspace, files, notes = record
        wid = workspace["id"]
        action = "discard" if discard else "preserve"
        token = history.signature(DB, record, folder, action)
        if discard:
            options = f"""
<p class="notice"><strong>Permanently delete without saving a copy?</strong>
All workspace notes, the description and the list of linked files will be lost.
This cannot be undone in the app.</p>
<p><a href="/delete-workspace?id={wid}">Go back and preserve my notes and index</a></p>
<button type="submit">Delete permanently without a copy</button>"""
        else:
            options = f"""
<p><label><input type="checkbox" name="preserve" value="yes" checked>
<strong>Preserve workspace notes and file index</strong></label></p>
<p>Save Workspace Notes.txt and File Index.csv in a new folder under</p>
<p style="overflow-wrap:anywhere"><strong>{esc(folder)}</strong></p>
<button type="submit" formaction="/choose-history-folder">Choose another location…</button>
<p class="muted">Find the saved folder later under Workspaces → Workspace History.
If saving fails, the workspace stays intact. These files include your notes and original file paths. Choose a private folder.</p>
<hr><button type="submit" id="delete-submit">Save copy and delete workspace</button>
<script>
const preserveBox = document.querySelector('input[name=preserve]');
function updateDeleteLabel() {{
  document.getElementById('delete-submit').textContent = preserveBox.checked
    ? 'Save copy and delete workspace' : 'Review deletion without a copy…';
}}
preserveBox.addEventListener('change', updateDeleteLabel);
updateDeleteLabel();
</script>"""
        self.page(f"""<section class="panel">
<h1>Delete “{esc(workspace["title"])}”?</h1>
<p>{len(files)} linked files · {len(notes)} workspace notes</p>
<p>Original files, archive records, cards, analyses and other workspaces will remain unchanged.</p>
<form method="post" action="/delete-workspace">
<input type="hidden" name="workspace_id" value="{wid}">
<input type="hidden" name="folder" value="{esc(folder)}">
<input type="hidden" name="action" value="{action}">
<input type="hidden" name="token" value="{token}">
{options}
<a href="/workspace?id={wid}">Cancel</a>
</form></section>""")

    def history_entry(self, title, folder, timestamp):
        token = history.signature(DB, None, folder, "reveal")
        return f"""<p><strong>{esc(title)}</strong> · {esc(format_analysis_time(timestamp))}</p>
<p style="overflow-wrap:anywhere">{esc(folder)}</p>
<form method="post" action="/reveal-history">
<input type="hidden" name="folder" value="{esc(folder)}">
<input type="hidden" name="token" value="{token}">
<button type="submit">Show in Finder</button></form>"""

    def models_view(self, args, error=""):
        with connect() as db:
            locked = settings.busy(db)
        with _request_lock:
            locked = locked or PROCESSING_LOCK.snapshot()[1] or any(t.is_alive() for t in _workers)
        if args.get("setup") == ["1"]:
            self.page(model_manager.setup_page(locked, error), 409 if error else 200)
        else:
            self.page(model_manager.page(args, locked))

    def settings_view(self, message="", error="", status=200, draft=None):
        active = DB if SESSION.available(DB) else None
        if not active and DB and not error:
            error = SESSION.error or f"Database missing or replaced: {DB}. Reconnect the drive or locate the original."
        with _request_lock:
            locked = PROCESSING_LOCK.snapshot()[1] or any(thread.is_alive() for thread in _workers)
        if active:
            with connect() as db:
                locked = locked or settings.busy(db)
        self.page((diagnostics.LINK if active else "") + settings.settings_page(active, TEST_INBOX, error or SESSION.error, message, locked, draft,
                                         output=output_root() if active else None,
                                         defaults=processing_defaults() if active else None,
                                         network_panel=sharing.panel() if active else ""), status)

    def export_options(self, wid, folder=None, selected=None):
        with connect() as db:
            workspace = db.execute("SELECT id,title FROM investigation_workspaces WHERE id=?", (wid,)).fetchone()
        if not workspace:
            self.page("<h1>Workspace unavailable</h1>", 404)
            return
        if selected is None:
            selected = set(exports.OPTIONS) - {"ocr"}
        self.page(exports.options_page(workspace, folder or app_paths.archive_folder(DB, "Exports"), selected))

    def export_post(self, data):
        global _export_job
        action = data.get("action", ["preview"])[0]
        try:
            if action in ("preview", "choose"):
                wid = int(data["workspace_id"][0])
                selected = set(data.get("include", []))
                folder = data.get("folder", [""])[0]
                if action == "choose":
                    picker = subprocess.run(["osascript", "-e",
                        'POSIX path of (choose folder with prompt "Save workspace ZIP in")'],
                        capture_output=True, text=True, timeout=300)
                    if picker.returncode and "-128" not in picker.stderr:
                        raise ValueError("Folder chooser unavailable. Enter the destination path.")
                    self.export_options(wid, folder if picker.returncode else picker.stdout.removesuffix("\n"), selected)
                    return
                if not Path(folder).expanduser().is_absolute():
                    raise ValueError("Enter a full destination path.")
                candidate = exports.Export(DB, wid, selected, Path(folder))
            with _request_lock:
                job = _export_job
                if action == "preview":
                    if job and job.state in ("checking", "writing", "verifying"):
                        self.page(f"""<section class="panel jobs"><h1>Another export is in progress</h1>
<p>Finish or cancel that export before starting a new one.</p>
<a href="/workspace-export?job={job.key}">View current export</a> ·
<a href="/workspace?id={wid}">Return to workspace</a></section>""", 409)
                        return
                    job = _export_job = candidate
                    start_export(job)
                elif not job or job.database != DB or data.get("job") != [job.key]:
                    raise ValueError("This preview expired. Review the export again.")
                elif action == "create" and job.state == "review" and job.count > 1 and job.free >= job.estimate:
                    job.progress = ("Checking workspace", 0, 0)
                    job.state = "writing"
                    start_export(job)
                elif action == "cancel":
                    job.stop.set()
                    if job.state == "review":
                        job.state = "cancelled"
                elif action != "reveal" or job.state != "complete":
                    raise ValueError("This action is no longer available. Check the export status.")
            if action == "reveal":
                subprocess.run(["open", "-R", str(job.target)], check=True, timeout=10)
            self.redirect(f"/workspace-export?job={job.key}")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            self.page(f'<h1>Export unavailable</h1><p>{esc(error)}</p><a href="/workspaces">Workspaces</a>', 409)

    def reconnect_original(self, data):
        fid = int(data["file_id"][0])
        back = f"/?id={fid}"
        confirm = self.path == "/reconnect-original"
        try:
            if not confirm and data.get("choose") == ["1"]:
                pick = subprocess.run(["osascript", "-e",
                    'POSIX path of (choose file with prompt "Locate the missing original")'],
                    capture_output=True, text=True, timeout=300)
                if pick.returncode:
                    if "-128" in pick.stderr:
                        self.redirect(back)
                        return
                    raise ValueError("File chooser unavailable. Return to the item and enter the full path.")
                candidate = pick.stdout.removesuffix("\n")
            else:
                candidate = data.get("path", [""])[0]
            token = data.get("confirmation", [""])[0] if confirm else None
            with connect() as db:
                record, target, signature = archive_items.reconnect(db, DB, fid, candidate, token)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as error:
            self.page(f"""<section class="panel"><h1>Could not reconnect original</h1>
<p role="alert">{esc(error)}</p><p>The archive location was left unchanged.</p>
<a href="{back}">Return to item and try again</a></section>""", 409)
            return
        if confirm:
            self.redirect(back)
            return
        self.page(f"""<section class="panel" style="overflow-wrap:anywhere">
<h1>Reconnect {esc(record["filename"])}?</h1>
<p><strong>Verified match</strong> · File size and SHA-256 match the registered original.</p>
<p><strong>Active database</strong><br>{esc(DB)}</p>
<p><strong>Previous location</strong><br>{esc(record["path"])}</p>
<p><strong>New location</strong><br>{esc(target)}</p>
<p>Only the registered location and filename will change. Cards, analyses, review status and
workspace links stay with this item. No files will be moved or copied.</p>
<form method="post" action="/reconnect-original">
<input type="hidden" name="file_id" value="{fid}">
<input type="hidden" name="path" value="{esc(target)}">
<input type="hidden" name="confirmation" value="{signature}">
<button type="submit">Update registered location</button> <a href="{back}">Cancel</a>
</form></section>""")

    def settings_post(self, data):
        global DB, TEST_INBOX
        if self.path == "/settings/media":
            authority = f"{HOST}:{self.server.server_port}"
            if (self.headers.get("Host") != authority or
                    self.headers.get("Origin") != "http://" + authority):
                self.send_error(403)
                return
            if data.get("media") == ["clear"]:
                media_support.select(None)
            elif data.get("media") == ["choose"]:
                # Only the local macOS picker may supply an executable path.
                result = subprocess.run(["/usr/bin/osascript", "-e",
                    'POSIX path of (choose file with prompt "Choose a trusted ffmpeg executable. Both ffmpeg and ffprobe beside it will run now.")'],
                    capture_output=True, text=True, timeout=300)
                if not result.returncode:
                    media_support.select(Path(result.stdout.removesuffix("\n")))
                elif "-128" not in result.stderr:
                    raise ValueError("macOS could not open the FFmpeg chooser.")
            else:
                raise ValueError("Choose or remove an FFmpeg installation.")
            self.redirect("/settings#storage")
            return
        if self.path == "/settings/network":
            authority = f"{HOST}:{self.server.server_port}"
            if (self.headers.get("Host") != authority or
                    self.headers.get("Origin") != "http://" + authority):
                self.send_error(403)
                return
            if data.get("sharing") == ["on"] and SESSION.available(DB):
                sharing.start(self.server.server_port, SESSION.token.encode())
            elif data.get("sharing") == ["off"]:
                sharing.stop()
            else:
                raise ValueError("Select an archive first.")
            self.redirect("/settings#network")
            return
        if self.path == "/settings/pick":
            kind = "file" if data["kind"][0] == "file" else "folder"
            result = subprocess.run(["osascript", "-e", f'POSIX path of (choose {kind} with prompt "Choose archive {kind}")'],
                                    capture_output=True, text=True, timeout=300)
            if result.returncode and "-128" not in result.stderr:
                raise ValueError("Folder or file chooser unavailable.")
            content = result.stdout.rstrip("\n").encode() if not result.returncode else b""
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if self.path == "/settings/preview":
            folder = data.get("folder", [""])[0]
            name = data.get("name", [""])[0]
            requested = data.get("inbox", [str(settings.DEFAULT_INBOX)])[0]
            try:
                target = settings.destination(folder, name)
                inbox = settings.new_inbox(requested)
            except (OSError, ValueError, RuntimeError) as error:
                self.settings_view(status=409, draft=(folder, name, requested, str(error)))
                return
            self.page(f"""<section class="panel"><h1>Create and open {esc(target.name)}?</h1>
<p>A new empty archive will be initialized at</p>
<p style="overflow-wrap:anywhere"><strong>{esc(target)}</strong></p>
<p>Default Inbox<br><strong style="overflow-wrap:anywhere">{esc(inbox)}</strong></p>
<p>Existing databases and original files will remain unchanged. This archive will become active for all tabs.</p>
<form method="post" action="/settings/create">
<input type="hidden" name="name" value="{esc(target.name)}">
<input type="hidden" name="folder" value="{esc(target.parent)}">
<input type="hidden" name="inbox" value="{esc(inbox)}">
<button type="submit">Create and open archive</button> <a href="/settings#archives">Cancel</a></form></section>""")
            return
        if self.path == "/settings/defaults":
            if not SESSION.available(DB):
                raise ValueError("Open an archive first.")
            reset = data.get("reset_defaults") == ["1"]
            values = {k: v[0] for k, v in data.items()}
            selection = None
            if local_ai.active.provider == "builtin":
                keys = ("", "") if reset else model_manager.Catalog().validate(values)
                selection = replace(local_ai.active, defaults=keys)
                # Model identities live with the built-in connection, separately from tuning.
                values.update(text="auto", vision="auto")
            settings.save_defaults(DB, None if reset else values, selection=selection)
            if selection is not None:
                local_ai.active = selection
            self.settings_view(message="Built-in defaults restored." if reset else "Processing defaults saved.")
            return
        if self.path == "/settings/inbox":
            if not SESSION.available(DB):
                raise ValueError("Open an archive first.")
            TEST_INBOX = settings.remember(DB, validated_folder(data["folder"][0]))
            self.redirect("/settings#inbox")
            return
        setup = data.get("setup") == ["1"]
        destination = "/models" if data.get("manager") == ["1"] else "/settings#local-ai"
        if setup:
            destination = "/models?setup=1"
        if self.path == "/settings/ai-cancel":
            if data.get("transfer") != [model_download.current.token]:
                raise ValueError("This download has changed. Refresh Model Manager.")
            model_download.current.cancel.set()
            self.redirect(destination)
            return
        if self.path not in ("/settings/ai-verify", "/settings/ai-select", "/settings/ai-hub", "/settings/ai-trash", "/settings/ai-download", "/settings/ai-start", "/settings/ai-stop", "/settings/open", "/settings/create", "/settings/documents", "/settings/backup", "/settings/ai"):
            raise ValueError("Unknown archive action.")
        if PROCESSING_LOCK.snapshot()[1] or any(thread.is_alive() for thread in _workers):
            raise ValueError("Wait for processing, exports and model downloads to finish before changing servers or archives.")
        if SESSION.available(DB):
            with connect() as db:
                if settings.busy(db):
                    raise ValueError("Wait for queued and running jobs to finish.")
        if self.path.startswith("/settings/ai") and not SESSION.available(DB):
            raise ValueError("Open an archive first.")
        if self.path == "/settings/ai-verify":
            self.page(model_manager.verification_page(data.get("key", [""])[0],
                      window=context_window.override(processing_defaults())))
            return
        if self.path == "/settings/ai-select":
            window = context_window.override(processing_defaults())
            if setup:
                server = model_manager.connection_for(data["key"][0])
                try:
                    checks = model_download.verify_files(server, fresh=True)
                    reply = local_ai.test_builtin(server, window=window)
                except (OSError, ValueError, subprocess.SubprocessError):
                    if managed_engine.engine.server == server:
                        managed_engine.engine.stop()
                    raise
            else:
                server = model_manager.load_choice(data["key"][0], window=window)
            server = model_manager.select_for_archive(server)
            if server != local_ai.active or server.defaults != local_ai.active.defaults:
                try:
                    settings.save_connection(DB, server)
                except Exception:
                    managed_engine.engine.stop()
                    raise
                local_ai.active = server
                SESSION.activate(DB)
            if setup:
                self.page(model_manager.setup_success(server, reply, checks))
            elif data.get("inline") == ["1"]:
                self.model_json({"token": SESSION.token})
            else:
                self.redirect("/models")
            return
        if self.path == "/settings/ai-trash":
            model_manager.trash(data.get("package", [""])[0])
            self.redirect("/models")
            return
        if self.path in ("/settings/ai-hub", "/settings/ai-download"):
            if not managed_engine.available():
                raise ValueError("Built-in inference is unavailable on this installation.")
            hub = self.path == "/settings/ai-hub"
            transfer = hf_models.resolve(data) if hub else model_download.Transfer(data.get("package", ["vision"])[0])
            transfer.status = "running"
            thread = threading.Thread(target=transfer.run, daemon=True)
            thread.start()
            model_download.current = transfer
            _workers.add(thread)
            self.redirect(destination if setup else ("/models?tab=browse" if hub else "/models?tab=recommended"))
            return
        if self.path in ("/settings/ai-start", "/settings/ai-stop"):
            if local_ai.active.provider != "builtin":
                raise ValueError("Save the built-in connection first.")
            if self.path.endswith("-start"):
                chosen = model_manager.connection_for(data["key"][0]) if "key" in data else local_ai.active
                managed_engine.engine.start(chosen, local_ai.open_request, window=context_window.override(processing_defaults()))
            else:
                managed_engine.engine.stop()
            self.redirect(destination)
            return
        if self.path == "/settings/ai":
            port = data.get("port", [""])[0]
            if not port.isascii() or not port.isdigit() or len(port) > 5:
                raise ValueError("Enter a valid local port.")
            provider = data.get("provider", [""])[0]
            model = projector = ""
            if provider == "builtin":
                if not managed_engine.available():
                    raise ValueError("Built-in inference is unavailable on this installation.")
                model = managed_engine.checked_file(data.get("model", [""])[0].strip())
                project = data.get("projector", [""])[0].strip()
                if project:
                    projector = managed_engine.checked_file(project, projector=True)
                    if model == projector:
                        raise ValueError("Choose a separate vision projector file.")
            server = local_ai.Connection(provider, int(port), model, projector)
            if provider == "builtin":
                server = model_manager.select_for_archive(server)
            settings.save_connection(DB, server)
            if server != local_ai.active:
                managed_engine.engine.stop()
            local_ai.active = server
            SESSION.activate(DB)
            self.redirect(destination)
            return
        if self.path == "/settings/documents":
            if not SESSION.available(DB):
                raise ValueError("Open an archive before enabling document support.")
            backup = settings.enable_documents(DB)
            SESSION.activate(DB)
            self.settings_view(message=f"Document support enabled. Verified backup saved at {backup}")
            return
        if self.path == "/settings/backup":
            if not SESSION.available(DB):
                raise ValueError("Open an archive before creating a backup.")
            folder = settings.location(data["folder"][0])
            if folder == app_paths.archive_folder(DB, "Backups"):
                folder.mkdir(mode=0o700, exist_ok=True)
            if not folder.is_dir():
                raise ValueError("Choose an existing backup folder.")
            stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
            target = settings.destination(str(folder), f"{DB.stem} backup {stamp}")
            settings.write_archive(target, DB)
            self.settings_view(message=f"Backup verified and saved at {target}")
            return
        preferences = settings.read_preferences()
        first_archive = not preferences["recent"] and not SESSION.available(DB)
        new_inbox = None
        if self.path == "/settings/create":
            target = settings.destination(data["folder"][0], data["name"][0])
            new_inbox = settings.new_inbox(data.get("inbox", [str(settings.DEFAULT_INBOX)])[0])
            if new_inbox == settings.DEFAULT_INBOX.resolve():
                new_inbox.mkdir(parents=True, exist_ok=True)
            settings.write_archive(target)
        else:
            target = settings.location(data["path"][0])
            settings.validate(target)
        guided = (first_archive and managed_engine.available()
                  and str(target) not in preferences.get("local_ai", {}))
        if guided or (new_inbox and managed_engine.available()):
            selected_server = local_ai.Connection("builtin", 18080, defaults=("", ""))
            settings.save_connection(target, selected_server)
        else:
            selected_server = settings.connection(target)
        inbox = settings.remember(target, new_inbox)
        managed_engine.engine.stop()
        local_ai.active = selected_server
        sharing.stop()
        SESSION.activate(target)
        DB, TEST_INBOX = target, inbox
        PROCESSING_LOCK.prioritize([])
        PROCESSING_LOCK.resume()
        self.redirect("/models?setup=1" if guided else "/settings")

    def do_GET(self):
        with request_slot() as allowed:
            if not allowed:
                self.send_error(503, "Archive closing")
                return
            try:
                resource = urlparse(self.path).path
                documents = {
                    "/license": ("LICENSE", "text/plain"),
                    "/help": ("docs/FART_User_Guide.html", "text/html"),
                    "/notices": ("docs/Third-party-notices.html", "text/html"),
                }
                if resource in documents:
                    filename, mime = documents[resource]
                    path = ROOT / filename
                    if resource == "/notices" and not path.is_file():
                        self.page("<h1>Third-party notices unavailable in this build</h1>", 404)
                        return
                    content = path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", f"{mime}; charset=utf-8")
                    if resource == "/notices":
                        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                if SESSION and (urlparse(self.path).path == "/settings" or not SESSION.available(DB)):
                    self.settings_view()
                    return
                self.serve_get()
            except (OSError, sqlite3.Error) as error:
                self.page(f'<h1>Archive unavailable</h1><p>{esc(error)}</p><a href="/settings">Settings</a>', 409)

    def do_POST(self):
        exclusive = self.path.startswith("/settings/ai") or self.path in (
            "/settings/open", "/settings/create", "/settings/documents",
            "/settings/backup", "/settings/inbox", "/settings/defaults", "/settings/network", "/settings/media")
        with request_slot(exclusive) as allowed:
            if not allowed:
                self.page('<h1>Archive in use</h1><p>Wait for other requests to finish, then retry.</p><a href="/settings">Settings</a>', 409)
                return
            if self.path.startswith(("/process-", "/reanalyze-")) or self.path in (
                    "/batch-start", "/custom-extraction", "/cancel-queued", "/move-to-top"):
                with _submission_lock:
                    self.serve_post()
            else:
                self.serve_post()

    def serve_get(self):
        url = urlparse(self.path)
        args = parse_qs(url.query)

        if url.path in ("/frame-gallery", "/frame-image", "/frame-video"):
            try:
                with connect() as db:
                    if url.path == "/frame-gallery":
                        self.page(frame_gallery.gallery(db, DB, int(args["output"][0])))
                    else:
                        frame_gallery.serve(self, db, DB, url.path, args)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Seeking cancels an outstanding range request.
            except (KeyError, ValueError, OverflowError, OSError) as error:
                self.page(f"<h1>Frames unavailable</h1><p>{esc(error)}</p>", 404)
            return

        if url.path == "/pdf-pages":
            try:
                fid = int(args.get("file_id", [""])[0])
                vision = local_ai.active.provider != "builtin" or bool(model_manager.Catalog().eligible("vision"))
                with connect() as db:
                    self.page(pdf_fallback.review(db, fid, processing_defaults()["vision"],
                                                  vision, shutil.which("tesseract")))
            except (ValueError, RuntimeError) as error:
                self.page(f"<h1>Cannot review PDF</h1><p>{esc(error)}</p>", 400)
            return

        if url.path == "/diagnostics":
            with connect() as db:
                self.page(diagnostics.preview(db, processing_defaults(), local_ai.active.record()))
            return

        if url.path == "/models":
            self.models_view(args)
            return

        if url.path == "/storage":
            with connect() as db:
                paths = {r[0] for r in db.execute("""SELECT DISTINCT f.path FROM derivatives d
                    JOIN files f ON f.id=d.derivative_file_id WHERE d.kind='ocr_pdf'""")}
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ocr_jobs'").fetchone():
                    paths.update(r[0] for r in db.execute("SELECT derivative_path FROM ocr_jobs WHERE derivative_path IS NOT NULL"))
            self.page(archive_storage.storage_page(DB, output_root(), paths))
            return

        if url.path == "/":
            recent = args.get("recent", [""])[0] == "1"
            query = args.get("q", [""])[0].strip()
            file_type = args.get("type", ["all"])[0]
            no_sections = args.get("no_sections") == ["1"]
            processing = args.get("processing", ["all"])[0]
            if processing not in ("processed", "unprocessed"):
                processing = "all"
            review = args.get("review", ["all"])[0]
            workspace_filter = args.get("workspace", ["all"])[0]

            if file_type not in {"all", "pdf", "image", "video", "audio", "document"}:
                file_type = "all"
            if review not in {"all", "preliminary", "needs_further_review",
                              "reviewed", "no_card"}:
                review = "all"
            if workspace_filter != "all":
                try:
                    workspace_filter = str(int(workspace_filter))
                except ValueError:
                    workspace_filter = "all"

            try:
                selected_id = int(args.get("id", ["0"])[0])
            except ValueError:
                selected_id = 0

            with connect() as db:
                archive_items.prepare_views(db)
                items = archive_items.search(db, query, file_type, review, workspace_filter, recent, processing, no_sections)
                selected = None
                if selected_id:
                    selected_id, = archive_items.original_ids(db, [selected_id])
                    if (processing == "all" and not no_sections) or any(row["id"] == selected_id for row in items):
                        selected = db.execute("SELECT * FROM archive_items WHERE id=?", (selected_id,)).fetchone()
                if not selected and items:
                    selected = db.execute("SELECT * FROM archive_items WHERE id=?", (items[0]["id"],)).fetchone()

                derivative_card = None
                ocr_cards = []
                if selected and selected["media_type"] == "pdf":
                    ocr_cards = db.execute(
                        """SELECT d.derivative_file_id, c.editable_card,
                                  c.review_status, c.generated_utc AS card_generated_utc,
                                  c.model_id AS card_model_id, f.path AS derivative_path
                           FROM derivatives d
                           JOIN files f ON f.id=d.derivative_file_id
                           LEFT JOIN cards c ON c.file_id=d.derivative_file_id
                           WHERE d.source_file_id=? AND d.kind='ocr_pdf'
                           ORDER BY d.id DESC""",
                        (selected["id"],),
                    ).fetchall()
                    derivative_card = next((row for row in ocr_cards if row["editable_card"] is not None), None)

                section_history = checkpoints.history(db, selected["id"]) if selected else []
                saved_analyses = []
                active_run = None
                if selected:
                    active_run = db.execute("""SELECT status FROM processing_runs
                                             WHERE (file_id=?1 OR file_id IN (SELECT derivative_file_id
                                                 FROM derivatives WHERE source_file_id=?1 AND kind='ocr_pdf'))
                                             AND status IN ('queued','running')
                                             ORDER BY status DESC LIMIT 1""", (selected["id"],)).fetchone()
                    saved_analyses = db.execute(
                        """SELECT id, file_id, analysis_kind, model_id, created_utc, response_text, prompt,
                                  (SELECT json_extract(settings_json,'$.document_mode') FROM processing_runs
                                   WHERE id=analysis_outputs.processing_run_id) AS document_mode
                           FROM analysis_outputs WHERE file_id=?1 OR file_id IN (
                               SELECT derivative_file_id FROM derivatives WHERE source_file_id=?1 AND kind='ocr_pdf')
                           ORDER BY id DESC""",
                        (selected["id"],),
                    ).fetchall()
                pdf_originals = []
                if selected and selected["media_type"] == "pdf":
                    pdf_originals = db.execute(
                        """SELECT c.file_id, c.model_id, c.generated_utc,
                               EXISTS(SELECT 1 FROM analysis_pdf_card_edits e
                                      WHERE e.source_file_id=c.file_id AND e.card_file_id=c.file_id) AS copy_edit
                           FROM cards c WHERE c.original_ai_card IS NOT NULL
                           AND length(trim(c.original_ai_card)) > 0
                           AND (c.file_id=? OR c.file_id IN (
                               SELECT derivative_file_id FROM derivatives
                               WHERE source_file_id=? AND kind='ocr_pdf'))""",
                        (selected["id"], selected["id"]),
                    ).fetchall()

                prefs = processing_defaults()
                pdf_empty = selected and selected["media_type"] == "pdf" and pdf_fallback.known_empty(db, selected["id"])
                pdf_has_previous = bool(selected and selected["media_type"] == "pdf" and pdf_has_saved_work(db, selected["id"]))

                memberships = []
                if selected:
                    memberships = db.execute(
                        """SELECT w.id, w.title, wf.added_utc
                           FROM item_workspaces wf
                           JOIN investigation_workspaces w ON w.id=wf.workspace_id
                           WHERE wf.file_id=? ORDER BY w.title""",
                        (selected["id"],),
                    ).fetchall()

                workspaces = db.execute(
                    """SELECT id, title FROM investigation_workspaces
                       WHERE status='active' ORDER BY title"""
                ).fetchall()

                matching_workspaces = db.execute(
                    """SELECT w.id, w.title, w.status, count(n.id) AS matches
                       FROM investigation_workspaces w LEFT JOIN workspace_notes n
                         ON n.workspace_id=w.id AND n.note LIKE ?1
                       GROUP BY w.id HAVING w.title LIKE ?1 OR w.description LIKE ?1 OR count(n.id)>0
                       ORDER BY w.title COLLATE NOCASE""",
                    (f"%{query}%",),
                ).fetchall() if query else []

            workspace_results = ""
            if matching_workspaces:
                workspace_links = "".join(
                    f'<li><a href="/workspace?id={w["id"]}">'
                    f'{esc(w["title"])}</a>'
                    + (' (closed)' if w["status"] == "archived" else '')
                    + (f' · <a href="/workspace?id={w["id"]}&amp;q={quote_plus(query)}#notes">'
                       f'{w["matches"]} matching note(s)</a>' if w["matches"] else '') + '</li>'
                    for w in matching_workspaces
                )
                workspace_results = (
                    '<section class="panel"><h2>Matching workspaces</h2>'
                    f'<ul>{workspace_links}</ul></section><br>'
                )

            def option(value, label, selected):
                chosen = ' selected' if value == selected else ''
                return f'<option value="{esc(value)}"{chosen}>{esc(label)}</option>'

            type_options = "".join(
                option(value, label, file_type)
                for value, label in [
                    ("all", "All file types"),
                    ("pdf", "PDFs"),
                    ("document", "Text and Word documents"),
                    ("image", "Images"),
                    ("video", "Videos"),
                    ("audio", "Audio"),
                ]
            )

            processing_options = "".join(option(value, label, processing) for value, label in (
                ("all", "All processing statuses"), ("processed", "Processed"), ("unprocessed", "Unprocessed")))
            review_options = "".join(
                option(value, label, review)
                for value, label in [
                    ("all", "All review statuses"),
                    ("preliminary", "Preliminary"),
                    ("needs_further_review", "Needs further review"),
                    ("reviewed", "Reviewed"),
                    ("no_card", "No card"),
                ]
            )

            workspace_options = option("all", "All workspaces", workspace_filter)
            workspace_options += "".join(
                option(str(w["id"]), w["title"], workspace_filter)
                for w in workspaces
            )

            filters = dict(q=query, type=file_type, review=review,
                           workspace=workspace_filter, processing=processing)
            if no_sections:
                filters["no_sections"] = "1"
            section_input = '<input type="hidden" name="no_sections" value="1">' if no_sections else ""
            if recent:
                filters["recent"] = "1"
            archive_links = []
            for item in items:
                params = urlencode({"id": item["id"], **filters})
                active = " selected" if selected and item["id"] == selected["id"] else ""
                current = ' aria-current="true"' if active else ''
                match = ""
                if item["section_job"]:
                    part = item["section_part"]
                    label = f"Section summary {part}" if part > 0 else "Intermediate synthesis"
                    target = archive_url(item["id"], dict(filters, sections=item["section_job"], part=part))
                    match = (f'<br><a href="{esc(target)}#section-{part}">'
                             f'<strong>Matched {label.lower()}</strong></a>')
                archive_links.append(
                    f'<div class="item{active}">'
                    f'<input type="checkbox" name="file_id" value="{item["id"]}" '
                    f'aria-label="Select {esc(item["filename"])}">'
                    f'<div style="min-width:0"><a href="/?{esc(params)}"{current}>'
                    f'<strong>{esc(item["filename"])}</strong>'
                    f'<span class="muted">{esc(item["media_type"])} · '
                    f'{esc(REVIEW_LABELS.get(item["review_status"], item["review_status"]))}'
                    f'{("<br>Added " + esc(format_analysis_time(item["registered_utc"]))) if recent else ""}</span></a>{match}</div></div>'
                )

            destination_options = '<option value="">Choose workspace</option>' + "".join(
                f'<option value="{w["id"]}">{esc(w["title"])}</option>' for w in workspaces)
            if not selected:
                detail = "<p>No matching items. Try clearing the filters or registering files in the Inbox.</p>"
            else:
                workspace_labels = "".join(
                    f'<a class="pill" href="/workspace?id={w["id"]}" style="text-decoration:underline">{esc(w["title"])}</a>'
                    for w in memberships
                ) or '<span class="muted">No workspaces yet.</span>'

                member_ids = {w["id"] for w in memberships}
                available_count = sum(1 for w in workspaces if w["id"] not in member_ids)
                workspace_checks = "".join(
                    (f'<label class="workspace-choice"><input type="checkbox" name="workspace_id" '
                     f'value="{w["id"]}"' + (' checked disabled' if w["id"] in member_ids else '') +
                     f'> {esc(w["title"])}' + (' <span class="muted">(already added)</span>' if w["id"] in member_ids else '') + '</label>')
                    for w in workspaces
                ) or '<p class="muted">No active workspaces.</p>'
                submit_button = ('<button type="submit">Add to selected</button>' if available_count else
                                 '<p class="muted">No additional active workspaces available. <a href="/workspaces">Create a workspace</a>.</p>')
                added_text = args.get("added_workspaces", [""])[0]
                added_notice = (f'<p class="muted" role="status">Added to {esc(added_text)} workspace(s).</p>'
                                if added_text.isdigit() and int(added_text) <= 500 else '')
                add_form = f"""
<div id="detail-bulk" data-current="{selected["id"]}" hidden>
<select aria-label="Workspace for checked files" required>{destination_options}</select>
<button type="submit" form="archive-selection-form" class="add-selection">Add selected files to workspace</button>
</div>
<button type="button" aria-haspopup="dialog" aria-controls="workspace-picker" onclick="const picker = document.getElementById('workspace-picker');
if (typeof picker.showModal === 'function') picker.showModal();
else {{ picker.classList.add('inline-picker'); picker.setAttribute('open', ''); picker.focus(); }}">Add this file to workspace</button>
{added_notice}
<dialog id="workspace-picker" tabindex="-1" aria-labelledby="workspace-picker-title">
<h2 id="workspace-picker-title">Add to workspaces</h2>
<p>Select one or more active workspaces for {esc(selected["filename"])}.</p>
<form method="post" action="/add-to-workspaces" onsubmit="if (!this.querySelector('input[name=workspace_id]:checked:not(:disabled)')) {{ document.getElementById('workspace-choice-error').hidden = false; return false; }}">
<input type="hidden" name="file_id" value="{selected["id"]}">
<input type="hidden" name="q" value="{esc(query)}"><input type="hidden" name="type" value="{esc(file_type)}">
{section_input}<input type="hidden" name="processing" value="{processing}"><input type="hidden" name="review" value="{esc(review)}"><input type="hidden" name="workspace_filter" value="{esc(workspace_filter)}">
<input type="hidden" name="recent" value="{1 if recent else 0}">
<div class="workspace-choices">{workspace_checks}</div>
<p id="workspace-choice-error" class="muted" hidden>Select at least one new workspace.</p>
<div class="workspace-dialog-actions">{submit_button}
<button type="button" onclick="const picker = document.getElementById('workspace-picker');
if (typeof picker.close === 'function') picker.close();
else {{ picker.removeAttribute('open'); document.querySelector('[aria-controls=workspace-picker]').focus(); }}">Cancel</button></div>
</form></dialog>
"""

                document_actions = ""
                original_labels = {
                    "pdf": "PDF",
                    "document": "document",
                    "image": "image",
                    "video": "video",
                    "audio": "audio",
                }
                if (selected["media_type"] in original_labels
                        and not selected["path"].startswith("sample://")):
                    original_label = original_labels[selected["media_type"]]
                    original_available = Path(selected["path"]).is_file()
                    original_control = (f'<button type="submit">Open original {esc(original_label)}</button>'
                                        if original_available else
                                        '<button type="button" disabled>Original unavailable</button>')
                    if original_available and selected["media_type"] == "document" and Path(selected["path"]).suffix.lower() in (".md", ".markdown", ".txt"):
                        original_control = '<button name="preview" value="1" formtarget="_blank">View text ↗</button>' + original_control
                    if original_available:
                        original_control += '<button type="submit" name="reveal" value="yes">Show in Finder</button>'
                    unavailable_note = "" if original_available else locate_form(selected["id"], selected["path"])
                    document_actions = f"""
<div class="document-actions">
<form class="original-actions" method="post" action="/open-document">
<input type="hidden" name="file_id" value="{selected["id"]}">
<input type="hidden" name="q" value="{esc(query)}">
<input type="hidden" name="type" value="{esc(file_type)}">
{section_input}<input type="hidden" name="processing" value="{processing}"><input type="hidden" name="review" value="{esc(review)}">
<input type="hidden" name="workspace" value="{esc(workspace_filter)}">
<input type="hidden" name="recent" value="{1 if recent else 0}">
<input type="hidden" name="version" value="original">
{original_control}
</form>
"""
                    if ocr_cards:
                        document_actions += f"""
<form method="post" action="/open-document">
<input type="hidden" name="file_id" value="{selected["id"]}">
<input type="hidden" name="q" value="{esc(query)}">
<input type="hidden" name="type" value="{esc(file_type)}">
{section_input}<input type="hidden" name="processing" value="{processing}"><input type="hidden" name="review" value="{esc(review)}">
<input type="hidden" name="workspace" value="{esc(workspace_filter)}">
<input type="hidden" name="recent" value="{1 if recent else 0}">
<input type="hidden" name="version" value="ocr">
<button type="submit">Open OCR copy</button>
</form>
"""
                    document_actions += "</div>" + unavailable_note
                    if ocr_cards:
                        document_actions += (
                            '<p class="ocr-warning">'
                            'OCR copy — text may contain errors.</p>'
                        )

                pdf_controls = ""
                if selected["media_type"] == "document" and not selected["path"].startswith("sample://"):
                    prior_document = selected["editable_card"] is not None or any(
                        row["analysis_kind"] == "document_analysis" for row in saved_analyses)
                    pdf_controls = f"""<hr><h2>Document analysis</h2>
<p>Read the document body. The first analysis creates an index card. Later results are saved separately.</p>
<form method="post" action="/process-document">
{document_analysis.controls(prefs, pdf=False)}
<input type="hidden" name="file_id" value="{selected["id"]}">
<label>Text model <input class="lm-model-input" data-purpose="text" name="model" value="{esc(prefs['text'])}" required></label>
<button type="submit"{" disabled" if not original_available or active_run else ""}>{"Reanalyze document" if prior_document else "Analyze document"}</button>
</form>"""
                if selected["media_type"] == "pdf" and not selected["path"].startswith("sample://"):
                    pdf_explanation = (
                        "A previous card or analysis exists. A new result will appear under Saved analyses; the working card and review status will stay unchanged."
                        if pdf_has_previous else
                        "The first analysis will create a working card."
                    )
                    pdf_controls = f"""
<hr><h2>PDF analysis</h2>
<p><a href="/pdf-pages?file_id={selected['id']}">Review PDF pages for poor OCR</a></p>
<p class="muted">{esc(pdf_explanation)}</p>
<form method="post" action="/process-pdf"
      onsubmit="document.getElementById('pdf-progress').hidden=false; document.getElementById('pdf-analyze').disabled=true">
<input type="hidden" name="file_id" value="{selected["id"]}">
<label>Text model <input class="lm-model-input" data-purpose="text" name="pdf_model_single" value="{esc(prefs['text'])}" required></label>
{document_analysis.controls(prefs, documents=False)}
{pdf_fallback.controls(prefs['vision'], pdf_empty)}
<button id="pdf-analyze" type="submit"{" disabled" if not original_available else ""}>{"Reanalyze PDF" if pdf_has_previous else "Analyze PDF"}</button>
</form>
<div id="pdf-progress" hidden role="status" aria-live="polite">
<p>Starting PDF analysis…</p><progress aria-label="Starting PDF analysis"></progress></div>
<p class="muted">Uses the local model and OCR when needed.</p>
"""

                displayed_card = selected["editable_card"]
                card_origin = "Original document"
                card_generated = selected["card_generated_utc"]
                card_model = selected["card_model_id"]
                card_id = selected["id"]
                if displayed_card is None and derivative_card:
                    displayed_card = derivative_card["editable_card"]
                    card_origin = "OCR copy"
                    card_id = derivative_card["derivative_file_id"]
                    card_generated = derivative_card["card_generated_utc"]
                    card_model = derivative_card["card_model_id"]

                status_options = "".join(
                    option(value, label, selected["review_status"])
                    for value, label in REVIEW_LABELS.items()
                )
                if card_generated or card_model:
                    details = []
                    if card_generated:
                        details.append("Analysis saved: " + format_analysis_time(card_generated))
                    if card_model:
                        details.append("Model: " + card_model)
                    analysis_status = " · ".join(details)
                elif saved_analyses or pdf_originals:
                    analysis_status = "See Saved analyses for results and model details."
                elif active_run:
                    analysis_status = "Processing in progress" if active_run["status"] == "running" else "Queued for processing"
                else:
                    analysis_status = "Not yet analyzed"
                card_analysis_info = f'<p class="muted">{esc(analysis_status)}</p>'

                edit_card_control = ""
                if displayed_card is not None:
                    edit_card_control = f"""
<div class="card-actions">
<form method="get" action="/edit-card">
{filter_inputs(filters)}
<input type="hidden" name="source_id" value="{selected["id"]}">
<input type="hidden" name="card_id" value="{card_id}">
<button type="submit">Edit card</button>
</form>
<a href="/card-export?source_id={selected["id"]}&amp;card_id={card_id}">Download card TXT</a>
</div>
"""

                for copy in ocr_cards:
                    copy_id = copy["derivative_file_id"]
                    if copy_id != card_id and copy["editable_card"] is not None:
                        params = f'source_id={selected["id"]}&amp;card_id={copy_id}'
                        edit_card_control += f"""
<details><summary>OCR working card · {esc(Path(copy["derivative_path"]).name)}</summary>
<div class="card-preview">{render_card(copy["editable_card"])}</div>
<a href="/edit-card?{params}&amp;{esc(urlencode(filters))}">Edit OCR card</a> · <a href="/card-export?{params}">Download OCR card TXT</a>
</details>"""

                image_controls = ""
                if (selected["media_type"] == "image"
                        and not selected["path"].startswith("sample://")):
                    with connect() as db:
                        image_result = db.execute(
                            """SELECT id, response_text, model_id, created_utc FROM analysis_outputs
                               WHERE file_id=? AND analysis_kind='image_analysis'
                               ORDER BY id DESC LIMIT 1""",
                            (selected["id"],),
                        ).fetchone()
                        image_active = db.execute(
                            """SELECT id, status FROM processing_runs
                               WHERE file_id=? AND job_type IN ('image_interface','image_reanalysis')
                                 AND status IN ('queued', 'running')
                               ORDER BY id DESC LIMIT 1""",
                            (selected["id"],),
                        ).fetchone()

                    if image_result:
                        image_controls = f"""
<hr><h2>Image analysis</h2>
<p class="muted">Requires correction · Model: {esc(image_result["model_id"] or "Not recorded")} · Analysis saved: {esc(format_analysis_time(image_result["created_utc"]))}</p>
<details><summary>View original AI analysis</summary>
<div class="card-preview">{render_card(image_result["response_text"])}</div>
</details>
<p><a href="/saved-analysis?file_id={selected["id"]}&amp;output_id={image_result["id"]}">Edit or download this analysis</a></p>
<p class="muted">A new analysis is saved separately; your working card and status stay unchanged.</p>
<form method="post" action="/reanalyze-image">
<input type="hidden" name="file_id" value="{selected["id"]}">
<label>Vision model <input class="lm-model-input" data-purpose="vision" name="model" value="{esc(prefs['vision'])}" required></label>
<button type="submit"{" disabled" if not original_available or image_active else ""}>Run new image analysis</button>
</form>
{(f'<p>Image job {image_active["id"]}: {esc(image_active["status"])}. <a href="/processing">View processing</a></p>' if image_active else '')}
"""
                    elif image_active:
                        image_controls = f"""
<hr><h2>Image processing</h2>
<p>Job {image_active["id"]}: {esc(image_active["status"])}.
<a href="/processing">View processing</a></p>
"""
                    else:
                        image_controls = f"""
<hr><h2>Image processing</h2>
<form method="post" action="/process-image">
<input type="hidden" name="file_id" value="{selected["id"]}">
<label>Vision model <input class="lm-model-input" data-purpose="vision" name="model" value="{esc(prefs['vision'])}" required></label>
<button type="submit"{" disabled" if not original_available else ""}>Process image</button>
</form>
<p class="muted">Uses your local model server. Analysis requires correction.</p>
"""

                video_controls = ""
                if (selected["media_type"] == "video"
                        and not selected["path"].startswith("sample://")):
                    with connect() as db:
                        video_workload = video_options.workloads(db, [selected["id"]])
                        output_rows = db.execute(
                            """SELECT id, analysis_kind, model_id, created_utc FROM analysis_outputs
                               WHERE file_id=? AND analysis_kind IN
                               ('video_frame_analysis','video_transcript','video_summary') ORDER BY id DESC""",
                            (selected["id"],),
                        ).fetchall()
                        video_active = db.execute(
                            """SELECT id,status FROM processing_runs WHERE file_id=?
                               AND job_type IN ('video_interface','video_reanalysis') AND status IN ('queued','running')
                               ORDER BY id DESC LIMIT 1""", (selected["id"],),
                        ).fetchone()
                        config_table = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_interface_configs'"
                        ).fetchone()
                        saved_config = db.execute(
                            'SELECT settings_json FROM video_interface_configs WHERE file_id=?',
                            (selected["id"],),
                        ).fetchone() if config_table else None
                    try:
                        previous = json.loads(saved_config["settings_json"]) if saved_config else {}
                    except (ValueError, TypeError):
                        previous = {}
                    kinds = {row["analysis_kind"] for row in output_rows}
                    links = []
                    for kind, label in [
                        ('video_transcript', 'Open transcript'),
                        ('video_frame_analysis', 'Open frame descriptions'),
                        ('video_summary', 'Open video summary'),
                    ]:
                        if kind in kinds:
                            output_info = next(row for row in output_rows if row["analysis_kind"] == kind)
                            if kind == "video_frame_analysis":
                                links.append(f'<li><a href="/frame-gallery?output={output_info["id"]}">Open frame gallery</a></li>')
                            links.append(
                                f'<li><a href="/video-output?file_id={selected["id"]}&amp;kind={kind}">{label}</a>'
                                f' <span class="muted">· {esc(output_info["model_id"] or "Not recorded")} · '
                                f'{esc(format_analysis_time(output_info["created_utc"]))}</span></li>'
                            )
                    video_controls = '<hr><h2>Video processing</h2>'
                    if links:
                        video_controls += '<p class="muted">Machine-generated results require correction.</p><ul>' + ''.join(links) + '</ul>'
                    if video_active:
                        video_controls += f'<p>Job {video_active["id"]}: {esc(video_active["status"])}. <a href="/processing">View processing</a></p>'
                    else:
                        video_controls += f"""
<form method="post" action="/process-video">
<input type="hidden" name="file_id" value="{selected["id"]}">
{video_controls_html(previous, kinds, workload=video_workload, preferences=prefs)}
<button type="submit"{" disabled" if not original_available else ""}>Process selected stages</button>
</form>"""

                audio_controls = ""
                if (selected["media_type"] == "audio"
                        and not selected["path"].startswith("sample://")):
                    with connect() as db:
                        output_rows = db.execute(
                            """SELECT analysis_kind, model_id, created_utc FROM analysis_outputs
                               WHERE file_id=? AND analysis_kind IN ('audio_transcript','audio_summary') ORDER BY id DESC""",
                            (selected["id"],),
                        ).fetchall()
                        audio_active = db.execute(
                            """SELECT id,status FROM processing_runs WHERE file_id=?
                               AND job_type IN ('audio_interface','audio_reanalysis') AND status IN ('queued','running')
                               ORDER BY id DESC LIMIT 1""", (selected["id"],),
                        ).fetchone()
                        config_table = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_interface_configs'"
                        ).fetchone()
                        saved_config = db.execute(
                            'SELECT settings_json FROM audio_interface_configs WHERE file_id=?',
                            (selected["id"],),
                        ).fetchone() if config_table else None
                    try:
                        previous = json.loads(saved_config["settings_json"]) if saved_config else {}
                    except (ValueError, TypeError):
                        previous = {}
                    whisper_value = previous.get('whisper_model', prefs['whisper'])
                    summary_value = (prefs["text"] if local_ai.active.provider == "builtin"
                                     else previous.get("summary_model", prefs["text"]))
                    kinds = {row["analysis_kind"] for row in output_rows}
                    links = []
                    for kind, label in [('audio_transcript','Open transcript'),('audio_summary','Open audio summary')]:
                        if kind in kinds:
                            output_info = next(row for row in output_rows if row["analysis_kind"] == kind)
                            links.append(f'<li><a href="/audio-output?file_id={selected["id"]}&amp;kind={kind}">{label}</a>'
                                         f' <span class="muted">· {esc(output_info["model_id"] or "Not recorded")} · '
                                         f'{esc(format_analysis_time(output_info["created_utc"]))}</span></li>')
                    audio_controls = '<hr><h2>Audio processing</h2>'
                    if links:
                        audio_controls += '<p class="muted">Machine-generated results require correction.</p><ul>' + ''.join(links) + '</ul>'
                    if 'audio_summary' in kinds:
                        audio_controls += f"""<form method="post" action="/reanalyze-media">
<input type="hidden" name="file_id" value="{selected["id"]}"><input type="hidden" name="kind" value="audio">
<p><label>Transcription model <input name="whisper" value="{esc(whisper_value)}" required></label></p>
<p><label>Summary model <input class="lm-model-input" data-purpose="text" name="summary" value="{esc(summary_value)}" required></label></p>
<button type="submit"{" disabled" if not original_available or audio_active else ""}>Run new audio analysis</button></form>
<p class="muted">New results are separate. An interrupted reanalysis starts over when retried.</p>"""
                        if audio_active:
                            audio_controls += f'<p>Audio job {audio_active["id"]}: {esc(audio_active["status"])}. <a href="/processing">View processing</a></p>'
                    elif audio_active:
                        audio_controls += f'<p>Job {audio_active["id"]}: {esc(audio_active["status"])}. <a href="/processing">View processing</a></p>'
                    else:
                        audio_controls += f"""
<form method="post" action="/process-audio">
<input type="hidden" name="file_id" value="{selected["id"]}">
<p><label>Transcription model <input name="whisper" value="{esc(whisper_value)}" required></label></p>
<p><label>Summary model <input class="lm-model-input" data-purpose="text" name="summary" value="{esc(summary_value)}" required></label></p>
<button type="submit"{" disabled" if not original_available else ""}>Process audio</button>
</form>
<p class="muted">Runs in the background. The transcript and summary require correction.</p>
"""

                analysis_labels = {
                    "image_analysis": "Image analysis", "pdf_analysis": "PDF analysis", "video_frame_analysis": "Video frame descriptions",
                    "video_transcript": "Video transcript", "video_summary": "Video summary",
                    "audio_transcript": "Audio transcript", "audio_summary": "Audio summary",
                    "video_frame_checkpoint": "Frame checkpoint",
                }
                analysis_entries = []
                for result in saved_analyses:
                    label = analysis_labels.get(result["analysis_kind"], result["analysis_kind"].replace("_", " "))
                    if result["analysis_kind"] == "custom_extraction":
                        label = "Custom extraction — " + (result["prompt"] or "")[:80]
                    if result["file_id"] != selected["id"]:
                        label += " (OCR copy)"
                    metadata = f'{esc(result["model_id"] or "Not recorded")} · {esc(format_analysis_time(result["created_utc"]))}'
                    if result["analysis_kind"] in ("document_analysis", "pdf_analysis") and result["document_mode"] in document_analysis.MODES:
                        metadata += " · " + document_analysis.MODES[result["document_mode"]]
                    if result["response_text"] and result["response_text"].strip():
                        link = f'<a href="/saved-analysis?file_id={result["file_id"]}&amp;output_id={result["id"]}">{esc(label)}</a>'
                    else:
                        link = f'{esc(label)} (text unavailable)'
                    analysis_entries.append(f'<li>{link} — {metadata}</li>')
                for result in pdf_originals:
                    origin = "OCR copy" if result["file_id"] != selected["id"] else "original PDF"
                    link = f'<a href="/saved-pdf-card?file_id={selected["id"]}&amp;card_id={result["file_id"]}">PDF index card ({origin})</a>'
                    analysis_entries.append(f'<li>{link} — {esc(result["model_id"] or "Not recorded")} · {esc(format_analysis_time(result["generated_utc"]))}</li>')
                    if result["file_id"] != selected["id"] and result["copy_edit"]:
                        analysis_entries.append(
                            f'<li><a href="/saved-pdf-card?file_id={result["file_id"]}&amp;card_id={result["file_id"]}">'
                            'Earlier edit saved on OCR copy</a></li>')
                analysis_history = saved_analysis_tabs(selected, filters, analysis_entries, section_history, args)

                custom_controls = ""
                media = selected["media_type"]
                if media in custom_extraction.SOURCES and not selected["path"].startswith("sample://"):
                    purpose = "vision" if media == "image" else "text"
                    default_model = prefs['vision'] if media == "image" else prefs['text']
                    source_boxes = ""
                    if media == "video":
                        kinds = {row["analysis_kind"] for row in saved_analyses if (row["response_text"] or "").strip()}
                        source_boxes = '<input type="hidden" name="choose_sources" value="yes">'
                        for source_kind, title in [("video_transcript","Transcript"), ("video_frame_analysis","Frame descriptions")]:
                            enabled = " checked" if source_kind in kinds else " disabled"
                            source_boxes += f'<label><input type="checkbox" name="video_source" value="{source_kind}"{enabled}> {title}</label> '
                        if not kinds.intersection({"video_transcript","video_frame_analysis"}):
                            source_boxes += '<p>Process a video stage below to create a source first.</p>'
                    if media in ("audio", "video"):
                        source_boxes += custom_extraction.version_control(media)
                    custom_controls = f"""
<hr><details><summary>Custom extraction</summary>
<p>{esc(custom_extraction.SOURCES[media])}</p>
<form method="post" action="/custom-extraction">
<input type="hidden" name="file_id" value="{selected["id"]}">
{source_boxes}<p></p><label>{purpose.title()} model <input class="lm-model-input" data-purpose="{purpose}" name="model" maxlength="200" value="{esc(default_model)}" required></label>
<p><label for="custom-prompt">What should the model extract?</label></p>
<textarea id="custom-prompt" name="prompt" rows="5" maxlength="4000" required style="width:100%;box-sizing:border-box"
 placeholder="List names, dates and locations. Include supporting evidence and flag uncertain details."></textarea>
<p class="muted">Long sources are analyzed in separate parts. Each run adds a result under Saved analyses and leaves the working card and review status unchanged.</p>
<button type="submit">Run custom extraction</button>
</form></details>"""

                detail = f"""
{card_navigation(items, selected["id"], filters)}
<h1>{esc(selected["filename"])}</h1>
<p><strong>Workspaces:</strong> {workspace_labels}</p>
{add_form}
<form class="inline" method="post" action="/set-item-review-status">
<input type="hidden" name="recent" value="{1 if recent else 0}">
<input type="hidden" name="file_id" value="{selected["id"]}">
{section_input}<input type="hidden" name="processing" value="{processing}">
<input type="hidden" name="q" value="{esc(query)}"><input type="hidden" name="type" value="{esc(file_type)}">
<input type="hidden" name="workspace" value="{esc(workspace_filter)}">
<label>Review status <select name="review_status">{status_options}</select></label>
<button type="submit">Save status</button>
</form>
{REMINDER}
<hr>
{document_actions}
<hr>
<h2>Index card</h2>
<p class="muted">Card source: {esc(card_origin)}</p>
{card_analysis_info}
<div class="card-preview" tabindex="0" aria-label="Index card">
{render_card(displayed_card)}
</div>
{edit_card_control}
{analysis_history}
{custom_controls}
{image_controls}
{video_controls}
{audio_controls}
{pdf_controls}
<hr>
<p class="muted">Source viewing, transcript access, editing, and processing controls are planned.</p>
"""

            self.page(f"""
<form class="toolbar" method="get" action="/">
{('<input type="hidden" name="recent" value="1">' if recent else '')}
<input type="search" name="q" value="{esc(query)}" placeholder="Search archive...">
<select name="type" aria-label="File type">{type_options}</select>
<select name="workspace" aria-label="Workspace">{workspace_options}</select>
<select name="review" aria-label="Review status">{review_options}</select>
<select name="processing" aria-label="Processing status" title="Processed means at least one saved analysis or AI card. Registration alone does not count.">{processing_options}</select>
<label title="PDFs, text and Word documents with no saved sections from any run, including partial analyses and OCR copies." style="align-self:center"><input type="checkbox" name="no_sections" value="1"{" checked" if no_sections else ""}> No section summaries</label>
<button type="submit">Apply</button>
<a href="{'/?recent=1' if recent else '/'}">Clear filters</a>
</form>
{workspace_results}
<div class="layout archive-layout">
<section class="panel archive-list-panel">
<h2>{'Recently added' if recent else 'Archive items'} ({len(items)})</h2>
{('<p class="muted">The 47 most recently registered items; filters apply within this group.</p>' if recent else '')}
<form method="post" action="/add-selected-to-workspace" id="archive-selection-form">
<input type="hidden" name="recent" value="{1 if recent else 0}">
<input type="hidden" name="q" value="{esc(query)}">
<input type="hidden" name="type" value="{esc(file_type)}">
{section_input}<input type="hidden" name="processing" value="{processing}"><input type="hidden" name="review" value="{esc(review)}">
<input type="hidden" name="workspace_filter" value="{esc(workspace_filter)}">
<div class="archive-selection">
<label><input type="checkbox" id="archive-select-all"> {"Select all matching documents" if no_sections else "Select all shown"}</label>
<strong id="archive-count" aria-live="polite"></strong>
</div>
<div class="archive-results">
{''.join(archive_links) or '<p>No matching items.</p>'}
</div>
<div class="archive-bulk-controls">
<select id="bulk-destination" name="workspace_id" aria-label="Destination workspace" required>
{destination_options}
</select>
<button type="submit" class="add-selection">Add selected files to workspace</button>
{('<button type="submit" formaction="/batch-preview" name="detailed_batch" value="1" formnovalidate>Reanalyze selected in Detailed mode…</button>' if no_sections else '')}
<button type="submit" formaction="/batch-preview" formnovalidate>Process selected items</button>
</div>
</form>

</section>
<section class="panel archive-detail-panel">{detail}</section>
</div>
""")
            return

        if url.path == "/edit-card":
            try:
                source_id = int(args.get("source_id", [""])[0])
                card_id = int(args.get("card_id", [""])[0])
            except ValueError:
                self.page("<h1>Invalid item or card</h1>", 400)
                return

            with connect() as db:
                card = load_card(db, source_id, card_id)
                filters = archive_context(args)
                archive_items.prepare_views(db)
                matches = archive_items.search(
                    db, filters.get("q", "").strip(), filters.get("type", "all"),
                    filters.get("review", "all"), filters.get("workspace", "all"),
                    filters.get("recent") == "1", filters.get("processing", "all"),
                    filters.get("no_sections") == "1")
            if not card:
                self.page("<h1>Card not found for this item</h1>", 404)
                return

            card_text = card["editable_card"] or ""
            version = card_version(card_text)
            source_description = "OCR copy" if source_id != card_id else "original item"
            self.page(f"""
<section class="panel">
{card_navigation(matches, source_id, filters)}
<h1>Edit card</h1>{REMINDER}
<p>Item: {esc(card["source_filename"])}</p>
<p class="muted">Card source: {source_description}. The original AI card and
review status will be preserved. Verify changes against the source.</p>
<form method="post" action="/save-card">
{filter_inputs(filters)}
<input type="hidden" name="source_id" value="{source_id}">
<input type="hidden" name="card_id" value="{card_id}">
<input type="hidden" name="version" value="{esc(version)}">
<label for="card-text">Card text</label><br>
<textarea id="card-text" name="card_text" rows="20" maxlength="60000"
          style="width:100%">{esc(card_text)}</textarea>
<p><button type="submit">Save card</button>
<a href="{esc(archive_url(source_id, filters))}">Cancel</a></p>
</form>
<script>
(() => {{
  const field = document.getElementById("card-text");
  function warn(event) {{
    event.preventDefault();
    event.returnValue = "";
  }}
  function track() {{
    window.removeEventListener("beforeunload", warn);
    if (field.value !== field.defaultValue) window.addEventListener("beforeunload", warn);
  }}
  field.addEventListener("input", track);
  window.addEventListener("pageshow", track);
  field.form.addEventListener("submit", () => window.removeEventListener("beforeunload", warn));
}})();
</script>
</section>
""")
            return

        if url.path in ("/saved-analysis", "/saved-pdf-card", "/analysis-edit", "/analysis-export"):
            try:
                file_id = int(args.get("file_id", [""])[0])
                if url.path == "/saved-analysis":
                    kind, record_id = "output", int(args.get("output_id", [""])[0])
                elif url.path == "/saved-pdf-card":
                    kind, record_id = "pdf_card", int(args.get("card_id", [""])[0])
                else:
                    kind, record_id = args.get("kind", [""])[0], int(args.get("record_id", [""])[0])
                    if kind not in ("output", "pdf_card"):
                        raise ValueError("Unknown analysis type.")
            except (ValueError, IndexError):
                self.page("<h1>Invalid analysis</h1>", 400)
                return
            with connect() as db:
                output = load_saved_analysis(db,file_id,kind,record_id)
            if not output:
                self.page("<h1>Saved analysis not found</h1>", 404)
                return
            current = output["edited_text"] if output["edited_text"] is not None else output["original_text"]
            link = analysis_url(file_id,kind,record_id)
            params = urlencode({"file_id":file_id,"kind":kind,"record_id":record_id})
            if url.path == "/analysis-export":
                content = current.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="analysis-{kind}-{record_id}.txt"')
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            if url.path == "/analysis-edit":
                version = card_version(current)
                self.page(f"""<section class="panel"><h1>Edit analysis</h1>{REMINDER}
<p>{esc(output["filename"])}</p><p class="muted">Changes are saved as an editable copy. The original model output and the main working card remain unchanged.</p>
<form method="post" action="/save-analysis-edit">
<input type="hidden" name="file_id" value="{file_id}"><input type="hidden" name="kind" value="{esc(kind)}">
<input type="hidden" name="record_id" value="{record_id}"><input type="hidden" name="version" value="{esc(version)}">
<label for="analysis-text">Analysis text</label><br><textarea id="analysis-text" name="analysis_text" rows="22" style="width:100%">{esc(current)}</textarea>
<p><button type="submit">Save analysis</button> <a href="{esc(link)}">Cancel</a></p></form></section>""")
                return
            title = "PDF analysis" if kind == "pdf_card" else output["analysis_kind"].replace("_", " ").title()
            edited_note = (f'<p class="muted">Editable copy last saved: {esc(format_analysis_time(output["edited_utc"]))}</p>' if output["edited_text"] is not None else '<p class="muted">Showing the original saved text.</p>')
            original_details = (f'<details><summary>View original saved text</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere;font:inherit">{esc(output["original_text"])}</pre></details>' if output["edited_text"] is not None else '')
            provenance = ('<p class="muted">' + esc(output["prompt"]) + '</p>' if output["analysis_kind"] == 'pdf_analysis' and output["prompt"] else '')
            if output["analysis_kind"] == "video_frame_analysis":
                provenance = f'<p><a href="/frame-gallery?output={record_id}">Open frame gallery</a></p>'
            if output["analysis_kind"] == "document_analysis":
                source = checkpoints.provenance(json.loads(output["settings_json"] or "{}"))
                if source:
                    provenance = f'<p class="muted">{esc(source)}</p>'
            if output["analysis_kind"] == "custom_extraction":
                provenance = f'<h2>Extraction prompt</h2><div style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(output["prompt"])}</div>'
                config = json.loads(output["settings_json"] or "{}")
                sources = custom_extraction.source_details(config)
                if sources:
                    provenance += "<h2>Extraction sources</h2><ul>" + "".join(
                        f"<li>{esc(source)}</li>" for source in sources) + "</ul>"
            review_label = ("Original card — generation details not recorded" if kind == "pdf_card" and not output["model_id"] and not output["created_utc"] else "Machine-generated — requires correction")
            self.page(f"""<section class="panel"><h1>{esc(title)}</h1>
<p>{esc(output["filename"])}</p><p class="badge">{esc(review_label)}</p>
<p class="muted">Model: {esc(output["model_id"] or "Not recorded")} · Analysis saved: {esc(format_analysis_time(output["created_utc"]))}</p>
{REMINDER}{provenance}{edited_note}
<p><a href="/analysis-edit?{esc(params)}">Edit analysis</a> · <a href="/analysis-export?{esc(params)}">Download TXT</a></p>
<pre style="white-space:pre-wrap;overflow-wrap:anywhere;font:inherit">{esc(current)}</pre>
{original_details}<p><a href="/?id={file_id}">Return to item</a></p></section>""")
            return

        if url.path == "/ai-progress":
            transfer = model_download.current
            content = json.dumps({"status": transfer.status,
                                  "percent": transfer.done * 100 // transfer.package.total}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if url.path == "/lm-models":
            if local_ai.active.provider == "builtin" and args.get("installed") == ["1"]:
                self.model_json({"builtin": True, "models": model_manager.choices()})
                return
            models, problem = [], None
            try:
                models = local_ai.models()
            except (OSError, ValueError):
                problem = f"{local_ai.active.name} model list unavailable. Check the server in Settings or enter a model manually."
            if problem and local_ai.active.provider == "builtin":
                problem = "Load the saved model in Settings before checking the built-in server."
            self.model_json({"models": models, "error": problem})
            return

        if url.path in ("/video-output", "/audio-output"):
            try:
                file_id = int(args.get("file_id", [""])[0])
            except ValueError:
                self.page("<h1>Invalid media item</h1>", 400)
                return
            media_type = "video" if url.path == "/video-output" else "audio"
            allowed = ({"video_transcript", "video_frame_analysis", "video_summary"}
                       if media_type == "video" else {"audio_transcript", "audio_summary"})
            kind = args.get("kind", [""])[0]
            if kind not in allowed:
                self.page("<h1>Unknown media output</h1>", 400)
                return
            with connect() as db:
                output = db.execute("""SELECT a.id FROM analysis_outputs a JOIN files f ON f.id=a.file_id
                                       WHERE a.file_id=? AND f.media_type=? AND a.analysis_kind=?
                                       AND a.response_text IS NOT NULL AND length(a.response_text)>0
                                       ORDER BY a.id DESC LIMIT 1""", (file_id,media_type,kind)).fetchone()
            if not output:
                self.page("<h1>Media output not found</h1>", 404)
                return
            self.redirect(analysis_url(file_id,"output",output["id"]))
            return

        if url.path == "/card-export":
            try:
                source_id = int(args.get("source_id", [""])[0])
                card_id = int(args.get("card_id", [""])[0])
            except ValueError:
                self.page("<h1>Invalid card</h1>", 400)
                return
            with connect() as db:
                card = load_card(db,source_id,card_id)
            if not card or card["editable_card"] is None:
                self.page("<h1>Card not found</h1>", 404)
                return
            content = card["editable_card"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="working-card-{source_id}.txt"')
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if url.path == "/batches":
            try:
                page = min(1_000_000, max(1, int(args.get("page", ["1"])[0])))
            except ValueError:
                page = 1
            entries = []
            with connect() as db:
                batches = db.execute("""SELECT id,status,created_utc FROM interface_batches
                    ORDER BY id DESC LIMIT 51 OFFSET ?""", ((page-1)*50,)).fetchall() if jobs_ui.has_batches(db) else []
                for batch in batches[:50]:
                    counts = jobs_ui.batch_counts(db, batch["id"])
                    status = jobs_ui.batch_label(batch["status"], counts)
                    entries.append(f'<li><a href="/batch-status?id={batch["id"]}">Batch {batch["id"]}</a> — '
                                   f'<strong>{esc(status)}</strong> · {esc(format_analysis_time(batch["created_utc"]))}'
                                   f'<p>{jobs_ui.breakdown(counts)}</p></li>')
            listing = "".join(entries) or '<li>No batches on this page.</li>'
            previous = f'<a href="/batches?page={page-1}">Newer batches</a>' if page > 1 else ""
            older = f'<a href="/batches?page={page+1}">Older batches</a>' if len(batches)>50 else ""
            self.page(f'<section class="panel jobs"><h1>Processing batches</h1><ul>{listing}</ul>{previous} {older}'
                      '<p><a href="/processing">Back to processing</a></p></section>')
            return

        if url.path == "/batch-status":
            try:
                batch_id = int(args.get("id", [""])[0])
            except ValueError:
                self.page('<h1>Invalid batch</h1>', 400)
                return
            with connect() as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interface_batches'").fetchone()
                batch = db.execute('SELECT id,status,created_utc,finished_utc FROM interface_batches WHERE id=?', (batch_id,)).fetchone() if exists else None
                counts = jobs_ui.batch_counts(db, batch_id) if batch else None
                items = db.execute("""SELECT i.filename,i.file_id,i.skip_reason,p.id,p.status,p.error_text,p.notes,
                                             p.job_type,p.settings_json,p.model_id
                                     FROM interface_batch_items i LEFT JOIN processing_runs p ON p.id=i.run_id
                                     WHERE i.batch_id=? ORDER BY i.position""", (batch_id,)).fetchall() if batch else []
                recoveries = {item["id"]: jobs_ui.document_recovery(db, item) for item in items}
            if not batch:
                self.page('<h1>Batch not found</h1>', 404)
                return
            entries = []
            for item in items:
                label = esc(item['filename'])
                if item['file_id']:
                    label = f'<a href="/?id={item["file_id"]}">{label}</a>'
                reason = (item["skip_reason"] or "").replace("reanalysis is not connected yet.",
                                                            "open the item to run a fresh analysis.")
                state = 'Skipped: ' + reason if reason else jobs_ui.state(item['status'] or 'unknown', item['notes'])
                extra = item['error_text'] or item['notes'] or ''
                action = ""
                recovery = recoveries.get(item["id"])
                if recovery:
                    entries.append(f'<li class="job {recovery[0]}"><strong>{label}</strong> · '
                                   f'<strong class="job-state">{recovery[1]}</strong>'
                                   f'{jobs_ui.recovery_details(item, recovery)}</li>')
                    continue
                if item["status"] == "queued":
                    action = f' · <a href="/review-queue?scope=job-{item["id"]}">Cancel this waiting job…</a>'
                elif item["status"] in ("failed","interrupted","held") and item["file_id"]:
                    action = jobs_ui.retry_form(item)
                entries.append(f'<li><strong>{label}</strong> — {esc(state)}{action}'
                               f'<br><span class="muted">{esc(extra)}</span></li>')
            total = sum(counts.values()) - counts["skipped"]
            cancel = (f'<p><a href="/review-queue?scope=batch-{batch_id}">Cancel waiting jobs in this batch…</a></p>'
                      if counts["queued"] else "")
            self.page(jobs_ui.live(f"""
{processing_controls()}
<section class="panel"><h1>Batch {batch_id}</h1>
{jobs_ui.progress(counts["completed"], total)}
<p>{jobs_ui.breakdown(counts)}</p>{cancel}
<p>Status: <strong>{esc(jobs_ui.batch_label(batch["status"], counts))}</strong> · <a href="/batch-status?id={batch_id}">Refresh</a></p>
<ul>{''.join(entries)}</ul><p><a href="/batches">All batches</a> · <a href="/processing">Processing</a></p>
</section>
""", batch["status"] in ("running", "queued")))
            return

        if url.path == "/document-sections":
            try:
                owner, fid = int(args["job"][0]), int(args["file_id"][0])
                with connect() as db:
                    db.execute("BEGIN")
                    page = jobs_ui.section_page(db, owner, fid, choose=args.get("choose") == ["1"],
                        reasoning_off=local_ai.active.provider == "builtin" and processing_defaults().get("reasoning") == "off")
            except (KeyError, ValueError, OverflowError):
                page = None
            if not page:
                self.page('<h1>Checkpoint unavailable</h1><p><a href="/processing">Return to Processing</a></p>', 404)
            elif args.get("download") == ["1"]:
                content = page[1].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type","text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="document-sections-{owner}.txt"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            else:
                self.page(page[0])
            return

        if url.path == "/processing":
            with connect() as db:
                body, active = jobs_ui.dashboard(db, args, processing_controls(), format_analysis_time)
            self.page(diagnostics.LINK + jobs_ui.live(body, active))
            return

        if url.path == "/review-queue":
            scope = args.get("scope", ["all"])[0]
            try:
                with connect() as db:
                    waiting = jobs_ui.waiting(db, scope)
            except ValueError:
                self.page("<h1>Invalid queue selection</h1>", 400)
                return
            if not waiting:
                self.redirect("/processing")
                return
            ids = [row["id"] for row in waiting]
            token = history.signature(DB, ids, scope, "cancel-queue")
            heading = (f"Cancel all {len(ids)} waiting jobs?" if scope == "all" else
                       f"Cancel waiting jobs in batch {scope[6:]}?" if scope.startswith("batch-") else
                       f"Cancel job {ids[0]}?")
            listing = "".join(f'<li>Job {row["id"]} · {esc(jobs_ui.label(row["job_type"]))} · '
                              f'{esc(row["filename"] or "Unavailable file")}</li>' for row in waiting)
            self.page(f"""<section class="panel jobs">
<h1>{esc(heading)}</h1>
<p class="warning">Only the waiting jobs listed below will be cancelled.
Running jobs will finish. Completed analyses and original files stay unchanged.</p>
<form method="post" action="/cancel-queued">
<input type="hidden" name="scope" value="{esc(scope)}">
<input type="hidden" name="queue_signature" value="{token}">
<button type="submit">Confirm cancellation of {len(ids)} waiting job(s)</button>
<a href="/processing">Keep processing</a>
</form><ul>{listing}</ul></section>""")
            return

        if url.path == "/inbox":
            folder_text = args.get("folder", [str(TEST_INBOX)])[0].strip()
            try:
                selected_folder = validated_folder(folder_text)
                plan = make_plan(selected_folder, DB)
            except Exception as error:
                self.page(f"""<section class="panel"><h1>Unable to scan folder</h1>
<p>{esc(error)}</p>
<form method="get" action="/inbox" class="toolbar">
<label for="retry-folder">Folder</label>
<input id="retry-folder" name="folder" value="{esc(folder_text)}" required>
<button type="submit">Scan folder</button></form>
<form method="post" action="/choose-inbox-folder">
<input type="hidden" name="folder" value="{esc(folder_text)}">
<button type="submit">Choose folder…</button></form>
<p><a href="/inbox">Open default Inbox</a> · {esc(TEST_INBOX)}</p></section>""", 400)
                return

            rows, held = [], []
            first_in_scan = {}
            with connect() as db:
                for item in plan["items"]:
                    if item["status"] in ("changed_on_disk", "identical_content", "enable_documents"):
                        held.append(held_file_details(item, first_in_scan, db))
                    first_in_scan.setdefault(item["sha256"], item)
            for item in plan["items"]:
                if item["status"] != "new":
                    continue
                name = Path(item["path"]).name
                media_type = item["media_type"]
                snapshot_value = esc(json.dumps({"name": name, "sha256": item["sha256"]}, ensure_ascii=False))
                rows.append(
                    f'<tr class="inbox-row" data-digest="{item["sha256"]}" data-name="{esc(name)}" data-type="{esc(media_type)}">'
                    f'<td>{esc(name)}<input type="hidden" name="scan_item" value="{snapshot_value}"></td><td>{esc(media_type)}</td>'
                    f'<td><input type="checkbox" name="filename" value="{esc(name)}" '
                    f'aria-label="Add {esc(name)} to archive"></td>'
                    f'<td><input type="checkbox" name="process_filename" value="{esc(name)}" '
                    f'aria-label="Also process {esc(name)}"></td></tr>'
                )
            listing = "".join(rows) or '<tr><td colspan="4">No new supported files in this folder.</td></tr>'
            held_listing = "".join(held)
            registered = len(plan["items"]) - len(rows) - len(held)
            default = selected_folder == TEST_INBOX.resolve()
            reset = '' if default else '<a href="/inbox">Use default Inbox</a>'
            self.page(f"""
<section class="panel">
<h1>Inbox</h1>
<section class="inbox-database" aria-label="Registration destination">
<h2><span>Active database</span> {esc(DB.name)}</h2>
<code>{esc(DB)}</code>
<p>Selected files will be registered here. Registration stores paths and metadata. Originals stay in place.</p>
</section>
<div class="inbox-source">
<strong>{"Default Inbox" if default else "Selected folder"}</strong>
<p>{esc(selected_folder)}</p>
<form method="post" action="/choose-inbox-folder" class="toolbar">
<input type="hidden" name="folder" value="{esc(selected_folder)}">
<button type="submit">Choose folder…</button>
<a href="/inbox?{esc(urlencode({"folder": str(selected_folder)}))}">Rescan</a>
{reset}
</form>
<details><summary>Enter a folder path</summary>
<form method="get" action="/inbox" class="toolbar">
<input id="inbox-folder" aria-label="Folder path" name="folder" value="{esc(selected_folder)}" required>
<button type="submit">Scan folder</button>
</form></details>
<p class="muted">Scans clear selections and leave the archive unchanged. Choosing a folder applies to this scan only.</p>
<p class="warning">Moving or renaming an original, or disconnecting its drive, can break access.</p>
</div>
<h2>New files ({len(rows)})</h2>
<p class="muted">{registered} already registered · {len(held)} held for review · Subfolders, hidden files and unsupported formats are skipped.</p>
<form id="inbox-form" method="post" action="/register-inbox"{" hidden" if not rows else ""}>
<input type="hidden" name="database" value="{esc(DB)}">
<input type="hidden" name="folder" value="{esc(selected_folder)}">
<div class="toolbar">
<input type="search" id="inbox-search" placeholder="Search filenames" aria-label="Search filenames">
<select id="inbox-type" aria-label="Filter by file type">
<option value="">All file types</option><option value="pdf">PDF</option><option value="document">Text and Word documents</option>
<option value="image">Image</option><option value="video">Video</option><option value="audio">Audio</option>
</select>
<span id="inbox-visible" class="muted"></span>
</div>
<div class="toolbar">
<span>Select all shown</span>
<button type="button" id="inbox-select">Register only</button>
<button type="button" id="inbox-process-all">Register + process</button>
<button type="button" id="inbox-clear">Clear all selections</button>
</div>
<div class="inbox-scroll"><table class="inbox-table">
<thead><tr><th>File</th><th>Type</th><th>Register</th><th>Also process</th></tr></thead>
<tbody>{listing}<tr id="inbox-empty" hidden><td colspan="4">No matching files. Change the search or type filter.</td></tr></tbody></table></div>
<div class="inbox-actions"><div><strong id="inbox-count" aria-live="polite">Select files to continue</strong>
<br><span class="muted">Register in <strong>{esc(DB.name)}</strong>, then review settings before processing.</span></div>
<button id="inbox-submit" type="submit">Register selected</button></div>
</form>
<details class="inbox-held"{" hidden" if not held else " open" if not rows else ""}>
<summary><h2>Held for review ({len(held)})</h2></summary>
<p>These files are excluded from registration. Rescan after making changes in Finder.</p>
<ul>{held_listing}</ul></details>

</section>
<script>
(() => {{
  const form = document.getElementById('inbox-form');
  const rows = Array.from(form.querySelectorAll('.inbox-row'));
  document.querySelectorAll('.inbox-held [data-match]').forEach(button => {{
    button.addEventListener('click', () => {{
      const row = rows.find(item => item.dataset.digest === button.dataset.match);
      if (!row) return;
      search.value = row.dataset.name;
      type.value = '';
      update();
      boxes(row)[0].focus();
    }});
  }});
  const search = document.getElementById('inbox-search');
  const type = document.getElementById('inbox-type');
  const count = document.getElementById('inbox-count');
  const boxes = row => [row.querySelector('[name=filename]'), row.querySelector('[name=process_filename]')];
  function update() {{
    const query = search.value.toLocaleLowerCase();
    let selected = 0, processed = 0, hidden = 0;
    for (const row of rows) {{
      row.hidden = !row.dataset.name.toLocaleLowerCase().includes(query) || (type.value && row.dataset.type !== type.value);
      const [add, process] = boxes(row);
      if (add.checked || process.checked) {{ selected++; if (row.hidden) hidden++; }}
      if (process.checked) processed++;
    }}
    const visible = rows.filter(row => !row.hidden).length;
    document.getElementById('inbox-visible').textContent = visible + ' shown';
    document.getElementById('inbox-empty').hidden = visible > 0 || !rows.length;
    document.getElementById('inbox-select').disabled = !visible;
    document.getElementById('inbox-process-all').disabled = !visible;
    document.getElementById('inbox-clear').disabled = !selected;
    const submit = document.getElementById('inbox-submit');
    submit.disabled = !selected;
    submit.textContent = processed ? 'Register and continue to review' : 'Register selected';
    count.textContent = selected + ' to register · ' + processed + ' to process' + (hidden ? ' · ' + hidden + ' hidden by filters' : '');
  }}
  form.addEventListener('change', event => {{
    const row = event.target.closest('.inbox-row');
    if (row) {{
      const [add, process] = boxes(row);
      if (event.target === process && process.checked) add.checked = true;
      if (event.target === add && !add.checked) process.checked = false;
    }}
    update();
  }});
  search.addEventListener('input', update);
  type.addEventListener('change', update);
  document.getElementById('inbox-select').addEventListener('click', () => {{
    rows.filter(row => !row.hidden).forEach(row => {{
      const [add, process] = boxes(row);
      add.checked = true;
      process.checked = false;
    }});
    update();
  }});
  document.getElementById('inbox-process-all').addEventListener('click', () => {{
    rows.filter(row => !row.hidden).forEach(row => {{
      const [add, process] = boxes(row);
      add.checked = true;
      process.checked = true;
    }});
    update();
  }});
  document.getElementById('inbox-clear').addEventListener('click', () => {{
    rows.forEach(row => boxes(row).forEach(box => {{ box.checked = false; }}));
    update();
  }});
  update();
}})();
</script>
""")
            return

        if url.path == "/workspace-note":
            try:
                workspace_id = int(args.get("workspace_id", [""])[0])
                raw_note_id = args.get("note_id", [""])[0]
                note_id = int(raw_note_id) if raw_note_id else None
            except ValueError:
                self.page("<h1>Invalid workspace or note</h1>", 400)
                return

            with connect() as db:
                workspace = db.execute(
                    "SELECT id, title FROM investigation_workspaces WHERE id=?",
                    (workspace_id,),
                ).fetchone()
                note = db.execute(
                    """SELECT id, note, updated_utc FROM workspace_notes
                       WHERE id=? AND workspace_id=?""",
                    (note_id, workspace_id),
                ).fetchone() if note_id is not None else None

            if not workspace or (note_id is not None and not note):
                self.page("<h1>Workspace or note not found</h1>", 404)
                return

            heading = "Edit note" if note else "Add note"
            existing_text = note["note"] if note else ""
            existing_id = str(note["id"]) if note else ""
            version = note["updated_utc"] if note else ""
            self.page(f"""
<section class="panel">
<h1>{heading}</h1>
<p>Workspace: {esc(workspace["title"])}</p>
<form method="post" action="/save-workspace-note">
<input type="hidden" name="workspace_id" value="{workspace_id}">
<input type="hidden" name="note_id" value="{esc(existing_id)}">
<input type="hidden" name="version" value="{esc(version)}">
<label for="workspace-note-text">Note</label><br>
<textarea id="workspace-note-text" name="note" rows="16" maxlength="60000"
          style="width:100%" required>{esc(existing_text)}</textarea>
<p><button type="submit">Save note</button>
<a href="/workspace?id={workspace_id}#notes">Cancel</a></p>
</form>
</section>
""")
            return

        if url.path == "/workspace-export":
            job = _export_job
            if "job" in args:
                if not job or job.database != DB or args["job"] != [job.key]:
                    self.page('<h1>Export session expired</h1><a href="/workspaces">Workspaces</a>', 404)
                else:
                    self.page(exports.status_page(job))
            elif re.fullmatch(r"[0-9]{1,18}", args.get("id", [""])[0]):
                wid = int(args["id"][0])
                if job and job.database == DB and job.wid == wid:
                    self.export_options(wid, job.folder, job.options)
                else:
                    self.export_options(wid)
            else:
                self.page("<h1>Invalid workspace</h1>", 400)
            return

        if url.path == "/remove-workspace-item":
            try:
                wid, fid = int(args["workspace_id"][0]), int(args["file_id"][0])
                with connect() as db:
                    db.execute("BEGIN")
                    record = history.membership(db, wid, fid)
            except (KeyError, ValueError):
                self.page('<h1>Membership unavailable</h1><a href="/workspaces">All workspaces</a>', 409)
                return
            item, links = record
            token = history.signature(DB, record, "", "remove-item")
            note_notice = ("<p>File notes will be saved under Workspace notes.</p>"
                           if any((link["notes"] or "").strip() for link in links) else "")
            self.page(f"""<section class="panel" style="overflow-wrap:anywhere">
<h1>Remove {esc(item["filename"])} from “{esc(item["title"])}”?</h1>
<p>{esc(item["path"])}</p>
<p>Only this workspace membership will be removed. The original file, archive record, analyses,
notes and other workspaces will remain intact. You can add this item again from Archive.</p>
{note_notice}
<form method="post" action="/remove-workspace-item">
<input type="hidden" name="workspace_id" value="{wid}">
<input type="hidden" name="file_id" value="{fid}">
<input type="hidden" name="token" value="{token}">
<button type="submit">Remove from this workspace</button>
<a href="/workspace?id={wid}#items">Cancel</a></form></section>""")
            return

        if url.path == "/delete-workspace":
            try:
                with connect() as db:
                    db.execute("BEGIN")
                    record = history.snapshot(db, int(args["id"][0]))
                self.deletion_page(record, app_paths.archive_folder(DB, history.DEFAULT))
            except (KeyError, ValueError):
                self.page('<h1>Workspace unavailable</h1><a href="/workspaces">Workspaces</a>', 404)
            return

        if url.path == "/workspace":
            try:
                workspace_id = int(args.get("id", ["0"])[0])
            except ValueError:
                self.page("<h1>Invalid workspace</h1>", 400)
                return

            with connect() as db:
                workspace = db.execute(
                    """SELECT * FROM investigation_workspaces WHERE id=?""",
                    (workspace_id,),
                ).fetchone()

                archive_items.prepare_views(db)
                items = db.execute(
                    """SELECT f.id, f.filename, f.media_type, wf.added_utc, f.review_status
                       FROM item_workspaces wf JOIN archive_items f ON f.id=wf.file_id
                       WHERE wf.workspace_id=?
                       ORDER BY wf.added_utc DESC, f.filename""",
                    (workspace_id,),
                ).fetchall()
                note_query = args.get("q", [""])[0].strip()
                workspace_notes = list_workspace_notes(db, workspace_id, note_query)

            if not workspace:
                self.page("<h1>Workspace not found</h1>", 404)
                return

            job = _export_job
            export_link = f'<a href="/workspace-export?id={workspace_id}">Export workspace…</a>'
            if job and job.database == DB and job.wid == workspace_id and job.state in ("checking", "review", "writing", "verifying", "complete"):
                export_link += f' · <a href="/workspace-export?job={job.key}">View export status</a>'
            active = workspace["status"] == "active"
            edit_details = ""
            if active:
                token = history.signature(DB, dict(workspace), "", "edit-workspace")
                edit_details = f"""<details class="workspace-edit"><summary>Edit workspace details</summary>
<form method="post" action="/edit-workspace">
<input type="hidden" name="workspace_id" value="{workspace_id}">
<input type="hidden" name="token" value="{token}">
<p><label>Workspace name<br><input name="title" required maxlength="200" value="{esc(workspace["title"])}"></label></p>
<p><label>Description<br><textarea name="description" maxlength="500" rows="3">{esc(workspace["description"])}</textarea></label></p>
<button type="submit">Save workspace details</button> <a href="/workspace?id={workspace_id}">Cancel</a>
</form></details>"""
            item_list = "".join(
                '<div class="workspace-row">'
                f'<a class="item" href="/?id={item["id"]}">'
                f'<strong>{esc(item["filename"])}</strong><br>'
                f'<span class="muted">{esc(item["media_type"])} · '
                f'{esc(REVIEW_LABELS.get(item["review_status"], item["review_status"]))} · '
                f'Added {esc(item["added_utc"][:10])}</span></a>'
                + (f'<a href="/remove-workspace-item?workspace_id={workspace_id}&amp;file_id={item["id"]}" '
                   f'aria-label="Remove {esc(item["filename"])} from this workspace">Remove…</a>' if active else '')
                + '</div>' for item in items
            ) or '<p class="muted">No items in this workspace yet.</p>'

            note_cards = []
            for note in workspace_notes:
                source_label = (
                    f'<p class="muted">Linked item: {esc(note["filename"])}</p>'
                    if note["filename"] else ""
                )
                note_cards.append(
                    '<section class="panel">'
                    f'<p style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(note["note"])}</p>'
                    f'{source_label}'
                    f'<p class="muted">Last updated (UTC): {esc(note["updated_utc"])}</p>'
                    '<form method="get" action="/workspace-note">'
                    f'<input type="hidden" name="workspace_id" value="{workspace_id}">'
                    f'<input type="hidden" name="note_id" value="{note["id"]}">'
                    '<button type="submit">Edit</button></form></section>'
                )
            notes_listing = "".join(note_cards) or ('<p>No matching notes.</p>' if note_query else '<p class="muted">No notes yet.</p>')

            self.page(f"""
<section class="panel">
<p><a href="/workspaces">← All workspaces</a></p>
<h1>{esc(workspace["title"])}</h1>
<p style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(workspace["description"])}</p>
{edit_details}
<p>{export_link}</p>
<p class="muted">Status: {"Active" if workspace["status"] == "active" else "Closed"}</p>
<form method="post" action="/workspace-status">
<input type="hidden" name="workspace_id" value="{workspace["id"]}">
<input type="hidden" name="status" value="{'archived' if workspace["status"] == 'active' else 'active'}">
<button type="submit">{"Close workspace" if workspace["status"] == "active" else "Reopen workspace"}</button>
</form>
<p class="muted">{len(items)} item(s) · Added dates shown in UTC</p>
<hr>
<h2 id="items">Workspace items</h2>
{item_list}
<hr>
<h2 id="notes">Workspace notes</h2>
<form class="toolbar" method="get" action="/workspace#notes">
<input type="hidden" name="id" value="{workspace_id}">
<input type="search" name="q" value="{esc(note_query)}" aria-label="Search workspace notes" placeholder="Search workspace notes">
<button type="submit">Search notes</button>
{f'<a href="/workspace?id={workspace_id}#notes">Show all notes</a>' if note_query else ''}
</form>
{notes_listing}
<form method="get" action="/workspace-note">
<input type="hidden" name="workspace_id" value="{workspace["id"]}">
<p><button type="submit">Add note</button></p>
</form>
<hr>
<p>{'<a href="/">Browse archive and add items</a>' if active else 'Reopen the workspace to edit details or change membership.'}</p>
<p><a href="/delete-workspace?id={workspace["id"]}">Delete workspace…</a></p>
</section>
""")
            return

        if url.path == "/workspaces":
            with connect() as db:
                archive_items.prepare_views(db)
                saved = history.history(db)
                rows = db.execute(
                    """SELECT w.id, w.title, w.description, w.status,
                              COUNT(wf.file_id) AS item_count
                       FROM investigation_workspaces w
                       LEFT JOIN item_workspaces wf ON wf.workspace_id=w.id
                       GROUP BY w.id ORDER BY w.title COLLATE NOCASE"""
                ).fetchall()

            def workspace_list_for(status):
                matching = [w for w in rows if w["status"] == status]
                if not matching:
                    return "<li>None.</li>"
                return "".join(
                    f'<li><a href="/workspace?id={w["id"]}">'
                    f'<strong>{esc(w["title"])}</strong></a> — '
                    f'{w["item_count"]} item(s)'
                    f'<br><span class="muted">{esc(w["description"])}</span></li>'
                    for w in matching
                )

            active_listing = workspace_list_for("active")
            closed_listing = workspace_list_for("archived")

            self.page(f"""
<section class="panel">
<h1>Workspaces</h1>
<form method="post" action="/create-workspace">
<p><label>Workspace name<br><input name="title" required maxlength="200"></label></p>
<p><label>Description<br><input name="description" maxlength="500"></label></p>
<button type="submit">Create workspace</button>
</form>
<hr>
<h2>Active workspaces</h2>
<ul>{active_listing}</ul>
<hr>
<h2>Closed workspaces</h2>
<ul>{closed_listing}</ul>
<hr><h2 id="history">Workspace History</h2>
<p>Preserved notes and file indexes for this database. The default folder is
<span style="overflow-wrap:anywhere">{esc(app_paths.archive_folder(DB, history.DEFAULT))}</span>.</p>
{"".join(self.history_entry(row["title"], row["folder"], row["deleted_utc"]) for row in saved) or "<p>No preserved workspaces yet.</p>"}
</section>
""")
            return

        self.page("<h1>Page not found</h1>", 404)

    def serve_post(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            limit = (32_000_000 if self.path == "/save-analysis-edit" else
                     16000000 if self.path == "/register-inbox" else
                     2000000 if self.path in ("/batch-preview", "/batch-start", "/process-pdf") else
                     800000 if self.path in ("/save-prompt", "/process-video", "/reanalyze-media", "/custom-extraction", "/save-workspace-note", "/save-card", "/add-to-workspaces") else 10000)
            if length < 0 or length > limit:
                raise ValueError("Request too large")
            data = parse_qs(self.rfile.read(length).decode("utf-8"))

            if SESSION:
                if data.get("archive_token") != [SESSION.token]:
                    self.page('<h1>Archive session changed</h1><p>Nothing was saved. Reopen the item in the active archive before continuing.</p><a href="/settings">Check active database</a>', 409)
                    return
                if self.path.startswith("/settings/"):
                    try:
                        self.settings_post(data)
                    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
                        if (self.path in ("/settings/ai-select", "/settings/ai-download", "/settings/ai-cancel")
                                and data.get("setup") == ["1"] and SESSION.available(DB)):
                            self.models_view({"setup": ["1"]}, str(error))
                        elif self.path == "/settings/ai-select" and data.get("inline") == ["1"]:
                            self.model_json({"error": str(error)}, 409)
                        else:
                            self.settings_view(error=str(error), status=409)
                    return
                if not SESSION.available(DB):
                    self.settings_view(status=409)
                    return

            if self.path == "/frame-preference":
                with connect() as db:
                    frame_gallery.configure(db, data.get("keep") == ["1"])
                self.redirect("/settings#storage")
                return

            if self.path == "/frame-images":
                output = int(data["output"][0])
                try:
                    with connect() as db:
                        frame_gallery.change(db, output, data["action"][0])
                except (ValueError, OverflowError, OSError, sqlite3.Error) as error:
                    self.page(f'<h1>Frames unchanged</h1><p>{esc(error)}</p>'
                              f'<a href="/frame-gallery?output={output}">Return to gallery</a>', 409)
                    return
                self.redirect(f"/frame-gallery?output={output}")
                return

            if self.path == "/workspace-export":
                self.export_post(data)
                return

            if self.path in ("/verify-original", "/reconnect-original"):
                self.reconnect_original(data)
                return

            # Old tabs and job history can still reference an OCR file ID.
            # Editing a specific saved output must retain its actual owner.
            if "file_id" in data and self.path in {
                "/add-selected-to-workspace", "/add-to-workspace", "/add-to-workspaces",
                "/batch-preview", "/batch-start", "/set-item-review-status",
                "/process-pdf", "/reanalyze-pdf", "/custom-extraction",
            }:
                with connect() as db:
                    data["file_id"] = [str(fid) for fid in archive_items.original_ids(db, data["file_id"])]

            if (managed_engine.intel_trial() or local_ai.active.provider == "builtin") and (self.path.startswith(("/process-", "/reanalyze-"))
                                                 or self.path in ("/batch-start", "/custom-extraction")):
                problem = setup_problem(self.path, data)
                if problem:
                    self.page(f'<h1>Processing unavailable</h1><p>{esc(problem)} Nothing was queued.</p>'
                              '<p><a href="/models">Open Model Manager</a> · '
                              '<a href="/settings#local-ai">Check Local AI</a></p>', 409)
                    return

            if self.path == "/move-to-top":
                try:
                    rid = int(data["run_id"][0])
                    with connect() as db:
                        order = jobs_ui.promote(db, rid)
                    PROCESSING_LOCK.prioritize(order)
                except (KeyError, ValueError):
                    self.page('<h1>Job no longer waiting</h1><p>The queue was unchanged.</p><a href="/processing">Review processing</a>', 409)
                    return
                self.redirect(f"/processing#job-{rid}")
                return

            if self.path == "/cancel-queued":
                scope = data.get("scope", ["all"])[0]
                try:
                    with connect() as db:
                        ids = [row["id"] for row in jobs_ui.waiting(db, scope)]
                        history.check(DB, ids, scope, "cancel-queue", data["queue_signature"][0])
                        empty = jobs_ui.cancel(db, ids, now(), scope)
                except (KeyError, ValueError):
                    self.page('<h1>Queue changed</h1><p>Nothing was cancelled.</p><a href="/processing">Review processing</a>', 409)
                    return
                # Draining a paused gate is safe only when no waiting work remains.
                if empty:
                    PROCESSING_LOCK.drain_cancelled()
                self.redirect("/processing")
                return

            if self.path == "/save-prompt":
                try:
                    with connect() as db:
                        payload = {"prompts": custom_extraction.library(db, data.get("name", [""])[0].strip(),
                                                                       data.get("instructions", [""])[0].strip())}
                except ValueError as error:
                    payload = {"error": str(error)}
                content = json.dumps(payload).encode()
                self.send_response(400 if "error" in payload else 200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if self.path == "/custom-extraction":
                file_id = int(data["file_id"][0])
                with connect() as db:
                    run_id = custom_extraction.queue(db, file_id, data.get("model", [""])[0].strip(),
                                                    data.get("prompt", [""])[0].strip(),
                                                    data.get("video_source", []) if "choose_sources" in data else None,
                                                    data.get("source_version", ["edited"])[0])
                worker = threading.Thread(target=run_serial_job,
                                          args=(custom_extraction.run, connect, now, run_id), daemon=True)
                try:
                    start_worker(worker, [run_id])
                except RuntimeError as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?",
                                   (now(), str(error), run_id))
                    raise ValueError("Could not start extraction.") from error
                self.redirect("/processing")
                return

            if self.path in ("/pause-processing", "/resume-processing"):
                if self.path == "/pause-processing":
                    PROCESSING_LOCK.pause()
                else:
                    PROCESSING_LOCK.resume()
                self.redirect("/processing")
                return

            if self.path == "/choose-inbox-folder":
                previous_folder = data.get("folder", [str(TEST_INBOX)])[0]
                try:
                    result = subprocess.run(
                        ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choose a folder to scan")'],
                        capture_output=True, text=True, timeout=300,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise ValueError("Could not open the macOS folder chooser. Enter the folder path instead.") from error
                if result.returncode:
                    if "-128" in result.stderr:
                        self.redirect("/inbox?" + urlencode({"folder": previous_folder}))
                        return
                    raise ValueError("The macOS folder chooser did not open. Enter the folder path instead.")
                chosen = validated_folder(result.stdout)
                self.redirect("/inbox?" + urlencode({"folder": str(chosen)}))
                return

            if self.path == "/set-item-review-status":
                file_id = int(data["file_id"][0])
                status = data.get("review_status", [""])[0]
                if status not in REVIEW_LABELS:
                    raise ValueError("Choose a valid review status.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if not db.execute("SELECT 1 FROM files WHERE id=?", (file_id,)).fetchone():
                        raise ValueError("The archive item no longer exists.")
                    db.execute("""INSERT INTO archive_item_reviews(file_id,status,updated_utc)
                                  VALUES(?,?,?) ON CONFLICT(file_id) DO UPDATE SET
                                  status=excluded.status,updated_utc=excluded.updated_utc""",
                               (file_id,status,now()))
                    # Existing media processors use card review_status to protect
                    # reviewed work. Keep original and OCR card flags in sync.
                    db.execute("""UPDATE cards SET review_status=? WHERE file_id=? OR file_id IN
                                  (SELECT derivative_file_id FROM derivatives
                                   WHERE source_file_id=? AND kind='ocr_pdf')""",
                               (status,file_id,file_id))
                params = {"id": file_id}
                for key in ("q", "type", "workspace", "processing"):
                    if data.get(key):
                        params[key] = data[key][0]
                if data.get("no_sections") == ["1"]:
                    params["no_sections"] = "1"
                if data.get("recent", [""])[0] == "1":
                    params["recent"] = "1"
                self.redirect("/?" + urlencode(params))
                return

            if self.path == "/save-analysis-edit":
                file_id = int(data["file_id"][0])
                record_id = int(data["record_id"][0])
                kind = data.get("kind", [""])[0]
                content = data.get("analysis_text", [""])[0]
                version = data.get("version", [""])[0]
                if kind not in ("output", "pdf_card"):
                    raise ValueError("Unknown analysis type.")
                if len(content.encode("utf-8")) > 10_000_000:
                    raise ValueError("Analysis text exceeds the 10 MB editing limit.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    output = load_saved_analysis(db,file_id,kind,record_id)
                    if not output:
                        raise ValueError("The analysis is no longer available for this item.")
                    current = output["edited_text"] if output["edited_text"] is not None else output["original_text"]
                    if card_version(current) != version:
                        self.page(f"""<section class="panel"><h1>Analysis changed</h1>
<p>The analysis was changed after you opened it. Your edit was not saved; copy your text below before returning.</p>
<textarea rows="20" style="width:100%" readonly>{esc(content)}</textarea>
<p><a href="{esc(analysis_url(file_id,kind,record_id))}">Return to analysis</a></p></section>""", 409)
                        return
                    if kind == "output":
                        db.execute("""INSERT INTO analysis_output_edits(output_id,source_file_id,edited_text,edited_utc)
                             VALUES(?,?,?,?) ON CONFLICT(output_id) DO UPDATE SET
                             edited_text=excluded.edited_text,edited_utc=excluded.edited_utc""", (record_id,file_id,content,now()))
                    else:
                        db.execute("""INSERT INTO analysis_pdf_card_edits(source_file_id,card_file_id,edited_text,edited_utc)
                             VALUES(?,?,?,?) ON CONFLICT(source_file_id,card_file_id) DO UPDATE SET
                             edited_text=excluded.edited_text,edited_utc=excluded.edited_utc""", (file_id,record_id,content,now()))
                self.redirect(analysis_url(file_id,kind,record_id))
                return

            if self.path == "/save-card":
                source_id = int(data["source_id"][0])
                card_id = int(data["card_id"][0])
                card_text = data.get("card_text", [""])[0]
                version = data.get("version", [""])[0]

                return_url = archive_url(source_id, archive_context(data))
                try:
                    with connect() as db:
                        save_card(db, source_id, card_id, card_text, version, now())
                except CardConflictError:
                    self.page(f"""
<section class="panel">
<h1>Card changed</h1>
<p>The card was changed after you opened it. Your edit was not saved.
Copy your text below before returning to the item.</p>
<textarea rows="20" style="width:100%" readonly>{esc(card_text)}</textarea>
<p><a href="{esc(return_url)}">Return to item</a></p>
</section>
""", 409)
                    return

                self.redirect(return_url)
                return

            if self.path == "/batch-preview":
                raw_ids = data.get("file_id", [])
                if not raw_ids:
                    raise ValueError("Select at least one archive item.")
                file_ids = list(dict.fromkeys(int(value) for value in raw_ids))
                with connect() as db:
                    files = db.execute("""SELECT f.id,f.filename,f.media_type FROM json_each(?) j
                                          LEFT JOIN files f ON f.id=j.value ORDER BY j.key""",
                                       (json.dumps(file_ids),)).fetchall()
                    detailed = data.get("detailed_batch") == ["1"]
                    if detailed:
                        candidates = archive_items.detailed_candidates(db)
                    else:
                        video_workload = video_options.workloads(db, file_ids)
                media_types = {row["media_type"] for row in files if row["id"] is not None}
                prefs = processing_defaults()
                if detailed:
                    eligible = [fid for fid in file_ids if fid in candidates]
                    context = archive_context(data)
                    context["workspace"] = data.get("workspace_filter", ["all"])[0]
                    back = esc("/?" + urlencode(context))
                    rows = "".join(f'<li>{esc(row["filename"] or "Unavailable item")}'
                                   f'{" · Skip" if row["id"] not in candidates else ""}</li>' for row in files)
                    body = f"""<section class="panel"><h1>Detailed document analysis</h1>
<p><strong>{len(eligible)} eligible out of {len(file_ids)} selected</strong></p>
<p>Each document gets fresh section summaries and a final analysis. Existing cards, edits, review status and earlier analyses stay unchanged. Your default mode stays the same.</p>
<p>Documents with saved sections or active jobs are skipped. Files are checked again when you start the batch.</p>
<details{" open" if len(files) <= 50 else ""}><summary>Review selected documents</summary><ul>{rows}</ul></details>"""
                    if eligible:
                        hidden = "".join(f'<input type="hidden" name="file_id" value="{fid}">' for fid in eligible)
                        body += f"""<form method="post" action="/batch-start">{hidden}
<input type="hidden" name="detailed_batch" value="1">
<label>Document and PDF model <input class="lm-model-input" data-purpose="text" name="pdf_model" value="{esc(prefs['text'])}" required></label>
{pdf_fallback.controls(prefs['vision']) if "pdf" in media_types else ""}
<p><button type="submit">Start Detailed batch ({len(eligible)})</button></p></form>"""
                    self.page(body + f'<p><a href="{back}">Return to filtered results</a></p></section>')
                    return
                audio_fields = f"""<h2>Standalone audio</h2>
<p><label>Transcription model <input name="audio_whisper" value="{esc(prefs['whisper'])}" required></label></p>
<p><label>Summary model <input class="lm-model-input" data-purpose="text" name="audio_summary" value="{esc(prefs['text'])}" required></label></p>"""
                rows = ''.join(
                    f'<li>{esc(row["filename"])} — {esc(row["media_type"])}</li>' if row["id"] is not None else '<li>Item no longer exists.</li>'
                    for row in files
                )
                hidden = ''.join(f'<input type="hidden" name="file_id" value="{fid}">' for fid in file_ids)
                self.page(f"""
<section class="panel"><h1>Prepare mixed batch</h1>
<p>Files run one at a time. By default, files with existing analyses are skipped and saved video stages are reused.</p>
<details{" open" if len(files) <= 50 else ""}><summary>Review {len(files)} selected items</summary><ul>{rows}</ul></details>
<form method="post" action="/batch-start">{hidden}
<label>Batch mode <select name="batch_mode">
<option value="missing">Process missing analyses</option>
<option value="fresh">Run fresh analyses</option>
<option value="custom">Custom extraction</option>
</select></label>
<p class="warning" id="fresh-warning" hidden>Fresh analysis repeats selected stages, including expensive video work. Existing cards and analysis history are preserved.</p>
<fieldset id="standard-batch"><legend>Processing settings</legend>
<p{" hidden" if not media_types.intersection({"pdf","document"}) else ""}><label>Document and PDF model <input class="lm-model-input" data-purpose="text" name="pdf_model" value="{esc(prefs['text'])}" required></label></p>
<p{" hidden" if "image" not in media_types else ""}><label>Image model <input class="lm-model-input" data-purpose="vision" name="image_model" value="{esc(prefs['vision'])}" required></label></p>
{document_analysis.controls(prefs, pdf="pdf" in media_types, documents="document" in media_types) if media_types.intersection({"pdf","document"}) else ""}
{pdf_fallback.controls(prefs['vision']) if "pdf" in media_types else ""}
{video_controls_html({},batch=True,workload=video_workload, preferences=prefs) if "video" in media_types else ""}
{audio_fields if "audio" in media_types else ""}
</fieldset>
<fieldset id="custom-batch" hidden disabled><legend>Custom extraction</legend>
<p>Apply the same instructions to each file. Audio and video use saved transcripts or frame descriptions. Files without usable inputs are skipped.</p>
<p{" hidden" if not media_types - {"image"} else ""}><label>Text model <input class="lm-model-input" data-purpose="text" name="extraction_text" value="{esc(prefs['text'])}" required></label></p>
<p{" hidden" if "image" not in media_types else ""}><label>Vision model <input class="lm-model-input" data-purpose="vision" name="extraction_vision" value="{esc(prefs['vision'])}" required></label></p>
<label>Saved media sources <select name="extraction_version"><option value="edited">Use edits when available</option><option value="original">Original machine text only</option></select></label>
<p><label for="batch-prompt">Extraction instructions</label></p>
<textarea id="batch-prompt" name="prompt" rows="5" maxlength="4000" required style="width:100%"></textarea>
</fieldset>
<p><button type="submit">Start batch</button> <a href="/">Cancel</a></p>
</form><p class="muted">Video choices apply only to videos. Other file types use their own processing settings.</p>
</section>
""")
                return

            if self.path == "/batch-start":
                ids = [int(value) for value in data.get("file_id", [])]
                settings = {
                    'pdf_model': data.get('pdf_model',[""])[0].strip(),
                    'image_model': data.get('image_model',[""])[0].strip(),
                    'audio_whisper': data.get("audio_whisper",data.get("whisper_model",[""]))[0].strip(),
                    'audio_summary': data.get("audio_summary",data.get("summary_model",[""]))[0].strip(),
                }
                types = batch_types(ids)
                if data.get("detailed_batch") == ["1"]:
                    if types - {"document", "pdf"} or "page_action" in data:
                        raise ValueError("Select whole documents or PDFs for Detailed analysis.")
                    data.update(batch_mode=["fresh"], document_mode=["detailed"])
                    settings["missing_sections_only"] = True
                mode = data.get("batch_mode", ["missing"])[0]
                if mode not in ("missing", "fresh", "custom"):
                    raise ValueError("Choose a batch mode.")
                if mode == "custom":
                    settings = {key: data.get(key, [""])[0].strip() for key in ("prompt", "extraction_text", "extraction_vision")}
                    settings["extraction_version"] = data.get("extraction_version", ["edited"])[0]
                    if not 1 <= len(settings["prompt"]) <= 4000 or settings["extraction_version"] not in ("edited","original"):
                        raise ValueError("Check the extraction instructions and source version.")
                    for kind in types:
                        if not 1 <= len(settings["extraction_vision" if kind == "image" else "extraction_text"]) <= 200:
                            raise ValueError("Enter a model for each selected file type.")
                else:
                    for kind, keys in {"audio":["audio_whisper","audio_summary"],"image":["image_model"],"pdf":["pdf_model"],"document":["pdf_model"]}.items():
                        if kind in types and any(not settings[k] or len(settings[k]) > 200 for k in keys):
                            raise ValueError("Enter valid model identifiers.")
                    if types.intersection({"pdf", "document"}):
                        settings["document_mode"] = requested_document_mode(data, pdf="pdf" in types)
                    if "pdf" in types:
                        settings.update(pdf_fallback.parse(data))
                    if "video" in types:
                        settings.update(video_choices(data, "", batch=True))
                settings["batch_mode"] = mode
                batch_id, results = enqueue_batch(DB, ids, TEST_INBOX, {'pdf','image','video','audio','document'}, settings)
                if any(result.get('run_id') for result in results):
                    try:
                        thread = threading.Thread(
                            target=run_batch, args=(DB,batch_id,dispatch_batch_item,PROCESSING_LOCK), daemon=True
                        )
                        start_worker(thread, [r["run_id"] for r in results if r.get("run_id")])
                    except Exception as error:
                        with connect() as db:
                            db.execute("UPDATE interface_batches SET status='failed',finished_utc=? WHERE id=?", (now(),batch_id))
                            db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                                          WHERE id IN (SELECT run_id FROM interface_batch_items WHERE batch_id=?)
                                            AND status='queued'""", (now(),str(error),batch_id))
                        raise
                self.redirect(f'/batch-status?id={batch_id}')
                return

            if self.path == "/open-document":
                file_id = int(data["file_id"][0])
                version = data.get("version", [""])[0]

                with connect() as db:
                    original = db.execute(
                        "SELECT path, media_type, sha256 FROM files WHERE id=?",
                        (file_id,),
                    ).fetchone()

                    if not original or original["media_type"] not in ("pdf", "image", "video", "audio", "document"):
                        raise ValueError("Select a registered document, image, audio or video file.")

                    if version == "original":
                        target = original["path"]
                    elif version == "ocr":
                        if original["media_type"] != "pdf":
                            raise ValueError("OCR copies are available only for PDFs.")
                        derivative = db.execute(
                            """SELECT f.path FROM derivatives d
                               JOIN files f ON f.id=d.derivative_file_id
                               WHERE d.source_file_id=? AND d.kind='ocr_pdf'
                               ORDER BY d.id DESC LIMIT 1""",
                            (file_id,),
                        ).fetchone()
                        if not derivative:
                            raise ValueError("No OCR copy is linked to this document.")
                        target = derivative["path"]
                    else:
                        raise ValueError("Unknown document version.")

                try:
                    document = Path(target).resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError("The source file could not be found.") from error

                if not document.is_file():
                    raise ValueError("The source file is unavailable.")
                if version == "ocr" and document.suffix.lower() != ".pdf":
                    raise ValueError("The linked OCR copy is not a PDF.")

                if data.get("preview") == ["1"]:
                    if version != "original" or original["media_type"] != "document" or document.suffix.lower() not in (".md", ".markdown", ".txt"):
                        raise ValueError("Choose a registered Markdown or plain text file.")
                    try:
                        with document.open("rb") as stream:
                            raw = stream.read(text_documents.LIMIT + 1)
                    except OSError as error:
                        raise ValueError("Cannot read this file. Check its location and permissions.") from error
                    if len(raw) > text_documents.LIMIT:
                        raise ValueError("Use Open original for files larger than 64 MiB.")
                    if hashlib.sha256(raw).hexdigest() != original["sha256"]:
                        raise ValueError("File changed since registration. Check the original in Finder.")
                    try:
                        content = raw.decode("utf-16" if raw.startswith((bytes.fromhex("fffe"), bytes.fromhex("feff"))) else "utf-8-sig")
                    except UnicodeError as error:
                        raise ValueError("Cannot display this encoding. Try Open original.") from error
                    self.page(f"""<section class="panel"><h1>{esc(document.name)}</h1>
<p>Read-only text preview · Return to the original tab to continue.</p>
<pre style="white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.6">{esc(content)}</pre></section>""")
                    return
                reveal = version == "original" and data.get("reveal") == ["yes"]
                command = ["open", "-R"] if reveal else ["open"]
                try:
                    subprocess.run([*command, str(document)], check=True, timeout=15)
                except (OSError, subprocess.SubprocessError) as error:
                    if reveal:
                        raise ValueError(f"Could not show the file in Finder. Location: {document}") from error
                    raise ValueError("The file could not be opened in its default app.") from error
                params = {"id": file_id}
                for key in ("q", "type", "review", "workspace", "processing"):
                    value = data.get(key, [""])[0]
                    if value:
                        params[key] = value
                if data.get("no_sections") == ["1"]:
                    params["no_sections"] = "1"
                if data.get("recent", [""])[0] == "1":
                    params["recent"] = "1"
                self.redirect("/?" + urlencode(params))
                return

            if self.path == "/process-video" and data.get("fresh") == ["1"]:
                self.path = "/reanalyze-media"
                data["kind"] = ["video"]
            if self.path == "/reanalyze-media":
                file_id = int(data["file_id"][0])
                kind = data.get("kind", [""])[0]
                if kind not in ("video", "audio"):
                    raise ValueError("Select a video or audio file.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT path,media_type,sha256 FROM files WHERE id=?", (file_id,)).fetchone()
                    if not row or row["media_type"] != kind:
                        raise ValueError("Select a registered " + kind + " file.")
                    try:
                        source = Path(row["path"]).resolve(strict=True)
                    except (OSError, RuntimeError) as error:
                        raise ValueError("The original " + kind + " is unavailable.") from error
                    if not source.is_file():
                        raise ValueError("The original " + kind + " is unavailable.")
                    previous = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=?", (file_id,kind+'_summary')).fetchone()
                    if not previous and not (kind == "video" and video_options.available(db, file_id)):
                        raise ValueError("Run the first analysis before reanalysis.")
                    active = db.execute("SELECT id FROM processing_runs WHERE file_id=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", (file_id,)).fetchone()
                    if active:
                        raise ValueError("A processing job is already active for this item.")
                    if kind == 'video':
                        settings = video_options.plan(db, file_id, video_choices(data, row["sha256"]), fresh=True)
                        model = video_options.primary(settings)
                    else:
                        settings = make_audio_settings(row["sha256"],data.get("whisper",[""])[0],data.get("summary",[""])[0])
                        model = settings['whisper_model']
                    run_id = db.execute("INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json) VALUES(?,?,?,?,'queued',?)", (file_id,kind+'_reanalysis',kind+'_processing',model,json.dumps(settings,sort_keys=True))).lastrowid
                try:
                    thread = threading.Thread(target=run_serial_job,args=(run_media_reanalysis,run_id,file_id,source,kind,settings),daemon=True)
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
                    raise
                self.page(f'<h1>{esc(kind.title())} reanalysis started</h1><p>Job {run_id} is running in the background. The working card is unchanged.</p><p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to item</a></p>')
                return

            if self.path == "/reanalyze-pdf":
                file_id = int(data["file_id"][0])
                model = data.get("model", [""])[0].strip()
                if not model or len(model) > 200:
                    raise ValueError("Enter a valid text model identifier.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT path,media_type FROM files WHERE id=?", (file_id,)).fetchone()
                    if not row or row["media_type"] != "pdf":
                        raise ValueError("Select a registered PDF.")
                    try:
                        source = Path(row["path"]).resolve(strict=True)
                    except (OSError, RuntimeError) as error:
                        raise ValueError("The original PDF is unavailable.") from error
                    if not source.is_file():
                        raise ValueError("The original PDF is unavailable.")
                    existing = db.execute("""SELECT 1 FROM cards c WHERE c.original_ai_card IS NOT NULL
                        AND (c.generated_utc IS NOT NULL OR c.model_id IS NOT NULL)
                        AND (c.file_id=? OR c.file_id IN (SELECT derivative_file_id FROM derivatives WHERE source_file_id=? AND kind='ocr_pdf')) LIMIT 1""", (file_id,file_id)).fetchone()
                    if not existing:
                        raise ValueError("Run the first PDF analysis before reanalysis.")
                    active = db.execute("SELECT id FROM processing_runs WHERE file_id=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", (file_id,)).fetchone()
                    if active:
                        raise ValueError("A processing job is already active for this item.")
                    config = {"document_mode": requested_document_mode(data)}
                    run_id = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                                         VALUES(?,'pdf_reanalysis','pdf_pipeline',?,'queued',?)""",
                                        (file_id,model,json.dumps(config))).lastrowid
                try:
                    thread = threading.Thread(target=run_serial_job,args=(run_pdf_reanalysis,run_id,file_id,source,model),daemon=True)
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
                    raise
                self.page(f'<h1>PDF reanalysis started</h1><p>Job {run_id} is running in the background. The working card is unchanged.</p><p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to PDF</a></p>')
                return

            if self.path == "/reanalyze-image":
                file_id = int(data["file_id"][0])
                model = data.get("model", [""])[0].strip()
                if not model or len(model) > 200:
                    raise ValueError("Enter a valid vision model identifier.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT path,media_type FROM files WHERE id=?", (file_id,)).fetchone()
                    if not row or row["media_type"] != "image":
                        raise ValueError("Select a registered image.")
                    try:
                        source = Path(row["path"]).resolve(strict=True)
                    except (OSError, RuntimeError) as error:
                        raise ValueError("The original image is unavailable.") from error
                    if not source.is_file():
                        raise ValueError("The original image is unavailable.")
                    existing = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='image_analysis'", (file_id,)).fetchone()
                    if not existing:
                        raise ValueError("Run the first image analysis before reanalysis.")
                    active = db.execute("SELECT id FROM processing_runs WHERE file_id=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", (file_id,)).fetchone()
                    if active:
                        raise ValueError("A processing job is already active for this item.")
                    cursor = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status)
                                           VALUES(?,'image_reanalysis','image_processing',?,'queued')""", (file_id,model))
                    run_id = cursor.lastrowid
                try:
                    thread = threading.Thread(target=run_serial_job,args=(run_image_reanalysis,run_id,file_id,source,model),daemon=True)
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
                    raise
                self.page(f'<h1>Image reanalysis started</h1><p>Job {run_id} is running in the background. The working card is unchanged.</p><p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to image</a></p>')
                return

            if self.path == "/process-image":
                file_id = int(data["file_id"][0])
                model = data.get("model", [""])[0].strip()
                if not model or len(model) > 200:
                    raise ValueError("Enter a valid vision model identifier.")

                with connect() as db:
                    row = db.execute(
                        "SELECT path, media_type FROM files WHERE id=?", (file_id,)
                    ).fetchone()
                if not row or row["media_type"] != "image":
                    raise ValueError("Select a registered image.")
                try:
                    source = Path(row["path"]).resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError("The registered image could not be found.") from error
                if not source.is_file():
                    raise ValueError("The registered image is unavailable.")


                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    completed = db.execute(
                        "SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='image_analysis'",
                        (file_id,),
                    ).fetchone()
                    active = db.execute(
                        """SELECT id FROM processing_runs WHERE file_id=?
                           AND job_type IN ('image_interface','image_reanalysis') AND status IN ('queued', 'running')
                           ORDER BY id DESC LIMIT 1""", (file_id,),
                    ).fetchone()
                    if not completed and not active:
                        cursor = db.execute(
                            """INSERT INTO processing_runs
                               (file_id, job_type, tool, model_id, status)
                               VALUES (?, 'image_interface', 'image_processing', ?, 'queued')""",
                            (file_id, model),
                        )
                        run_id = cursor.lastrowid
                    else:
                        run_id = None

                if completed:
                    self.page(f"""<section class="panel"><h1>Image already analyzed</h1>
<p>Its existing analysis is available on the item page.</p>
<p><a href="/?id={file_id}">Return to image</a></p></section>""")
                    return
                if active:
                    self.page(f"""<section class="panel"><h1>Image job already active</h1>
<p>Job {active["id"]} is queued or running.</p>
<p><a href="/processing">View processing</a></p></section>""")
                    return

                try:
                    thread = threading.Thread(
                        target=run_serial_job,
                        args=(run_image_job, DB, file_id, source, run_id, model), daemon=True,
                    )
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute(
                            """UPDATE processing_runs SET status='failed', finished_utc=?,
                               error_text=? WHERE id=?""", (now(), str(error), run_id),
                        )
                    raise

                self.page(f"""<section class="panel"><h1>Image job started</h1>
<p>Job {run_id} was started in the background. You can continue browsing.</p>
<p><a href="/processing">View processing activity</a> ·
<a href="/?id={file_id}">Return to image</a></p></section>""")
                return

            if self.path == "/process-video":
                file_id = int(data["file_id"][0])
                with connect() as db:
                    source_row = db.execute(
                        "SELECT path,media_type,sha256 FROM files WHERE id=?", (file_id,)
                    ).fetchone()
                if not source_row or source_row["media_type"] != "video":
                    raise ValueError("Select a registered video.")
                try:
                    source = Path(source_row["path"]).resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError("The registered video could not be found.") from error
                if not source.is_file():
                    raise ValueError("The registered video is unavailable.")

                settings = video_choices(data, source_row["sha256"])
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('queued','running')", (file_id,)).fetchone():
                        raise ValueError("A job is already active for this item.")
                    settings = video_options.plan(db, file_id, settings)
                    video_options.remember(db, file_id, settings, now())
                    run_id = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                                      VALUES(?,'video_interface','video_processing',?,'queued',?)""",
                                      (file_id,video_options.primary(settings),json.dumps(settings))).lastrowid
                frame_dir = frame_root() / str(file_id)
                try:
                    thread = threading.Thread(
                        target=run_serial_job, args=(run_video_job,DB,file_id,source,run_id,settings,frame_dir), daemon=True
                    )
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?",
                                   (now(), str(error), run_id))
                    raise
                self.page(f'<h1>Video job started</h1><p>Job {run_id} is running in the background.</p><p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to video</a></p>')
                return

            if self.path == "/process-audio":
                file_id = int(data["file_id"][0])
                with connect() as db:
                    source_row = db.execute('SELECT path,media_type,sha256 FROM files WHERE id=?', (file_id,)).fetchone()
                if not source_row or source_row['media_type'] != 'audio':
                    raise ValueError('Select a registered audio file.')
                try:
                    source = Path(source_row['path']).resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError('The registered audio file could not be found.') from error
                if not source.is_file():
                    raise ValueError('The registered audio is unavailable.')
                settings = make_audio_settings(source_row['sha256'], data.get('whisper',[''])[0], data.get('summary',[''])[0])
                settings_json = json.dumps(settings,sort_keys=True)
                with connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute("""CREATE TABLE IF NOT EXISTS audio_interface_configs (
                        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                        settings_json TEXT NOT NULL, created_utc TEXT NOT NULL)""")
                    active = db.execute("""SELECT id FROM processing_runs WHERE file_id=?
                                          AND job_type IN ('audio_interface','audio_reanalysis') AND status IN ('queued','running')
                                          ORDER BY id DESC LIMIT 1""", (file_id,)).fetchone()
                    completed = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='audio_summary'", (file_id,)).fetchone()
                    if not active and not completed:
                        saved = db.execute('SELECT settings_json FROM audio_interface_configs WHERE file_id=?', (file_id,)).fetchone()
                        partial = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='audio_transcript'", (file_id,)).fetchone()
                        if partial and (not saved or saved['settings_json'] != settings_json):
                            raise ValueError('Existing partial audio analysis uses different or unknown settings. Retry with the original settings.')
                        db.execute("""INSERT INTO audio_interface_configs(file_id,settings_json,created_utc)
                                      VALUES(?,?,?) ON CONFLICT(file_id) DO UPDATE SET settings_json=excluded.settings_json""",
                                   (file_id,settings_json,now()))
                        cursor = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                                               VALUES(?,'audio_interface','audio_processing',?,'queued',?)""",
                                            (file_id,settings['whisper_model'],settings_json))
                        run_id = cursor.lastrowid
                    else:
                        run_id = None
                if active:
                    self.page(f'<h1>Audio job already active</h1><p>Job {active["id"]} is queued or running.</p><p><a href="/processing">View processing</a></p>')
                    return
                if completed:
                    self.page(f'<h1>Audio already analyzed</h1><p><a href="/?id={file_id}">Return to audio</a></p>')
                    return
                try:
                    thread = threading.Thread(target=run_serial_job,args=(run_audio_job,DB,file_id,source,run_id,settings),daemon=True)
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
                    raise
                self.page(f'<h1>Audio job started</h1><p>Job {run_id} is running in the background.</p><p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to audio</a></p>')
                return

            if self.path == "/discard-document-checkpoint":
                file_id, owner = int(data["file_id"][0]), int(data["resume_document"][0])
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    info = checkpoints.overview(db, owner, file_id)
                    if not info or info["status"] not in ("failed", "interrupted") or checkpoints.recovered(db, owner, file_id):
                        raise ValueError("This checkpoint is no longer available for removal.")
                    if db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('queued','running')", (file_id,)).fetchone():
                        raise ValueError("Wait for the active job before discarding its checkpoint.")
                    checkpoints.clear(db, owner)
                self.redirect("/processing?tab=failed")
                return

            if self.path == "/process-document":
                file_id = int(data["file_id"][0])
                model = data.get("model", [""])[0].strip()
                if not model or len(model) > 200:
                    raise ValueError("Enter a valid text model.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if not db.execute("SELECT 1 FROM files WHERE id=? AND media_type='document'", (file_id,)).fetchone():
                        raise ValueError("Select a text or Word document.")
                    if db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('queued','running')", (file_id,)).fetchone():
                        raise ValueError("A job is already active for this item.")
                    config = {"document_mode": requested_document_mode(data, pdf=False)}
                    if "resume_document" in data:
                        owner = int(data["resume_document"][0])
                        _, section_model = checkpoints.load(db, owner, file_id)
                        saved = db.execute("SELECT settings_json FROM processing_runs WHERE id=?", (owner,)).fetchone()[0]
                        config.update(resume_document=owner, section_model=section_model,
                                      document_mode=json.loads(saved or "{}").get("document_mode", "quick"))
                        if local_ai.active.provider == "builtin" and data.get("model_default") == ["1"]:
                            config["response_limits"] = model_responses.limits(dict(processing_defaults(), reasoning="default"))
                    run_id = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                                         VALUES(?,'document_interface','text_documents',?,'queued',?)""",
                                        (file_id, model, json.dumps(config))).lastrowid
                try:
                    start_worker(threading.Thread(target=run_serial_job, args=(text_documents.run,connect,now,run_id), daemon=True), [run_id])
                except RuntimeError as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?",
                                   (now(), str(error),run_id))
                    raise ValueError("Could not start the document worker.") from error
                self.redirect("/processing")
                return

            if self.path == "/process-pdf":
                file_id = int(data["file_id"][0])
                fallback = pdf_fallback.parse(data)
                if not fallback.get("pdf_pages"):
                    fallback["document_mode"] = requested_document_mode(data)
                model = data.get("pdf_model_single", [processing_defaults()["text"]])[0].strip()
                if fallback.get("pdf_pages"):
                    model = "Tesseract" if fallback["pdf_fallback"] == "contrast" else fallback["pdf_vision"]
                if not model or len(model) > 200:
                    raise ValueError("Enter a valid text model identifier.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT path,media_type FROM files WHERE id=?", (file_id,)).fetchone()
                    if not row or row["media_type"] != "pdf":
                        raise ValueError("Select a registered PDF.")
                    try:
                        source = Path(row["path"]).resolve(strict=True)
                    except (OSError, RuntimeError) as error:
                        raise ValueError("The registered PDF original is unavailable. Refresh after restoring it.") from error
                    if not source.is_file():
                        raise ValueError("The registered PDF original is unavailable. Refresh after restoring it.")
                    active = db.execute("""SELECT id,status FROM processing_runs WHERE file_id=?
                                           AND status IN ('queued','running') ORDER BY id DESC LIMIT 1""", (file_id,)).fetchone()
                    if active:
                        run_id, repeat = active["id"], None
                    else:
                        repeat = bool(fallback.get("pdf_pages")) or pdf_has_saved_work(db, file_id)
                        job_type = 'pdf_reanalysis' if repeat else 'pdf_interface'
                        run_id = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                                               VALUES(?,?,'pdf_pipeline',?,'queued',?)""", (file_id,job_type,model,json.dumps(fallback))).lastrowid
                if repeat is None:
                    self.page(f"""<section class="panel"><h1>PDF processing already active</h1>
<p>Job {run_id} is already queued or running for this document.</p>
<p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to document</a></p></section>""")
                    return
                try:
                    worker = run_pdf_reanalysis if repeat else run_pdf_job
                    worker_args = (run_id,file_id,source,model) if repeat else (run_id,source,model)
                    thread = threading.Thread(target=run_serial_job,args=(worker,*worker_args),daemon=True)
                    start_worker(thread, [run_id])
                except Exception as error:
                    with connect() as db:
                        db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?", (now(),str(error),run_id))
                    raise
                result_note = (
                    "When complete, the new result will be under Saved analyses. Your working card and review status will remain unchanged."
                    if repeat else "The first analysis will create a working card when complete."
                )
                self.page(f"""<section class="panel"><h1>PDF analysis queued</h1>
<p>Job {run_id} was queued. {esc(result_note)}</p>
<p><a href="/processing">View processing</a> · <a href="/?id={file_id}">Return to document</a></p></section>""")
                return

            if self.path == "/reveal-held-file":
                path = Path(data["path"][0])
                try:
                    history.check(DB, None, path, "held-file", data["token"][0])
                except ValueError as error:
                    raise ValueError("The scan expired. Reopen the Inbox and rescan.") from error
                if not path.is_file():
                    raise ValueError("The held file is unavailable. Return to the Inbox and rescan.")
                try:
                    subprocess.run(["open", "-R", str(path)], check=True, timeout=10)
                except (OSError, subprocess.SubprocessError) as error:
                    raise ValueError(f"Could not show the file in Finder. Location: {path}") from error
                self.send_response(204)
                self.end_headers()
                return

            if self.path == "/register-inbox":
                if data.get("database") != [str(DB)]:
                    raise ValueError("The active database changed or the scan is out of date. Reopen the Inbox before registering.")
                process_names = data.get("process_filename", [])
                process_set = set(process_names)
                names = list(dict.fromkeys(data.get("filename", []) + process_names))
                if not names:
                    self.page(
                        '<h1>No files selected</h1>'
                        '<p><a href="/inbox">Return to Inbox</a></p>',
                        400,
                    )
                    return

                # Re-scan the selected folder and compare with the displayed snapshot.
                folder_text = data.get("folder", [str(TEST_INBOX)])[0].strip()
                selected_folder = validated_folder(folder_text)
                snapshot = {}
                for raw in data.get("scan_item", []):
                    item = json.loads(raw)
                    if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("sha256"), str):
                        raise ValueError("Invalid scan snapshot; refresh the folder.")
                    if item["name"] in snapshot:
                        raise ValueError("Duplicate scan entry; refresh the folder.")
                    snapshot[item["name"]] = item["sha256"]
                requested = set(names)
                if any(Path(name).name != name for name in requested):
                    raise ValueError("Invalid filename")

                plan = make_plan(selected_folder, DB)
                selected = [
                    item for item in plan["items"]
                    if Path(item["path"]).name in requested
                    and item["status"] == "new"
                ]
                if len(selected) != len(requested):
                    raise ValueError(
                        "A selected file is missing, changed, or no longer new. "
                        "Return to the Inbox and review its status."
                    )

                if any(snapshot.get(Path(item["path"]).name) != item["sha256"] for item in selected):
                    raise ValueError("A selected file changed since the folder was displayed. Refresh and review it.")
                plan["items"] = selected
                with tempfile.TemporaryDirectory(prefix="archive-inbox-") as folder:
                    modules = load_media_modules(
                        BACKEND / "inbox_registration_sources.zip",
                        Path(folder),
                    )
                    results = apply_plan(plan, modules)

                lines = "".join(
                    f'<li>{esc(Path(result["path"]).name)} — '
                    f'{esc(result["status"])}</li>'
                    for result in results
                )
                process_ids = list(dict.fromkeys(
                    result["id"] for result in results
                    if Path(result["path"]).name in process_set and result.get("id")
                ))
                process_form = ""
                if process_ids:
                    hidden = ''.join(f'<input type="hidden" name="file_id" value="{fid}">' for fid in process_ids)
                    process_form = (
                        '<form method="post" action="/batch-preview">' + hidden +
                        f'<button type="submit">Review processing for {len(process_ids)} selected item(s)</button></form>'
                    )
                self.page(f"""
<section class="panel">
<h1>Registration results</h1>
<p style="overflow-wrap:anywhere">Source folder · {esc(selected_folder)}<br>Database · {esc(DB)}</p>
<ul>{lines}</ul>
<p>No processing has started.</p>
{process_form}
<p><a href="/inbox?{esc(urlencode({"folder": str(selected_folder)}))}">Return to Inbox</a> · <a href="/">View archive</a></p>
</section>
""")
                return

            if not app_paths.FROZEN and self.path == "/seed":
                samples = [
                    ("Sample — Interview.mp4", "video",
                     "An interview about a personal experience. Sample text for interface testing."),
                    ("Sample — Air Intelligence Report.pdf", "pdf",
                     "A sample report describing an observed aerial object."),
                    ("Sample — Photograph.jpg", "image",
                     "A sample image record with an unverified description."),
                ]
                with connect() as db:
                    for name, kind, card in samples:
                        path = f"sample://{name}"
                        db.execute(
                            """INSERT OR IGNORE INTO files
                               (path, filename, media_type, sha256, size_bytes,
                                registered_utc, source_notes)
                               VALUES (?, ?, ?, ?, 0, ?, ?)""",
                            (path, name, kind, "0" * 64, now(), "Sample record only"),
                        )
                        file_id = db.execute(
                            "SELECT id FROM files WHERE path=?", (path,)
                        ).fetchone()["id"]
                        db.execute(
                            """INSERT OR IGNORE INTO cards
                               (file_id, original_ai_card, editable_card, review_status)
                               VALUES (?, ?, ?, 'preliminary')""",
                            (file_id, card, card),
                        )
                self.redirect("/")
                return

            if self.path == "/reveal-history":
                folder = Path(data["folder"][0])
                history.check(DB, None, folder, "reveal", data["token"][0])
                if not folder.is_dir():
                    raise ValueError("The saved folder is unavailable. Check the path and drive.")
                try:
                    subprocess.run(["open", "-R", str(folder)], check=True, timeout=10)
                except (OSError, subprocess.SubprocessError) as error:
                    raise ValueError(f"Could not reveal folder. Open {folder} in Finder.") from error
                self.redirect("/workspaces#history")
                return

            if self.path in ("/delete-workspace", "/choose-history-folder"):
                wid = int(data["workspace_id"][0])
                folder = Path(data["folder"][0])
                token = data["token"][0]
                action = data["action"][0]
                try:
                    with connect() as db:
                        db.execute("BEGIN")
                        record = history.snapshot(db, wid)
                    history.check(DB, record, folder, action, token)
                    if self.path == "/choose-history-folder":
                        result = subprocess.run(
                            ["osascript", "-e", 'POSIX path of (choose folder with prompt "Save workspace history in")'],
                            capture_output=True, text=True, timeout=300)
                        if not result.returncode:
                            folder = validated_folder(result.stdout)
                        elif "-128" not in result.stderr:
                            raise ValueError("Could not open the folder chooser.")
                        self.deletion_page(record, folder)
                        return
                    if action == "preserve" and data.get("preserve") != ["yes"]:
                        self.deletion_page(record, folder, discard=True)
                        return
                    timestamp = now()
                    with connect() as db:
                        destination = history.delete(db, DB, wid, folder, action, token, timestamp)
                except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                    self.page(f"""<h1>Deletion stopped</h1><p>{esc(error)}</p>
<p><a href="/workspace?id={wid}">Review workspace</a> · <a href="/workspaces">All workspaces</a></p>""", 409)
                    return
                title = record[0]["title"]
                result = (self.history_entry(title, destination, timestamp) if destination
                          else '<p>Deleted without preserving a copy.</p>')
                self.page(f"""<section class="panel"><h1>Workspace deleted</h1>
{result}<p><a href="/workspaces#history">Workspace History</a> ·
<a href="/workspaces">All workspaces</a></p></section>""")
                return

            if self.path in ("/remove-workspace-item", "/edit-workspace"):
                wid = int(data["workspace_id"][0])
                token = data.get("token", [""])[0]
                removing = self.path == "/remove-workspace-item"
                try:
                    with connect() as db:
                        if removing:
                            history.remove_item(db, DB, wid, int(data["file_id"][0]), token, now())
                        else:
                            title = data.get("title", [""])[0].strip()
                            description = data.get("description", [""])[0].strip()
                            if not title or len(title) > 200 or len(description) > 500:
                                raise ValueError("Enter a name up to 200 characters and a description up to 500.")
                            db.execute("BEGIN IMMEDIATE")
                            workspace = db.execute("""SELECT * FROM investigation_workspaces
                                                      WHERE id=? AND status='active'""", (wid,)).fetchone()
                            if not workspace:
                                raise ValueError("Open an active workspace to edit its details.")
                            history.check(DB, dict(workspace), "", "edit-workspace", token)
                            db.execute("""UPDATE investigation_workspaces SET title=?,description=?,updated_utc=?
                                          WHERE id=?""", (title, description, now(), wid))
                except ValueError as error:
                    self.page(f"""<h1>Workspace unchanged</h1><p>{esc(error)}</p>
<p><a href="/workspace?id={wid}">Review workspace</a> · <a href="/workspaces">All workspaces</a></p>""", 409)
                    return
                self.redirect(f"/workspace?id={wid}" + ("#items" if removing else ""))
                return

            if self.path == "/workspace-status":
                workspace_id = int(data["workspace_id"][0])
                status = data.get("status", [""])[0]

                if status not in ("active", "archived"):
                    raise ValueError("Invalid workspace status.")

                with connect() as db:
                    result = db.execute(
                        """UPDATE investigation_workspaces
                           SET status=?, updated_utc=? WHERE id=?""",
                        (status, now(), workspace_id),
                    )
                    if result.rowcount != 1:
                        raise ValueError("Workspace not found.")

                self.redirect("/workspaces")
                return

            if self.path == "/save-workspace-note":
                workspace_id = int(data["workspace_id"][0])
                raw_note_id = data.get("note_id", [""])[0]
                note_id = int(raw_note_id) if raw_note_id else None
                note_text = data.get("note", [""])[0]
                version = data.get("version", [""])[0]

                try:
                    with connect() as db:
                        save_workspace_note(
                            db, workspace_id, note_text, now(),
                            note_id=note_id, version=version,
                        )
                except NoteConflictError:
                    self.page(f"""
<section class="panel">
<h1>Note changed</h1>
<p>The note was changed after you opened it. Your edit was not saved.
Copy your text below before returning to the workspace.</p>
<textarea rows="16" style="width:100%" readonly>{esc(note_text)}</textarea>
<p><a href="/workspace?id={workspace_id}#notes">Return to workspace</a></p>
</section>
""", 409)
                    return

                self.redirect(f"/workspace?id={workspace_id}#notes")
                return

            if self.path == "/create-workspace":
                title = data.get("title", [""])[0].strip()
                description = data.get("description", [""])[0].strip()
                if not title or len(title) > 200 or len(description) > 500:
                    raise ValueError("Invalid workspace details")
                timestamp = now()
                with connect() as db:
                    db.execute(
                        """INSERT INTO investigation_workspaces
                           (title, description, created_utc, updated_utc)
                           VALUES (?, ?, ?, ?)""",
                        (title, description, timestamp, timestamp),
                    )
                self.redirect("/workspaces")
                return

            if self.path == "/add-selected-to-workspace":
                raw_ids = data.get("file_id", [])
                if not raw_ids:
                    raise ValueError("Select at least one archive item.")

                file_ids = list(dict.fromkeys(int(value) for value in raw_ids))
                workspace_id = int(data["workspace_id"][0])
                results = []

                with connect() as db:
                    workspace = db.execute(
                        """SELECT id, title FROM investigation_workspaces
                           WHERE id=? AND status='active'""",
                        (workspace_id,),
                    ).fetchone()
                    if not workspace:
                        raise ValueError("Choose an active workspace.")

                    for file_id in file_ids:
                        item = db.execute(
                            "SELECT filename FROM files WHERE id=?", (file_id,)
                        ).fetchone()
                        if not item:
                            raise ValueError(f"Archive item {file_id} no longer exists.")

                        added = archive_items.add_member(db, workspace_id, file_id, now())
                        results.append(
                            (item["filename"], "Added" if added else "Already present")
                        )

                params = {
                    "q": data.get("q", [""])[0],
                    "type": data.get("type", ["all"])[0],
                    "review": data.get("review", ["all"])[0],
                    "workspace": data.get("workspace_filter", ["all"])[0], "processing":data.get("processing",["all"])[0],
                }
                if data.get("no_sections") == ["1"]:
                    params["no_sections"] = "1"
                if data.get("recent") == ["1"]:
                    params["recent"] = "1"
                return_url = "/?" + urlencode(params)
                result_rows = "".join(
                    f"<li>{esc(name)} — {esc(status)}</li>"
                    for name, status in results
                )

                self.page(f"""
<section class="panel">
<h1>Workspace selection</h1>
<p>Workspace: <strong>{esc(workspace["title"])}</strong></p>
<p>Items received: <strong>{len(file_ids)}</strong></p>
<ul>{result_rows}</ul>
<p><a href="{esc(return_url)}">Return to archive results</a> ·
<a href="/workspace?id={workspace_id}">Open workspace</a></p>
</section>
""")
                return

            if self.path in ("/add-to-workspace", "/add-to-workspaces"):
                file_id = int(data["file_id"][0])
                raw_ids = data.get("workspace_id", [])
                if not raw_ids:
                    raise ValueError("Select at least one workspace.")
                workspace_ids = list(dict.fromkeys(int(value) for value in raw_ids))
                if len(workspace_ids) > 500 or any(value <= 0 for value in workspace_ids):
                    raise ValueError("Select between one and 500 valid workspaces.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if not db.execute("SELECT 1 FROM files WHERE id=?", (file_id,)).fetchone():
                        raise ValueError("The archive item no longer exists.")
                    placeholders = ",".join("?" for _ in workspace_ids)
                    active = db.execute(f"SELECT id FROM investigation_workspaces WHERE status='active' AND id IN ({placeholders})", workspace_ids).fetchall()
                    if len(active) != len(workspace_ids):
                        raise ValueError("A selected workspace is unavailable or closed; no items were added.")
                    added = 0
                    timestamp = now()
                    for workspace_id in workspace_ids:
                        added += archive_items.add_member(db, workspace_id, file_id, timestamp)
                params = {"id":file_id, "q":data.get("q", [""])[0], "type":data.get("type", ["all"])[0],
                          "review":data.get("review", ["all"])[0], "workspace":data.get("workspace_filter", ["all"])[0],
                          "added_workspaces":added,"processing":data.get("processing",["all"])[0]}
                if data.get("no_sections") == ["1"]:
                    params["no_sections"] = "1"
                if data.get("recent", [""])[0] == "1":
                    params["recent"] = "1"
                self.redirect("/?" + urlencode(params))
                return

            self.page("<h1>Page not found</h1>", 404)

        except (ValueError, KeyError, sqlite3.Error) as error:
            self.page(f"<h1>Unable to complete request</h1><p>{esc(error)}</p>", 400)


def initialize_session(explicit=""):
    global SESSION, DB, TEST_INBOX
    SESSION = settings.Session()
    local_ai.active = local_ai.Connection()
    DB = None
    TEST_INBOX = settings.DEFAULT_INBOX
    try:
        preferences = settings.read_preferences()
        if not explicit and not preferences["recent"]:
            return
        DB = Path(explicit or preferences["recent"][0]).expanduser().resolve()
        settings.validate(DB, check_jobs=False)
        local_ai.active = settings.connection(DB)
        TEST_INBOX = settings.remember(DB)
        SESSION.activate(DB)
    except (OSError, ValueError, sqlite3.Error) as error:
        SESSION.error = str(error)


def restore_paused_batch(batch_id):
    """Explicit handoff only. Never start work until the user presses Resume."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        batches = db.execute("SELECT id FROM interface_batches WHERE status IN ('queued','running')").fetchall()
        waiting = db.execute("""SELECT p.status, i.batch_id, p.id FROM processing_runs p
                              LEFT JOIN interface_batch_items i ON i.run_id=p.id
                              WHERE p.status IN ('queued','running')""").fetchall()
        if ([r[0] for r in batches] != [batch_id] or not waiting or
                any(r["status"] != "queued" or r["batch_id"] != batch_id for r in waiting)):
            raise ValueError("Paused queue does not match the requested batch. No jobs resumed.")
        PROCESSING_LOCK.pause()
        PROCESSING_LOCK.prioritize(jobs_ui.priorities(db))
        db.execute("UPDATE interface_batches SET status='queued' WHERE id=?", (batch_id,))
    start_worker(threading.Thread(target=run_batch, args=(DB,batch_id,dispatch_batch_item,PROCESSING_LOCK),daemon=True), [r["id"] for r in waiting])


def run_restored_item(run_id):
    """Dispatch an unclaimed job using its saved settings, including batch reruns."""
    with connect() as db:
        row = db.execute("""SELECT p.*, f.path, f.media_type FROM processing_runs p
                            LEFT JOIN files f ON f.id=p.file_id WHERE p.id=? AND p.status='queued'""",
                         (run_id,)).fetchone()
    if not row:
        return
    try:
        job, fid, model = row["job_type"], row["file_id"], row["model_id"]
        config = json.loads(row["settings_json"])
        if not fid or not model or not row["path"]:
            raise ValueError("Missing file or model for the restored job. Review the archive item.")
        source = Path(row["path"])
        if job == "custom_extraction":
            custom_extraction.run(connect, now, run_id)
        elif job == "document_interface":
            text_documents.run(connect, now, run_id)
        elif job == "pdf_interface":
            run_pdf_job(run_id, source, model)
        elif job == "pdf_reanalysis":
            run_pdf_reanalysis(run_id, fid, source, model)
        elif job == "image_interface":
            run_image_job(DB, fid, source, run_id, model)
        elif job == "image_reanalysis":
            run_image_reanalysis(run_id, fid, source, model)
        elif job == "audio_interface":
            run_audio_job(DB, fid, source, run_id, config)
        elif job == "video_interface":
            run_video_job(DB, fid, source, run_id, config, frame_root() / str(fid))
        elif job in ("video_reanalysis", "audio_reanalysis"):
            run_media_reanalysis(run_id, fid, source, row["media_type"], config)
        else:
            raise ValueError("Unknown job type. Review the archive item.")
        failure = "The restored worker returned without completing the job."
    except Exception as error:
        failure = str(error)
    with connect() as db:
        db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                      WHERE id=? AND status IN ('queued','running')""", (now(), failure, run_id))


def recover_interrupted_jobs():
    """At startup preserve waiting work in submission order. Never replay a running job."""
    tasks = {}
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE processing_runs SET status='interrupted',finished_utc=?,error_text=?
                      WHERE status='running' AND job_type IN
                      ('document_interface','custom_extraction','pdf_interface','pdf_reanalysis',
                       'image_interface','image_reanalysis','video_interface','video_reanalysis',
                       'audio_interface','audio_reanalysis')""",
                   (now(), "Server restarted during processing. Review saved results before retrying."))
        batches = {}
        if jobs_ui.has_batches(db):
            active = db.execute("SELECT id FROM interface_batches WHERE status IN ('queued','running')").fetchall()
            for bid, in active:
                if not finish_if_settled(db, bid):
                    db.execute("UPDATE interface_batches SET status='queued' WHERE id=?", (bid,))
                    for rid, in db.execute("SELECT run_id FROM interface_batch_items WHERE batch_id=?", (bid,)):
                        if rid is not None:
                            batches[rid] = bid
        for row in db.execute("SELECT id,job_type,tool FROM processing_runs WHERE status='queued' ORDER BY id").fetchall():
            rid = row["id"]
            if rid in batches:
                tasks.setdefault(("batch", batches[rid]), []).append(rid)
            elif row["tool"] == "mixed_batch":
                db.execute("""UPDATE processing_runs SET status='interrupted',finished_utc=?,error_text=?
                              WHERE id=?""", (now(), "Missing active batch. Review this file before retrying.", rid))
            elif row["job_type"] == "custom_extraction" or (row["job_type"] in jobs_ui.LABELS
                    and row["job_type"].endswith(("_interface", "_reanalysis"))):
                tasks[("item", rid)] = [rid]
        order = jobs_ui.priorities(db)
    if tasks:
        PROCESSING_LOCK.pause()
        PROCESSING_LOCK.prioritize(order)
    for (kind, key), ids in tasks.items():
        if kind == "batch":
            thread = threading.Thread(target=run_batch, args=(DB,key,dispatch_batch_item,PROCESSING_LOCK), daemon=True)
        else:
            thread = threading.Thread(target=run_serial_job, args=(run_restored_item,key), daemon=True)
        try:
            start_worker(thread, ids)
        except RuntimeError as error:
            with connect() as db:
                db.executemany("""UPDATE processing_runs SET status='interrupted',finished_utc=?,error_text=?
                                  WHERE id=? AND status='queued'""",
                               [(now(), f"Could not restore worker: {error}", rid) for rid in ids])
                if kind == "batch":
                    finish_if_settled(db, key)


def prepare_session():
    """Initialize only after the caller has reserved the listening port."""
    app_paths.configure_media()
    initialize_session(_database_setting)
    handoff = os.environ.get("FART_PAUSED_BATCH")
    if handoff:
        if not _database_setting or not SESSION.available(DB):
            raise SystemExit("Specify the original available database for the paused batch.")
        restore_paused_batch(int(handoff))
    elif SESSION.available(DB):
        recover_interrupted_jobs()


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    prepare_session()
    print(f"File Archive Research Tool: http://{HOST}:{PORT}", flush=True)
    print(f"Archive database: {DB}", flush=True)
    print("Press Control-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.server_close()
