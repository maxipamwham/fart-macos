"""Standalone audio processing for the experimental local archive."""
import json
import local_ai
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import highlights
from functools import partial
from registration import sha256
import video_live_workers as live

DEFAULT_WHISPER = 'mlx-community/whisper-large-v3-mlx'
DEFAULT_SUMMARY = 'ministral-3-14b-instruct-2512'

def utc():
    return datetime.now(timezone.utc).isoformat()

def connect(database):
    db = sqlite3.connect(database, timeout=30)
    db.execute('PRAGMA foreign_keys=ON')
    return db

def make_settings(source_sha256, whisper, summary):
    whisper, summary = str(whisper).strip(), str(summary).strip()
    if not whisper or not summary or len(whisper) > 200 or len(summary) > 200:
        raise ValueError('Enter valid transcription and summary model identifiers.')
    return {'source_sha256': source_sha256, 'whisper_model': whisper,
            'summary_model': summary, 'summary_method': 'audio_concise_v1', 'api': local_ai.active.api}

def summarize_audio(transcript, filename, model, progress=lambda message: None):
    pattern = r'(?m)^\[\d+(?:\.\d+)?[–-]\d+(?:\.\d+)?s\]'
    matches = list(re.finditer(pattern, transcript))
    if not matches:
        return ('No timestamped transcript segments were returned. '
                'Listen to the original recording; audio requires review.')
    records = [transcript[m.start():matches[i+1].start() if i+1 < len(matches) else len(transcript)].strip()
               for i, m in enumerate(matches)]
    sections = [('AUDIO', chunk) for chunk in highlights.chunks(records)]
    return highlights.summarize(sections, partial(live.ask, api=local_ai.active.api, model=model),
                                'Filename: ' + filename, progress)


def run_audio_job(database, file_id, source, run_id, settings,
                  transcript_override=None, summary_override=None):
    source = Path(source)
    try:
        with connect(database) as db:
            cursor = db.execute("UPDATE processing_runs SET status='running',started_utc=?,notes=? WHERE id=? AND status='queued'",
                                (utc(), 'Preparing audio analysis', run_id))
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.
            row = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='audio'", (file_id,)).fetchone()
        if not row or Path(row[0]).resolve(strict=True) != source.resolve(strict=True):
            raise ValueError('Registered audio no longer matches the selected source.')
        expected = row[1]
        if expected != settings['source_sha256'] or sha256(source) != expected:
            raise ValueError('Source audio changed since registration.')

        def progress(message):
            with connect(database) as db:
                db.execute('UPDATE processing_runs SET notes=? WHERE id=? AND status=?', (message, run_id, 'running'))

        def existing(kind):
            with connect(database) as db:
                result = db.execute('SELECT response_text FROM analysis_outputs WHERE file_id=? AND analysis_kind=? ORDER BY id DESC LIMIT 1',
                                    (file_id, kind)).fetchone()
            return result[0] if result else None

        def save_stage(kind, output, model):
            if not isinstance(output, str) or not output.strip():
                raise ValueError(f'Empty {kind} output.')
            if sha256(source) != expected:
                raise ValueError('Source audio changed during analysis.')
            timestamp = utc()
            with connect(database) as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT sha256 FROM files WHERE id=?', (file_id,)).fetchone()
                if not row or row[0] != expected:
                    raise ValueError('Audio registration changed during analysis.')
                if db.execute('SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind=?', (file_id,kind)).fetchone():
                    return
                stage = db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,started_utc,finished_utc)
                                      VALUES (?, ?, 'audio_processing', ?, 'completed', ?, ?)""",
                                   (file_id,kind,model,timestamp,timestamp))
                db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,response_text,created_utc)
                              VALUES(?,?,?,?,?,?)""", (file_id,stage.lastrowid,kind,model,output,timestamp))
                if kind == 'audio_summary':
                    card = db.execute('SELECT original_ai_card,editable_card,review_status,edited_utc FROM cards WHERE file_id=?',
                                      (file_id,)).fetchone()
                    if card is None:
                        db.execute("""INSERT INTO cards(file_id,original_ai_card,editable_card,review_status,generated_utc,model_id)
                                      VALUES(?,?,?,'needs_further_review',?,?)""", (file_id,output,output,timestamp,model))
                    elif card[2] == 'preliminary' and card[3] is None and card[0] == card[1]:
                        revised = (card[1] or '') + '\n\n=== UNREVIEWED AI AUDIO SUMMARY ===\n' + output
                        db.execute("""UPDATE cards SET editable_card=?,review_status='needs_further_review',generated_utc=?,model_id=?
                                      WHERE file_id=?""", (revised,timestamp,model,file_id))

        transcript = existing('audio_transcript')
        if transcript is None:
            progress('Transcribing audio')
            transcript = transcript_override(source) if transcript_override else live.transcribe(source, model=settings['whisper_model'])
            save_stage('audio_transcript', transcript, settings['whisper_model'])
        if existing('audio_summary') is None:
            progress('Summarizing transcript')
            summary = summary_override(transcript) if summary_override else summarize_audio(
                transcript, source.name, settings['summary_model'], progress)
            save_stage('audio_summary', summary, settings['summary_model'])
        with connect(database) as db:
            db.execute("UPDATE processing_runs SET status='completed',finished_utc=?,notes=? WHERE id=?",
                       (utc(),'Audio analysis completed; results require correction.',run_id))
        print(f'Audio job {run_id} completed.',flush=True)
    except Exception as error:
        try:
            with connect(database) as db:
                db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=?",
                           (utc(),str(error),run_id))
        finally:
            print(f'Audio job {run_id} failed: {error}',flush=True)
