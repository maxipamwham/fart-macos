"""Editable-card storage; original AI output and review status are retained."""
import hashlib

class CardConflictError(ValueError):
    pass

def card_version(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()

def load_card(db, source_id, card_id):
    return db.execute(
        """SELECT c.file_id, c.editable_card, c.review_status,
                  source.filename AS source_filename
           FROM cards c
           JOIN files source ON source.id=?
           WHERE c.file_id=? AND (
               c.file_id=source.id OR EXISTS (
                   SELECT 1 FROM derivatives d
                   WHERE d.source_file_id=source.id
                     AND d.derivative_file_id=c.file_id AND d.kind='ocr_pdf'
               )
           )""",
        (source_id, card_id),
    ).fetchone()

def save_card(db, source_id, card_id, content, expected_version, edited_utc):
    if len(content) > 60000:
        raise ValueError('Card text cannot exceed 60,000 characters.')
    db.execute('BEGIN IMMEDIATE')
    current = load_card(db, source_id, card_id)
    if not current:
        raise ValueError('The card is no longer available for this item.')
    if card_version(current['editable_card']) != expected_version:
        raise CardConflictError('The card changed after editing began.')
    db.execute(
        'UPDATE cards SET editable_card=?, edited_utc=? WHERE file_id=?',
        (content, edited_utc, card_id),
    )
