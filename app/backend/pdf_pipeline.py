#!/usr/bin/env python3
"""Fresh-schema PDF indexing and OCR bridge for disposable integration testing.

The original PDF is always registered. OCR derivatives are separately registered
and linked. Resume reconciles after any completed stage. Original source files
are never changed. Uses the existing generate_long_index sections/ask implementation.
"""
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path
from datetime import datetime, timezone

import pymupdf
from registration import register, sha256
import document_analysis
import generate_long_index as generator


def utc():
    return datetime.now(timezone.utc).isoformat()


class EmptyOCR(ValueError):
    """OCR finished but returned no text on any page."""


def text_coverage(pdf):
    with pymupdf.open(pdf) as document:
        if document.needs_pass or not len(document):
            raise ValueError('PDF is protected or empty')
        return [len(page.get_text('text').strip()) for page in document]


def get_file(db, path):
    return db.execute('SELECT id,sha256 FROM files WHERE path=?', (str(path),)).fetchone()


def card_present(db, fid):
    return db.execute('SELECT 1 FROM cards WHERE file_id=?', (fid,)).fetchone() is not None


def page_issue(text):
    # Sparse text can be intentional. Never discard it, even on a flagged page.
    words = re.findall(r"[^\W_]+", text)
    letters = sum(map(len, words))
    if not text.strip():
        return "No extractable text"
    if letters < 60:
        return "Very little text"
    if (letters < len("".join(text.split())) * .6 or
            sum(len(w) <= 2 for w in words) > .65 * len(words) or
            text.count("�") > letters * .02):
        return "Possibly garbled text"
    return ""


def pdf_highlights(sections, checkpoint=None):
    flagged = [str(s["pages"][0]) for s in sections
               if page_issue(s["text"].split("---\n", 1)[-1])]
    card = document_analysis.analyze("".join(s["text"] for s in sections), generator.ask,
                                     checkpoint=checkpoint, pages=sections,
                                     document_mode=getattr(checkpoint, "mode", "quick"))
    if flagged and card and card.strip():
        return ("Check text quality on pages " + ", ".join(flagged)
                + ". Sparse or garbled text may omit visible content. Review PDF pages before relying on this card.\n\n" + card)
    return card


def index_card(db_path, pdf, fid, *, inject_failure=None, checkpoint=None):
    """Generate and commit a card, once; saves API result atomically with card/run."""
    with closing(sqlite3.connect(db_path)) as db, db:
        if card_present(db, fid):
            return 'already_indexed'
    sections = generator.sections(pdf, by_page=True)
    if not sections:
        raise ValueError('PDF contains no indexable text')
    card = pdf_highlights(sections, checkpoint)
    with closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT path,sha256 FROM files WHERE id=?', (fid,)).fetchone()
        if row is None or Path(row[0]).resolve() != pdf or sha256(pdf) != row[1]:
            raise ValueError('Registered source changed during AI indexing')
        if not card_present(db, fid):
            db.execute('INSERT INTO cards(file_id,original_ai_card,editable_card,review_status,generated_utc,model_id) VALUES(?,?,?,?,?,?)',
                       (fid,card,card,'needs_further_review',utc(),generator.MODEL))
            db.execute('INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,started_utc,finished_utc) VALUES(?,?,?,?,?,?,?)',
                       (fid,'ai_index','generate_long_index.py',generator.MODEL,'completed',utc(),utc()))
        db.commit()
    if inject_failure == 'after_card':
        raise RuntimeError('INJECTED INTERRUPTION after card commit')
    return 'indexed'


