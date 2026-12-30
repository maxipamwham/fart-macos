#!/usr/bin/env python3
"""Experimental clean-schema media controller. No legacy database writes.

Runs actual original image and frame vision functions through a configurable
model endpoint. Audio transcription and summarization are injectable stages,
not live MLX/LM Studio in this test. Per-stage committed rows enable resume.
"""
import importlib.util
import math
import hashlib
import json
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from registration import sha256
from unified_inbox import apply_plan, safe_plan

BASE = Path(__file__).resolve().parent

def stamp():
    return datetime.now(timezone.utc).isoformat()

def load_worker(worker_root, filename, name):
    path = worker_root / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def current_file(db_path, path, kind):
    path = Path(path).resolve(strict=True)
    with sqlite3.connect(db_path) as db:
        row = db.execute('SELECT id,sha256 FROM files WHERE path=? AND media_type=?',(str(path),kind)).fetchone()
    if not row or sha256(path) != row[1]:
        raise ValueError(f'Registered source missing or changed: {path}')
    return row[0], row[1]

def stage_exists(database, file_id, kind):
    with sqlite3.connect(database) as db:
        return bool(db.execute('SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=?',(file_id,kind)).fetchone())

def save_stage(database, file_id, source_hash, kind, output, model):
    """Atomic stage storage; preserve both original and human-reviewed cards."""
    with sqlite3.connect(database, timeout=30) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        file_row = db.execute('SELECT sha256 FROM files WHERE id=?',(file_id,)).fetchone()
        if not file_row or file_row[0] != source_hash:
            raise ValueError('Registered source changed before saving stage')
        if db.execute('SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=?',(file_id,kind)).fetchone():
            db.rollback()
            return False
        now = stamp()
        cur=db.execute('INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,started_utc,finished_utc) VALUES(?,?,?,?,?,?,?)',
                       (file_id,kind,'unified_media_orchestration_v1',model,'completed',now,now))
        db.execute('INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,response_text,created_utc) VALUES(?,?,?,?,?,?)',
                   (file_id,cur.lastrowid,kind,model,output,now))
        card = db.execute('SELECT original_ai_card,editable_card,review_status FROM cards WHERE file_id=?',(file_id,)).fetchone()
        if card and card[2] != 'reviewed':
            # Preserve original AI/registration card, append only unreviewed analysis.
            updated = (card[1] or '') + f'\n\n=== UNREVIEWED {kind.upper()} ===\n' + output
            db.execute("UPDATE cards SET editable_card=?,review_status='needs_further_review',edited_utc=? WHERE file_id=?",
                       (updated,now,file_id))
        db.commit()
        return True

def extract_frames(video, directory, interval=5):
    """Local frame extraction; filenames and hashes remain in disposable workspace."""
    if not math.isfinite(interval) or interval <= 0: raise ValueError("Frame interval must be positive and finite")
    directory.mkdir(parents=True,exist_ok=True)
    for old in directory.glob("frame_*.jpg"): old.unlink()
    from media_support import sample
    sample(video, directory, interval)
    frames=sorted(directory.glob('frame_*.jpg'), key=lambda path: int(path.stem.removeprefix('frame_')))
    if not frames: raise ValueError('No video frames could be extracted')
    return frames

