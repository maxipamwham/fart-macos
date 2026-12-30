"""Experimental local image analysis, separated from the web interface."""
import base64
from contextlib import closing
import io
import sqlite3
import model_responses
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps
from registration import sha256
from media_support import image_path

DEFAULT_MODEL = 'qwen2.5-vl-7b-instruct'
PROMPT = (
    'Create a preliminary image analysis for a searchable archive. '
    'In under 80 words, highlight the main subject and distinctive visible details. '
    'If identity or purpose is unclear, describe appearance and uncertainty. '
    'Suggest up to four concise search tags based on visible details, one per line without numbering or bullets. '
    'You may cautiously describe whether it appears to be a photograph, '
    'illustration, or other artwork. AI generation cannot be established from '
    'appearance alone; do not claim proof. Do not guess identity, ethnicity, '
    'cultural affiliation, location, event, or purpose. Do not invent context.'
)

def utc():
    return datetime.now(timezone.utc).isoformat()

def connect(database):
    db = sqlite3.connect(database, timeout=30)
    db.execute('PRAGMA foreign_keys=ON')
    return db

def analyze_image(source, model, api=None, *, prompt=PROMPT):
    with image_path(source) as decoded, Image.open(decoded) as image:
        image = ImageOps.exif_transpose(image)
        image.thumbnail((1600, 1600))
        buffer = io.BytesIO()
        image.convert('RGB').save(buffer, format='JPEG', quality=90)
    encoded = base64.b64encode(buffer.getvalue()).decode('ascii')
    payload = {
        'model': model, 'temperature': 0.1, 'max_tokens': 240 if prompt == PROMPT else 700,
        'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': prompt},
            {'type': 'image_url', 'image_url': {
                'url': 'data:image/jpeg;base64,' + encoded,
            }},
        ]}],
    }
    return model_responses.complete(api, payload, "vision")


def run_image_job(database, file_id, source, run_id, model, analyzer=None):
    source = Path(source)
    analyzer = analyzer or analyze_image
    try:
        with closing(connect(database)) as db, db:
            cursor = db.execute(
                """UPDATE processing_runs SET status='running', started_utc=?
                   WHERE id=? AND file_id=? AND status='queued'""",
                (utc(), run_id, file_id),
            )
            if cursor.rowcount != 1:
                return  # Cancelled or already claimed.
            row = db.execute(
                "SELECT path, sha256 FROM files WHERE id=? AND media_type='image'",
                (file_id,),
            ).fetchone()
        if not row or Path(row[0]).resolve(strict=True) != source.resolve(strict=True):
            raise ValueError('Registered image no longer matches the selected source.')
        expected_hash = row[1]
        if sha256(source) != expected_hash:
            raise ValueError('Source image changed since registration.')
        answer = analyzer(source, model)
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError('The image model returned an empty response.')
        if sha256(source) != expected_hash:
            raise ValueError('Source image changed during analysis.')

        timestamp = utc()
        with closing(connect(database)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                "SELECT path, sha256 FROM files WHERE id=? AND media_type='image'",
                (file_id,),
            ).fetchone()
            if not row or row[1] != expected_hash or Path(row[0]).resolve(strict=True) != source.resolve(strict=True):
                raise ValueError('Image registration changed during analysis.')
            existing = db.execute(
                "SELECT 1 FROM analysis_outputs WHERE file_id=? AND analysis_kind='image_analysis'",
                (file_id,),
            ).fetchone()
            if existing:
                db.execute(
                    """UPDATE processing_runs SET status='completed', finished_utc=?,
                       notes=? WHERE id=?""",
                    (timestamp, 'An image analysis was already saved.', run_id),
                )
                return

            db.execute(
                """INSERT INTO analysis_outputs
                   (file_id, processing_run_id, analysis_kind, model_id, prompt,
                    response_text, created_utc)
                   VALUES (?, ?, 'image_analysis', ?, ?, ?, ?)""",
                (file_id, run_id, model, PROMPT, answer, timestamp),
            )
            card = db.execute(
                """SELECT original_ai_card, editable_card, review_status, edited_utc
                   FROM cards WHERE file_id=?""",
                (file_id,),
            ).fetchone()
            if card is None:
                db.execute(
                    """INSERT INTO cards
                       (file_id, original_ai_card, editable_card, review_status,
                        generated_utc, model_id)
                       VALUES (?, ?, ?, 'needs_further_review', ?, ?)""",
                    (file_id, answer, answer, timestamp, model),
                )
                note = 'AI analysis added as a new card; requires correction.'
            elif (card[2] == 'preliminary' and card[3] is None
                    and card[0] == card[1]):
                updated = (card[1] or '') + '\n\n=== UNREVIEWED AI IMAGE ANALYSIS ===\n' + answer
                db.execute(
                    """UPDATE cards SET editable_card=?, review_status='needs_further_review',
                       generated_utc=?, model_id=? WHERE file_id=?""",
                    (updated, timestamp, model, file_id),
                )
                note = 'AI analysis added to the unedited registration card; requires correction.'
            else:
                note = 'AI analysis saved separately; existing card preserved.'
            db.execute(
                """UPDATE processing_runs SET status='completed', finished_utc=?, notes=?
                   WHERE id=?""",
                (timestamp, note, run_id),
            )
        print(f'Image job {run_id} completed.', flush=True)
    except Exception as error:
        try:
            with closing(connect(database)) as db, db:
                db.execute(
                    """UPDATE processing_runs SET status='failed', finished_utc=?, error_text=?
                       WHERE id=?""",
                    (utc(), str(error), run_id),
                )
        finally:
            print(f'Image job {run_id} failed: {error}', flush=True)