def process_pdf(database, source, *, ocr_dir, ocr_command='ocrmypdf', inject_failure=None, checkpoint=None):
    database = Path(database).resolve(strict=True)
    source = Path(source).resolve(strict=True)
    ocr_dir = Path(ocr_dir).resolve()
    if source.suffix.lower() != '.pdf' or not source.is_file():
        raise ValueError('Expected an existing PDF')
    original_hash = sha256(source)
    registered = register(database,source,'pdf')
    source_id = registered['id']
    coverage = text_coverage(source)
    if all(coverage):
        result = index_card(database,source,source_id,inject_failure=inject_failure,checkpoint=checkpoint)
        return {'source_id':source_id,'derivative_id':None,'status':result}

    # OCR is a separate derivative; never overwrite the original or re-OCR it in place.
    # Use source digest in filename to avoid collisions with other source PDFs.
    derivative = (ocr_dir / f'{source.stem}__{original_hash[:16]}_OCR.pdf').resolve()
    if derivative == source or derivative.is_relative_to(source.parent) and derivative == source:
        raise ValueError('OCR output path collides with original')
    with closing(sqlite3.connect(database,timeout=30)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        row = db.execute('SELECT id,source_sha256,status,derivative_sha256,derivative_file_id FROM ocr_jobs WHERE source_file_id=?', (source_id,)).fetchone()
        if row and row[1] != original_hash:
            raise ValueError('OCR job source hash mismatch')
        if not row:
            db.execute('INSERT INTO ocr_jobs(source_file_id,source_sha256,status,derivative_path,created_utc,updated_utc) VALUES(?,?,?,?,?,?)',
                       (source_id,original_hash,'pending',str(derivative),utc(),utc()))
        else:
            stored_path=db.execute('SELECT derivative_path FROM ocr_jobs WHERE id=?',(row[0],)).fetchone()[0]
            if stored_path != str(derivative):
                # Existing archives may reference an earlier output directory.
                saved = Path(stored_path or '')
                if (saved.resolve() != saved or saved == source
                        or not saved.name.endswith(f'__{original_hash[:16]}_OCR.pdf')):
                    raise ValueError('OCR derivative path changed')
                if saved.parent == ocr_dir or (row[3] and saved.is_file()):
                    derivative = saved
                elif (row[2] == 'pending' and not row[3] and not row[4]
                      and saved.parent.is_dir() and not saved.exists() and not derivative.exists()):
                    # A failed first attempt reserved a filename but produced no copy.
                    db.execute('UPDATE ocr_jobs SET derivative_path=?,updated_utc=? WHERE id=?',
                               (str(derivative), utc(), row[0]))
                else:
                    raise ValueError('Check the recorded OCR folder and copy before retrying.')
        db.commit()
    if not derivative.is_file():
        if row and row[2] in ('ocr_ready','indexed'):
            raise ValueError('Recorded derivative missing; manual inspection needed')
        if derivative.parent != ocr_dir.resolve():
            raise ValueError('Cannot write outside the current OCR folder')
        ocr_dir.mkdir(parents=True, exist_ok=True)
        task=[ocr_command,'--skip-text','--output-type','pdf','--no-overwrite',str(source),str(derivative)]
        completed=subprocess.run(task,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=600)
        if completed.returncode:
            raise RuntimeError(f'OCR failed ({completed.returncode}): {completed.stdout[-2500:]}')
    derivative_hash=sha256(derivative)
    if row and row[3] and row[3] != derivative_hash:
        raise ValueError('OCR derivative checksum changed')
    derivative_coverage = text_coverage(derivative)
    missing_pages = [
        number for number, count in enumerate(derivative_coverage, 1)
        if not count
    ]
    if len(missing_pages) == len(derivative_coverage):
        raise EmptyOCR('OCR result has no extractable text; manual review required')
    if sha256(source) != original_hash:
        raise ValueError('Source changed during OCR')
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE ocr_jobs SET status=?,derivative_sha256=?,updated_utc=? WHERE source_file_id=?',
                   ('ocr_ready',derivative_hash,utc(),source_id))
        db.commit()
    if inject_failure == 'after_ocr':
        raise RuntimeError('INJECTED INTERRUPTION after OCR')
    registration=register(database,derivative,'pdf')
    derivative_id=registration['id']
    if derivative_id == source_id:
        raise ValueError('OCR derivative has same identity as original')
    card_status=index_card(database,derivative,derivative_id, checkpoint=checkpoint,
                           inject_failure='after_card' if inject_failure=='after_card' else None)

    if missing_pages:
        page_numbers = [str(number) for number in missing_pages]
        if len(page_numbers) == 1:
            page_label = 'Page ' + page_numbers[0] + ' has'
        elif len(page_numbers) == 2:
            page_label = 'Pages ' + ' and '.join(page_numbers) + ' have'
        else:
            page_label = (
                'Pages ' + ', '.join(page_numbers[:-1])
                + ', and ' + page_numbers[-1] + ' have'
            )
        warning = (
            'INCOMPLETE TEXT — ' + page_label
            + ' no extractable text. This card is based on the remaining pages. '
              'Inspect the original and OCR copy; the card requires correction.'
        )
        with closing(sqlite3.connect(database, timeout=30)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                'SELECT editable_card, review_notes FROM cards WHERE file_id=?',
                (derivative_id,),
            ).fetchone()
            if not row:
                raise ValueError('OCR card missing while recording coverage warning')
            editable = row[0] or ''
            notes = row[1] or ''
            if warning not in editable:
                editable = warning + '\n\n' + editable
            if warning not in notes:
                notes = (notes + '\n' if notes else '') + warning
            db.execute(
                """UPDATE cards
                   SET editable_card=?, review_notes=?, review_status='needs_further_review'
                   WHERE file_id=?""",
                (editable, notes, derivative_id),
            )
            db.commit()

    # Finalize provenance and job in one transaction, including history.
    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        if not card_present(db, derivative_id):
            raise ValueError('OCR card missing at finalization')
        if sha256(source) != original_hash or sha256(derivative) != derivative_hash:
            raise ValueError('File changed before OCR provenance commit')
        existing = db.execute('SELECT id FROM derivatives WHERE source_file_id=? AND derivative_file_id=?',
                              (source_id,derivative_id)).fetchone()
        if not existing:
            db.execute('INSERT INTO derivatives(source_file_id,derivative_file_id,kind,tool,created_utc) VALUES(?,?,?,?,?)',
                       (source_id,derivative_id,'ocr_pdf','OCRmyPDF/Tesseract',utc()))
            db.execute('INSERT INTO processing_runs(file_id,job_type,tool,status,started_utc,finished_utc,output_path,settings_json) VALUES(?,?,?,?,?,?,?,?)',
                       (source_id,'ocr','ocrmypdf','completed',utc(),utc(),str(derivative),
                        json.dumps({'source_sha256':original_hash,'derivative_sha256':derivative_hash})))
        db.execute('UPDATE ocr_jobs SET status=?,derivative_file_id=?,derivative_sha256=?,updated_utc=? WHERE source_file_id=?',
                   ('indexed',derivative_id,derivative_hash,utc(),source_id))
        db.commit()
    return {'source_id':source_id,'derivative_id':derivative_id,
            'status':card_status,'pages_without_text':missing_pages}


def configure_model(api=None, model=None):
    if api:
        if not api.startswith(('http://127.0.0.1:','http://localhost:')):
            raise ValueError('This experimental adapter only permits a local model endpoint')
        generator.API=api
    if model:
        generator.MODEL=model
