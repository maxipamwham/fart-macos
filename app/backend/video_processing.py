"""Video processing adapter for the experimental local archive."""
from contextlib import closing, contextmanager
import importlib.util
import json
import local_ai
import math
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
import app_paths
from pathlib import Path

import highlights
import frame_gallery
from functools import partial
from registration import sha256
import video_live_workers as live
import video_options as options
import custom_extraction

DEFAULT_VISION = 'qwen2.5-vl-7b-instruct'
DEFAULT_WHISPER = 'mlx-community/whisper-large-v3-mlx'
DEFAULT_SUMMARY = 'ministral-3-14b-instruct-2512'
ROOT = app_paths.BACKEND


def utc():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect(database):
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=rw', uri=True, timeout=30)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        yield db


def load_module(filename, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    if not spec or not spec.loader:
        raise ValueError(f'Unable to load video worker: {filename}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_settings(source_sha256, interval, vision, whisper, summary, stages=None,
                  custom_model="", video_prompt=""):
    stages = list(options.DEFAULT if stages is None else stages)
    if not stages or not set(stages) <= options.KINDS.keys():
        raise ValueError("Select at least one video stage.")
    result = dict(source_sha256=source_sha256, api=local_ai.active.api, video_stages=stages)
    for key, value in zip(options.KINDS, (vision, whisper, summary, custom_model)):
        if key in stages:
            model = (value or "").strip()
            if not model or len(model) > 200:
                raise ValueError(f"Enter a valid model for {key}.")
            result[options.MODELS[key]] = model
    if "frames" in stages:
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            raise ValueError("Choose a frame interval of at least 0.1 seconds.") from None
        if not math.isfinite(interval) or interval < 0.1:
            raise ValueError("Choose a frame interval of at least 0.1 seconds.")
        result.update(frame_interval=interval, frame_worker_sha256=sha256(ROOT / "video_frame_worker_original.py"))
    if "summary" in stages:
        result["summary_method"] = "archive_concise_v1"
    if "custom" in stages:
        if not video_prompt.strip() or len(video_prompt.strip()) > 4000:
            raise ValueError("Enter extraction instructions up to 4,000 characters.")
        result["video_prompt"] = video_prompt.strip()
    return result


def _records(text, pattern):
    matches = list(re.finditer(pattern, text))
    return [text[m.start():matches[i+1].start() if i+1 < len(matches) else len(text)].strip()
            for i, m in enumerate(matches)]


def concise_summary(frames, transcript, filename, model, progress=lambda message: None):
    frame_records = _records(frames, r'(?m)^frame_\d+\.jpg at \d+(?:\.\d+)?s')
    transcript_records = _records(transcript, r'(?m)^\[\d+(?:\.\d+)?[–-]\d+(?:\.\d+)?s\]')
    if not frames.strip() and not transcript.strip():
        raise ValueError("A summary requires frame descriptions or a transcript.")
    if frames and not frame_records:
        frame_records = [frames[n:n+8000] for n in range(0, len(frames), 8000)]
    if transcript and not transcript_records:
        transcript_records = [transcript[n:n+8000] for n in range(0, len(transcript), 8000)]
    context = 'Filename: ' + filename
    if not frames.strip():
        context += "\nOnly transcript supplied. Do not infer visual details."
    if not transcript.strip():
        context += "\nOnly frame descriptions supplied. Do not infer speech or audio."
    visuals = [re.sub(r'^(frame_\d+\.jpg at [\d.]+s) \[[a-fA-F0-9]{64}\]:', r'\1:', record)
               for record in frame_records]
    sections = [(label, chunk) for label, records in [('VISUAL', visuals), ('AUDIO', transcript_records)]
                for chunk in highlights.chunks(records)]
    return highlights.summarize(sections, partial(live.ask, api=local_ai.active.api, model=model), context, progress)


def source_stamp(source):
    """Identify replacements and in-place writes without reading video data."""
    info = source.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def describe_frames(database, file_id, source, frame_dir, settings, progress, verified_stamp):
    """Use the existing frame format and resume only matching, verified checkpoints."""
    from video_controller_original import extract_frames

    if not options.compatible_worker(settings["frame_worker_sha256"], sha256(ROOT / "video_frame_worker_original.py")):
        raise ValueError("Frame worker changed since this job was queued.")
    worker = load_module("video_frame_worker_original.py", f"frame_worker_{file_id}")
    worker.MODEL, worker.API = settings["vision_model"], local_ai.active.api
    interval, digest = settings["frame_interval"], settings["source_sha256"]

    def check_source():
        if source_stamp(source) != verified_stamp:
            raise ValueError("Source changed during frame analysis.")

    progress("Extracting sampled video frames")
    check_source()
    frames = extract_frames(source, Path(frame_dir), interval)
    check_source()
    identity = json.dumps(dict(source_sha256=digest, interval=interval, model=worker.MODEL,
                               prompt=worker.PROMPT, api=local_ai.active.api, extraction="ffmpeg-fps-start0-roundup-scale320-v2"),
                          sort_keys=True)
    with connect(database) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS video_frame_checkpoints (
                      file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                      frame_index INTEGER NOT NULL, identity TEXT NOT NULL, frame_sha256 TEXT NOT NULL,
                      response_text TEXT NOT NULL, PRIMARY KEY(file_id, frame_index))""")
        saved = db.execute("""SELECT frame_index, identity, frame_sha256, response_text
                              FROM video_frame_checkpoints WHERE file_id=? ORDER BY frame_index""", (file_id,)).fetchall()
    if len(saved) > len(frames):
        raise ValueError("Saved checkpoints exceed the current frame count.")
    lines = [f"Sampled every {interval:g} seconds; {len(frames)} frames. Descriptions are unverified."]
    checksums = []
    for index, frame in enumerate(frames):
        check_source()
        checksum = sha256(frame)
        checksums.append(checksum)
        if index < len(saved):
            position, original, saved_hash, reply = saved[index]
            if (position, original, saved_hash) != (index, identity, checksum) or not reply.strip():
                raise ValueError("Frame checkpoint does not match this source, model or sampling interval.")
        else:
            progress(f"Analyzing frame {index+1} of {len(frames)}")
            check_source()
            reply = worker.analyze(frame)
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("Empty frame analysis.")
            check_source()
            if sha256(frame) != checksum:
                raise ValueError("Source or frame changed during inference.")
            with connect(database) as db:
                db.execute("INSERT INTO video_frame_checkpoints VALUES(?,?,?,?,?)",
                           (file_id, index, identity, checksum, reply))
        lines.append(f"{frame.name} at {index * interval:g}s [{checksum}]: {reply}")
    check_source()
    if sha256(source) != digest or source_stamp(source) != verified_stamp:
        raise ValueError("Source changed during frame analysis.")
    return "\n".join(lines), worker.PROMPT, frames, checksums


def run_video_job(database, file_id, source, run_id, settings, frame_dir,
                  transcript_override=None, summary_override=None):
    source = Path(source)
    try:
        with connect(database) as db:
            cursor = db.execute(
                "UPDATE processing_runs SET status='running', started_utc=?, notes=? WHERE id=? AND status='queued'",
                (utc(), 'Preparing video analysis', run_id),
            )
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.

        def progress(message):
            with connect(database) as db:
                db.execute('UPDATE processing_runs SET notes=? WHERE id=? AND status=?',
                           (message, run_id, 'running'))

        expected = settings["source_sha256"]
        # The full hashes bracket the frame loop, including extraction and checkpoint reuse.
        verified_stamp = source_stamp(source)
        if sha256(source) != expected or source_stamp(source) != verified_stamp:
            raise ValueError("Video changed since registration.")
        if "pending" not in settings:
            with connect(database) as db:
                settings = options.plan(db, file_id, settings)
        pending = settings["pending"]

        def save_stage(database_arg, fid, source_hash, kind, output, model, prompt=None, extraction=None, input_parts=None, images=None):
            if not isinstance(output, str) or not output.strip():
                raise ValueError(f'Empty {kind} output.')
            with connect(database_arg) as db:
                db.execute('BEGIN IMMEDIATE')
                file_row = db.execute('SELECT sha256 FROM files WHERE id=?', (fid,)).fetchone()
                if not file_row or file_row[0] != source_hash:
                    raise ValueError('Registered source changed before saving the stage.')
                existing = db.execute("SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=? AND trim(response_text)!=''",
                                      (fid, kind)).fetchone()
                if existing and kind in ("video_frame_analysis", "video_transcript"):
                    raise ValueError("Video inputs changed while the job was running.")
                if extraction:
                    db.row_factory = sqlite3.Row
                    if custom_extraction.inputs(db, fid, extraction) != input_parts:
                        raise ValueError("Video source changed during extraction.")
                timestamp = utc()
                cursor = db.execute(
                    """INSERT INTO processing_runs
                       (file_id, job_type, tool, model_id, status, started_utc, finished_utc, settings_json)
                       VALUES (?, ?, 'video_processing', ?, 'completed', ?, ?, ?)""",
                    (fid, kind, model, timestamp, timestamp, json.dumps(extraction or {})),
                )
                saved_output = db.execute(
                    """INSERT INTO analysis_outputs
                       (file_id, processing_run_id, analysis_kind, model_id, prompt, response_text, created_utc)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (fid, cursor.lastrowid, kind, model,
                     prompt,
                     output, timestamp),
                )
                if images and frame_gallery.enabled(db):
                    frame_gallery.store(db, saved_output.lastrowid, *images)
                if kind == 'video_summary' and not existing:
                    card = db.execute(
                        'SELECT original_ai_card, editable_card, review_status, edited_utc FROM cards WHERE file_id=?',
                        (fid,),
                    ).fetchone()
                    if card is None:
                        db.execute(
                            """INSERT INTO cards(file_id,original_ai_card,editable_card,review_status,generated_utc,model_id)
                               VALUES (?, ?, ?, 'needs_further_review', ?, ?)""",
                            (fid, output, output, timestamp, model),
                        )
                    elif card[2] == 'preliminary' and card[3] is None and card[0] == card[1]:
                        revised = (card[1] or '') + '\n\n=== UNREVIEWED AI VIDEO SUMMARY ===\n' + output
                        db.execute(
                            """UPDATE cards SET editable_card=?, review_status='needs_further_review',
                               generated_utc=?, model_id=? WHERE file_id=?""",
                            (revised, timestamp, model, fid),
                        )
            return True

        if "frames" in pending:
            # Checkpoints live in SQLite. Retries regenerate frames and verify their hashes.
            parent = Path(frame_dir).parent
            parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=parent, prefix=f"frames_{file_id}_",
                                             ignore_cleanup_errors=True) as scratch:
                descriptions, prompt, files, checksums = describe_frames(
                    database, file_id, source, Path(scratch), settings, progress, verified_stamp)
                save_stage(database, file_id, expected, "video_frame_analysis", descriptions, settings["vision_model"], prompt,
                           images=(checksums, files))
        if "transcript" in pending:
            progress("Transcribing audio")
            model = settings["whisper_model"]
            output = transcript_override(source) if transcript_override else live.transcribe(source, model=model)
            if sha256(source) != expected:
                raise ValueError("Source changed during transcription.")
            save_stage(database, file_id, expected, "video_transcript", output, model)
        if "summary" in pending or "custom" in pending:
            with connect(database) as db:
                latest = options.available(db, file_id)
                ids = {options.KINDS[k]: latest[options.KINDS[k]] for k in settings["video_sources"]}
                if any(ids.get(k) != v for k,v in settings["saved_inputs"].items()):
                    raise ValueError("Saved video inputs changed. Review this item again.")
                parts = {k: db.execute("SELECT response_text FROM analysis_outputs WHERE id=?", (v,)).fetchone()[0]
                         for k,v in ids.items()}
                db.execute("UPDATE processing_runs SET settings_json=json_set(settings_json,'$.input_ids',json(?)) WHERE id=?",
                           (json.dumps(ids), run_id))
            if "summary" in pending:
                frames = parts.get("video_frame_analysis", "")
                transcript = parts.get("video_transcript", "")
                model = settings["summary_model"]
                output = (summary_override(frames, transcript) if summary_override else
                          concise_summary(frames, transcript, source.name, model, progress))
                if sha256(source) != expected:
                    raise ValueError("Source changed during summarization.")
                save_stage(database, file_id, expected, "video_summary", output, model,
                           "Sources: " + ", ".join(settings["video_sources"]))
            if "custom" in pending:
                model, prompt = settings["custom_model"], settings["video_prompt"]
                with connect(database) as db:
                    db.row_factory = sqlite3.Row
                    extraction = dict(media="video", sha256=expected, outputs=ids,
                                      source_edits=settings.get("source_edits", {}),
                                      source_version=settings.get("source_version", "original"))
                    chunks = custom_extraction.inputs(db, file_id, extraction)
                output = custom_extraction.extract(chunks, "video", model, prompt, progress)
                if sha256(source) != expected:
                    raise ValueError("Source changed during extraction.")
                save_stage(database, file_id, expected, "custom_extraction", output, model, prompt, extraction, chunks)
        with connect(database) as db:
            db.execute("UPDATE processing_runs SET status='completed', finished_utc=?, notes=? WHERE id=?",
                       (utc(), "Completed video stages: " + ", ".join(pending), run_id))
        print(f'Video job {run_id} completed.', flush=True)
    except Exception as error:
        try:
            with connect(database) as db:
                db.execute("UPDATE processing_runs SET status='failed', finished_utc=?, error_text=? WHERE id=?",
                           (utc(), str(error), run_id))
        finally:
            print(f'Video job {run_id} failed: {error}', flush=True)
