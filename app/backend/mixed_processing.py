"""Persistent, sequential mixed-file batch queue for a local archive."""
from collections import Counter
from contextlib import closing, contextmanager
import json
import video_options
import archive_items
import custom_extraction
import audio_processing
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

JOB_TYPES = {'document':'document_interface', 'pdf': 'pdf_interface', 'image': 'image_interface',
             'video': 'video_interface', 'audio': 'audio_interface'}

def utc():
    return datetime.now(timezone.utc).isoformat()

@contextmanager
def connect(database):
    uri = Path(database).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        yield db

def ensure_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS interface_batches (
        id INTEGER PRIMARY KEY, status TEXT NOT NULL,
        created_utc TEXT NOT NULL, finished_utc TEXT, settings_json TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS interface_batch_items (
        batch_id INTEGER NOT NULL REFERENCES interface_batches(id) ON DELETE CASCADE,
        position INTEGER NOT NULL, file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
        filename TEXT NOT NULL, run_id INTEGER REFERENCES processing_runs(id) ON DELETE SET NULL,
        skip_reason TEXT, PRIMARY KEY(batch_id, position))""")

def enqueue_batch(database, file_ids, inbox, enabled_types, settings):
    file_ids = list(dict.fromkeys(int(value) for value in file_ids))
    if not file_ids:
        raise ValueError('Select at least one archive item.')

    with connect(database) as db:
        db.execute('BEGIN IMMEDIATE')
        ensure_tables(db)
        candidates = archive_items.detailed_candidates(db) if settings.get("missing_sections_only") else None
        cursor = db.execute(
            "INSERT INTO interface_batches(status,created_utc,settings_json) VALUES('queued',?,?)",
            (utc(), json.dumps(settings, sort_keys=True)),
        )
        batch_id = cursor.lastrowid
        results = []
        for position, file_id in enumerate(file_ids, 1):
            file = db.execute('SELECT id,path,filename,media_type,sha256 FROM files WHERE id=?', (file_id,)).fetchone()
            if not file:
                results.append({'file_id': file_id, 'filename': f'Item {file_id}', 'reason': 'Item no longer exists.'})
                db.execute('INSERT INTO interface_batch_items(batch_id,position,filename,skip_reason) VALUES(?,?,?,?)',
                           (batch_id, position, f'Item {file_id}', 'Item no longer exists.'))
                continue
            kind, reason = file['media_type'], None
            job_settings = settings
            if kind == "document" and settings.get("document_mode") == "page":
                job_settings = dict(settings, document_mode="detailed")
            if candidates is not None and file_id not in candidates:
                reason = "No longer eligible for Detailed analysis. Check saved sections and active jobs."
            elif kind not in enabled_types or kind not in JOB_TYPES:
                reason = f'{kind} processing is not connected.'
            elif file['path'].startswith('sample://'):
                reason = 'Placeholder has no source file.'
            else:
                try:
                    source = Path(file['path']).resolve(strict=True)
                    if not source.is_file():
                        reason = 'Source file is unavailable.'
                except (OSError, RuntimeError):
                    reason = 'Source file is unavailable.'
            if not reason:
                active = db.execute("""SELECT 1 FROM processing_runs WHERE file_id=?
                                     AND status IN ('queued','running') LIMIT 1""", (file_id,)).fetchone()
                if active:
                    reason = 'An active job already exists for this item.'
            run_id = None
            mode = settings.get("batch_mode", "missing")
            if not reason and mode == "custom":
                model = settings["extraction_vision" if kind == "image" else "extraction_text"]
                try:
                    run_id = custom_extraction.queue(db, file_id, model, settings["prompt"],
                                                     source_version=settings["extraction_version"])
                except ValueError as error:
                    reason = str(error)
            elif not reason:
                previous = False
                if kind == "video":
                    previous = bool(video_options.available(db, file_id))
                    try:
                        job_settings = video_options.plan(db, file_id, dict(settings, source_sha256=file["sha256"]),
                                                         fresh=mode == "fresh")
                    except ValueError as error:
                        reason = str(error)
                elif kind in ("image", "audio"):
                    output = "image_analysis" if kind == "image" else "audio_summary"
                    previous = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=?",
                                          (file_id, output)).fetchone()
                    if previous and kind == "audio" and mode == "fresh":
                        job_settings = audio_processing.make_settings(file["sha256"], settings["audio_whisper"], settings["audio_summary"])
                else:
                    previous = db.execute("""SELECT 1 FROM cards WHERE file_id=? OR file_id IN (
                        SELECT derivative_file_id FROM derivatives WHERE source_file_id=? AND kind='ocr_pdf')
                        UNION ALL SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='pdf_analysis'""",
                        (file_id, file_id, file_id)).fetchone()
                if previous and mode == "missing" and kind != "video":
                    reason = "An analysis already exists. Choose Run fresh analyses to process again."
                if not reason:
                    model = {'document': settings.get('pdf_model'), 'pdf': settings.get('pdf_model'), 'image': settings.get('image_model'),
                             'video': None, 'audio': settings.get('audio_whisper', settings.get('whisper_model'))}[kind]
                    if kind == "video":
                        model = video_options.primary(job_settings)
                    if not model or len(str(model)) > 200:
                        raise ValueError(f'Invalid model for {kind}.')
                    job_type = JOB_TYPES[kind]
                    if mode == "fresh" and previous and kind != "document":
                        job_type = kind + "_reanalysis"
                    cur = db.execute("""INSERT INTO processing_runs
                                      (file_id,job_type,tool,model_id,status,settings_json)
                                      VALUES(?,?,?,?, 'queued', ?)""",
                                     (file_id, job_type, 'mixed_batch', str(model),
                                      json.dumps(job_settings, sort_keys=True)))
                    run_id = cur.lastrowid
            db.execute('INSERT INTO interface_batch_items VALUES(?,?,?,?,?,?)',
                       (batch_id, position, file_id, file['filename'], run_id, reason))
            results.append({'file_id': file_id, 'filename': file['filename'],
                            'run_id': run_id, 'reason': reason})
        if not any(row.get('run_id') for row in results):
            db.execute("UPDATE interface_batches SET status='nothing_to_process', finished_utc=? WHERE id=?", (utc(), batch_id))
    return batch_id, results

CANCELLED = "Cancelled before processing"


def outcome(counts):
    """Classify a settled batch. Skipped entries never count as jobs."""
    if counts["interrupted"]:
        return "interrupted"
    if counts["failed"] or counts["held"] or counts["missing"]:
        return "completed_with_errors"
    if counts["cancelled"]:
        return "partially_cancelled" if counts["completed"] else "cancelled"
    if not counts["completed"]:
        return "nothing_to_process"
    return "completed_with_skipped_items" if counts["skipped"] else "completed"


def batch_counts(db, batch_id):
    return Counter(row[0] for row in db.execute("""
        SELECT CASE WHEN i.skip_reason IS NOT NULL THEN 'skipped'
                    WHEN p.status='held' AND p.notes=? THEN 'cancelled'
                    ELSE COALESCE(p.status,'missing') END
        FROM interface_batch_items i LEFT JOIN processing_runs p ON p.id=i.run_id
        WHERE i.batch_id=?""", (CANCELLED, batch_id)))


def finish_if_settled(db, batch_id):
    counts = batch_counts(db, batch_id)
    if counts["queued"] or counts["running"]:
        return False
    db.execute("""UPDATE interface_batches SET status=?,finished_utc=?
                  WHERE id=? AND status IN ('queued','running')""", (outcome(counts), utc(), batch_id))
    return True


def run_batch(database, batch_id, dispatch, execution_lock):
    with execution_lock:
        try:
            with connect(database) as db:
                cur = db.execute("UPDATE interface_batches SET status='running' WHERE id=? AND status='queued'", (batch_id,))
                if cur.rowcount != 1:
                    return
                batch = db.execute('SELECT settings_json FROM interface_batches WHERE id=?', (batch_id,)).fetchone()
                jobs = db.execute("""SELECT i.run_id, i.file_id, f.path, f.media_type, p.job_type
                                     FROM interface_batch_items i JOIN files f ON f.id=i.file_id
                                     JOIN processing_runs p ON p.id=i.run_id
                                     WHERE i.batch_id=? AND p.status='queued' ORDER BY i.position""", (batch_id,)).fetchall()
            settings = json.loads(batch['settings_json'])
            pending = {job["run_id"]: job for job in jobs}
            first = True
            while pending:
                if not first:
                    with connect(database) as db:
                        waiting = {r[0] for r in db.execute("""
                            SELECT i.run_id FROM interface_batch_items i
                            JOIN processing_runs p ON p.id=i.run_id
                            WHERE i.batch_id=? AND p.status='queued'""", (batch_id,))}
                    pending = {rid: job for rid, job in pending.items() if rid in waiting}
                    if not pending:
                        break
                    if hasattr(execution_lock, 'between_jobs'):
                        execution_lock.between_jobs(pending)
                first = False
                selected = getattr(execution_lock, 'selected', None)
                if selected is not None and selected not in pending:
                    continue  # The promoted job was cancelled before this turn.
                job = pending.pop(selected if selected is not None else next(iter(pending)))
                with connect(database) as db:
                    row = db.execute('SELECT status FROM processing_runs WHERE id=?', (job['run_id'],)).fetchone()
                if not row or row['status'] != 'queued':
                    continue
                try:
                    dispatch(dict(job), settings)
                except Exception as error:
                    with connect(database) as db:
                        db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                                      WHERE id=? AND status IN ('queued','running')""", (utc(), str(error), job['run_id']))
                with connect(database) as db:
                    db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                                  WHERE id=? AND status IN ('queued','running')""",
                               (utc(),'Worker returned without completing the job.',job['run_id']))
            with connect(database) as db:
                if not finish_if_settled(db, batch_id):
                    raise ValueError("Some batch jobs could not be dispatched.")
        except Exception as error:
            with connect(database) as db:
                db.execute("UPDATE interface_batches SET status='failed',finished_utc=? WHERE id=?", (utc(), batch_id))
                db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                              WHERE id IN (SELECT run_id FROM interface_batch_items WHERE batch_id=?)
                                AND status IN ('queued','running')""", (utc(),str(error),batch_id))