def process_media(database, file_id, media_type, workers, *, api, transcript_fn, summary_fn, failure_at=None, frame_dir=None, frame_interval=5, transcript_model="mock-whisper", summary_model="mock-summarizer"):
    """Resume from completed database stages; injected failures test checkpoints."""
    with sqlite3.connect(database) as db:
        row=db.execute('SELECT path,sha256 FROM files WHERE id=? AND media_type=?',(file_id,media_type)).fetchone()
    if not row: raise ValueError('Media not registered')
    source,expected=Path(row[0]),row[1]
    if sha256(source) != expected: raise ValueError('Source checksum mismatch')
    if media_type=='image':
        kind='image_analysis'
        if not stage_exists(database,file_id,kind):
            w=workers['image'];w.API=api
            reply=w.ask_model(w.prepare_image(source))
            if sha256(source)!=expected:raise ValueError('Changed during image inference')
            save_stage(database,file_id,expected,kind,reply,w.MODEL)
        return
    if media_type!='video':raise ValueError('Unsupported media')
    video_worker=workers['frames'];video_worker.API=api
    if not stage_exists(database,file_id,'video_frame_analysis'):
        if frame_dir is None: raise ValueError('Frame workspace required')
        frames=extract_frames(source,Path(frame_dir),frame_interval)
        identity = json.dumps({'source_sha256': expected, 'interval': frame_interval,
            'model': video_worker.MODEL, 'prompt': video_worker.PROMPT,
            'api': api, 'extraction': 'ffmpeg-fps-start0-roundup-scale320-v2'}, sort_keys=True)
        with sqlite3.connect(database) as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute("CREATE TABLE IF NOT EXISTS video_frame_checkpoints (file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE, frame_index INTEGER NOT NULL, identity TEXT NOT NULL, frame_sha256 TEXT NOT NULL, response_text TEXT NOT NULL, PRIMARY KEY(file_id, frame_index))")
            saved = db.execute('SELECT frame_index, identity, frame_sha256, response_text FROM video_frame_checkpoints WHERE file_id=? ORDER BY frame_index', (file_id,)).fetchall()
        if len(saved) > len(frames): raise ValueError('Frame checkpoint count exceeds extracted frames')
        for index, (saved_index, saved_identity, frame_hash, response) in enumerate(saved):
            if saved_index != index or saved_identity != identity or frame_hash != sha256(frames[index]) or not response.strip():
                raise ValueError('Frame checkpoint does not match current source, frames, model, prompt, or settings')
        descriptions = []
        for index, frame in enumerate(frames):
            frame_hash = sha256(frame)
            if index < len(saved):
                reply = saved[index][3]
            else:
                if sha256(source) != expected: raise ValueError('Source changed during frame analysis')
                reply = video_worker.analyze(frame)
                if not isinstance(reply, str) or not reply.strip(): raise ValueError('Empty frame analysis')
                if sha256(source) != expected or sha256(frame) != frame_hash: raise ValueError('Source or frame changed during inference')
                with sqlite3.connect(database) as db:
                    db.execute('PRAGMA foreign_keys=ON')
                    db.execute('INSERT INTO video_frame_checkpoints VALUES(?,?,?,?,?)', (file_id,index,identity,frame_hash,reply))
            descriptions.append(f'{frame.name} at {index * frame_interval:g}s [{frame_hash}]: {reply}')
        descriptions.insert(0, f'Sampled every {frame_interval:g} seconds; {len(frames)} frames. Descriptions are unverified.')
        if sha256(source)!=expected:raise ValueError('Changed during frame analysis')
        save_stage(database,file_id,expected,'video_frame_analysis','\n'.join(descriptions),video_worker.MODEL)
    if failure_at=='after_frames':raise RuntimeError('Injected interruption after durable frame stage')
    if not stage_exists(database,file_id,'video_transcript'):
        text=transcript_fn(source)
        if sha256(source)!=expected:raise ValueError('Changed during transcript stage')
        save_stage(database,file_id,expected,'video_transcript',text,transcript_model)
    if failure_at=='after_transcript':raise RuntimeError('Injected interruption after transcript stage')
    if not stage_exists(database,file_id,'video_summary'):
        with sqlite3.connect(database) as db:
            parts={r[0]:r[1] for r in db.execute('SELECT analysis_kind,response_text FROM analysis_outputs WHERE file_id=?',(file_id,))}
        text=summary_fn(parts['video_frame_analysis'],parts['video_transcript'])
        if sha256(source)!=expected:raise ValueError('Changed during summary stage')
        save_stage(database,file_id,expected,'video_summary',text,summary_model)

