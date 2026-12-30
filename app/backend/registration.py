#!/usr/bin/env python3
"""Unified registration adapter for clean archive schema v1.

Uses verified utilities from the *existing* image/video registration scripts
loaded by integration test, without modifying the old archive or scripts.
"""
from contextlib import closing
import hashlib
import json
import sqlite3
import math
from datetime import datetime, timezone
from pathlib import Path
import media_support


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def register(database, filename, kind, *, image_module=None, video_module=None):
    path = Path(filename).expanduser().resolve(strict=True)
    if kind not in {'pdf', 'image', 'video', 'audio','document'}:
        raise ValueError(f'Invalid media type: {kind}')
    if not path.is_file():
        raise ValueError('Not a regular file')
    digest = sha256(path)
    size = path.stat().st_size
    details = None
    card = None
    if kind == 'document':
        from text_documents import EXTENSIONS
        if path.suffix.lower() not in EXTENSIONS:
            raise ValueError("Unsupported text document.")
    elif kind == 'pdf':
        import pymupdf
        with pymupdf.open(path) as doc:
            if not doc.is_pdf or len(doc) < 1:
                raise ValueError('Invalid or empty PDF')
    elif kind == 'image' and path.suffix.lower() in media_support.HEIF:
        width, height = media_support.heif_details(path)
        fmt = path.suffix[1:].upper()
        details = (fmt, width, height, "{}")
        card = (f"Image registration card — preliminary\nFilename: {path.name}\nFormat: {fmt}\n"
                f"Dimensions: {width or '?'} × {height or '?'} pixels")
    elif kind == 'image':
        if image_module is None:
            raise ValueError('Image metadata reader not supplied')
        from PIL import Image
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            fmt, width, height = img.format, *img.size
            metadata = image_module.read_metadata(img)
        details = (fmt, width, height, json.dumps(metadata, ensure_ascii=False))
        card = image_module.make_card(path, fmt, width, height, metadata)
    elif kind == 'video':
        if video_module is None:
            raise ValueError('Video metadata reader not supplied')
        meta = media_support.probe(path, "video")
        stream = next((s for s in meta.get('streams', []) if s.get('codec_type') == 'video'), None)
        if not stream:
            raise ValueError('No video stream')
        fmt = meta.get('format', {})
        audio = [s.get('codec_name', 'unknown') for s in meta.get('streams', []) if s.get('codec_type') == 'audio']
        duration = fmt.get('duration')
        details = (float(duration) if duration is not None else None,
                   stream.get('width'), stream.get('height'), stream.get('codec_name'),
                   stream.get('avg_frame_rate') or stream.get('r_frame_rate'),
                   ', '.join(audio), fmt.get('tags', {}).get('creation_time'),
                   json.dumps(meta, ensure_ascii=False))
        card = '\n'.join(['Video registration card — preliminary', f'Filename: {path.name}',
                          f'Duration: {video_module.duration_text(duration)}',
                          f'Resolution: {stream.get("width") or "?"} × {stream.get("height") or "?"}',
                          f'Video codec: {stream.get("codec_name", "unknown")}',
                          'Description, provenance, and tags require review.'])

    else:
        meta = media_support.probe(path, "audio")
        stream = next((s for s in meta.get('streams', []) if s.get('codec_type') == 'audio'), None)
        if not stream:
            raise ValueError('No audio stream')
        raw_duration = meta.get('format', {}).get('duration')
        try:
            duration = float(raw_duration) if raw_duration is not None else None
        except (ValueError, TypeError):
            duration = None
        if duration is not None and (not math.isfinite(duration) or duration < 0):
            duration = None
        try:
            sample_rate = int(stream.get('sample_rate'))
            if sample_rate <= 0: sample_rate = None
        except (ValueError, TypeError):
            sample_rate = None
        channels = stream.get('channels')
        if not isinstance(channels, int) or channels <= 0: channels = None
        codec = stream.get('codec_name', 'unknown')
        details = (duration, codec, sample_rate, channels, json.dumps(meta, ensure_ascii=False))
        duration_text = f'{duration:.1f} seconds' if duration is not None else 'unknown'
        card = '\n'.join([
            'Audio registration card — preliminary', f'Filename: {path.name}',
            f'Duration: {duration_text}', f'Audio codec: {codec}',
            'No transcript generated yet. Description, provenance, and tags require review.',
        ])

    with closing(sqlite3.connect(database, timeout=20)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        with db:
            # Source identity is a content hash. A different path to the same bytes
            # is treated as duplicate; different bytes at the same path are a conflict.
            same_path = db.execute('SELECT id,sha256 FROM files WHERE path=?', (str(path),)).fetchone()
            if same_path:
                if same_path[1] != digest:
                    raise ValueError(f'Existing registered file changed at path: {path}')
                return {'id': same_path[0], 'status': 'already_registered', 'media_type': kind}
            same_hash = db.execute('SELECT id,media_type FROM files WHERE sha256=?', (digest,)).fetchone()
            if same_hash:
                if same_hash[1] != kind:
                    raise ValueError('Same bytes already registered under another media type')
                return {'id': same_hash[0], 'status': 'identical_content', 'media_type': kind}
            cur = db.execute('INSERT INTO files(path,filename,media_type,sha256,size_bytes,registered_utc) VALUES(?,?,?,?,?,?)',
                             (str(path), path.name, kind, digest, size, now()))
            fid = cur.lastrowid
            if kind == 'image':
                db.execute('INSERT INTO image_details(file_id,format,width,height,metadata_json) VALUES(?,?,?,?,?)',
                           (fid, *details))
            elif kind == 'video':
                duration, width, height, codec, frame_rate, audio, created, metadata = details
                db.execute('INSERT INTO video_details(file_id,duration_seconds,width,height,video_codec,frame_rate,audio_codecs,video_date,metadata_json) VALUES(?,?,?,?,?,?,?,?,?)',
                           (fid, duration, width, height, codec, frame_rate, audio, created, metadata))
            elif kind == 'audio':
                duration, codec, sample_rate, channels, metadata = details
                db.execute("""INSERT INTO audio_details
                           (file_id,duration_seconds,audio_codec,sample_rate,channels,metadata_json)
                           VALUES (?,?,?,?,?,?)""",
                           (fid,duration,codec,sample_rate,channels,metadata))
            if card:
                db.execute('INSERT INTO cards(file_id,original_ai_card,editable_card,review_status) VALUES(?,?,?,?)',
                           (fid,card,card,'preliminary'))
            db.execute('INSERT INTO processing_runs(file_id,job_type,tool,status,started_utc,finished_utc) VALUES(?,?,?,?,?,?)',
                       (fid,'registration','unified_registration_v1','completed',now(),now()))
            return {'id': fid, 'status': 'registered', 'media_type': kind}