def load_vision_workers(directory):
    with zipfile.ZipFile(BASE/'media_analysis_sources.zip') as z:
        for name in ('analyze_image_card_test.py','analyze_video_frames_test.py'):
            (directory/name).write_bytes(z.read(name))
    return {'image':load_worker(directory,'analyze_image_card_test.py','actual_image_analysis'),
            'frames':load_worker(directory,'analyze_video_frames_test.py','actual_frame_analysis')}

def run_plan(plan, modules, workers, *, api, transcript_fn, summary_fn, workspace, failure_at=None, video_choices=None, transcript_model="mock-whisper", summary_model="mock-summarizer"):
    """Execute the unified Inbox plan and process every image/video it registers."""
    _,database=safe_plan(plan)
    registered=apply_plan(plan,modules)
    by_path={str(Path(r['path']).resolve()):r for r in registered}
    for item in sorted(plan['items'], key=lambda item: 0 if item['media_type']=='image' else 1):
        if item['media_type'] not in {'image','video'} or item['status']=='changed_on_disk': continue
        path=Path(item['path']).resolve()
        if by_path[str(path)]['status'] not in {'registered','already_registered','identical_content'}:continue
        # Duplicates at other paths need no repeat analysis.
        id_row=by_path[str(path)]['id']
        choice = (video_choices or {}).get(str(path)) if item['media_type'] == 'video' else {}
        if item['media_type'] == 'video' and choice is None:
            with sqlite3.connect(database) as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_analysis_options'").fetchone()
                saved = db.execute('SELECT mode,interval_seconds FROM video_analysis_options WHERE file_id=?', (id_row,)).fetchone() if exists else None
            choice = {'mode': saved[0], 'interval': saved[1]} if saved else {}
        if item['media_type'] == 'video':
            set_video_choice(database, id_row, choice.get('mode', 'now'), choice.get('interval', 5))
            if choice.get('mode', 'now') != 'now': continue
        process_media(database,id_row,item['media_type'],workers,api=api,
                      transcript_fn=transcript_fn,summary_fn=summary_fn,
                      failure_at=failure_at if item['media_type']=='video' else None,
                      frame_dir=Path(workspace)/f'frames_{id_row}', frame_interval=choice.get('interval', 5),
                      transcript_model=transcript_model, summary_model=summary_model)
    return registered


def set_video_choice(database, file_id, mode, interval=5):
    """Record a user decision; completed frame sampling cannot be silently changed."""
    if mode not in ('now', 'later', 'skip'): raise ValueError('Invalid analysis choice')
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0:
        raise ValueError('Interval must be positive and finite')
    with sqlite3.connect(database) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute("CREATE TABLE IF NOT EXISTS video_analysis_options (file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE, mode TEXT NOT NULL CHECK(mode IN ('now','later','skip')), interval_seconds REAL NOT NULL CHECK(interval_seconds > 0))")
        row = db.execute("SELECT interval_seconds FROM video_analysis_options WHERE file_id=?", (file_id,)).fetchone()
        checkpoints = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_frame_checkpoints'").fetchone()
        partial = checkpoints and db.execute('SELECT 1 FROM video_frame_checkpoints WHERE file_id=? LIMIT 1', (file_id,)).fetchone()
        if row and row[0] != interval and (partial or stage_exists(database, file_id, 'video_frame_analysis')):
            raise ValueError('Existing frame analysis uses a different interval; a new analysis run is required')
        if not db.execute("SELECT 1 FROM files WHERE id=? AND media_type='video'", (file_id,)).fetchone(): raise ValueError('Video not registered')
        db.execute("INSERT INTO video_analysis_options VALUES (?,?,?) ON CONFLICT(file_id) DO UPDATE SET mode=excluded.mode, interval_seconds=excluded.interval_seconds", (file_id,mode,interval))
