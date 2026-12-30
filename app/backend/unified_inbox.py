#!/usr/bin/env python3
"""Clean-schema Inbox scan, plan, preview, and registration executor.

A standalone candidate for a future UI backend. No legacy paths or DB names.
Registration only: never invokes OCR or AI. All modifications require --apply.
"""
from contextlib import closing
import argparse
import hashlib
import importlib.util
import json
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from registration import register, sha256

from media_support import HEIF

HERE = Path(__file__).resolve().parent
IMAGE = HEIF | {'.jpg','.jpeg','.png','.tif','.tiff','.webp'}
VIDEO = {'.mp4','.mov','.m4v','.avi','.mkv','.webm'}
AUDIO = {'.mp3','.wav','.m4a','.aac','.flac','.ogg','.opus','.aif','.aiff','.m4b'}

def kind(path):
    from text_documents import EXTENSIONS
    s = path.suffix.lower()
    if s in EXTENSIONS:
        return "document"
    return 'pdf' if s == '.pdf' else 'image' if s in IMAGE else 'video' if s in VIDEO else 'audio' if s in AUDIO else None

def connect_readonly(database):
    return sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)

def make_plan(inbox, database):
    inbox = Path(inbox).expanduser().resolve(strict=True)
    database = Path(database).expanduser().resolve(strict=True)
    if not inbox.is_dir():
        raise ValueError('Inbox must be an existing directory')
    with closing(connect_readonly(database)) as db:
        from archive_settings import documents_enabled
        documents = documents_enabled(db)
        paths = dict(db.execute('SELECT path,sha256 FROM files'))
        hashes = set(r[0] for r in db.execute('SELECT sha256 FROM files'))
    records = []
    seen = set()
    for path in sorted(inbox.iterdir(), key=lambda p:p.name.casefold()):
        if not path.is_file() or path.name.startswith('.'):
            continue
        media = kind(path)
        if media is None:
            continue
        resolved = path.resolve()
        digest = sha256(resolved)
        if media == "document" and not documents:
            status = "enable_documents"
        elif str(resolved) in paths:
            status = 'already_registered' if paths[str(resolved)] == digest else 'changed_on_disk'
        elif digest in hashes or digest in seen:
            status = 'identical_content'
        else:
            status = 'new'
        seen.add(digest)
        records.append({'path':str(resolved),'media_type':media,'sha256':digest,
                        'size_bytes':resolved.stat().st_size,'status':status})
    return {'format':'unified_inbox_plan_v1','created_utc':datetime.now(timezone.utc).isoformat(),
            'inbox':str(inbox),'database':str(database),'items':records}

def safe_plan(plan, selected_db=None):
    if plan.get('format') != 'unified_inbox_plan_v1':
        raise ValueError('Unknown plan format')
    inbox = Path(plan['inbox']).resolve(strict=True)
    db = Path(plan['database']).resolve(strict=True)
    if not inbox.is_dir():
        raise ValueError('Inbox no longer available')
    if selected_db is not None and Path(selected_db).resolve(strict=True) != db:
        raise ValueError('Plan points to a different database')
    return inbox,db

def load_media_modules(archive, output):
    archive = Path(archive).resolve(strict=True)
    output = Path(output).resolve(strict=True)
    with zipfile.ZipFile(archive) as z:
        modules = {}
        for name, filename in [('image','register_image_xmp_test.py'),('video','register_video_test.py')]:
            dest = output / filename
            dest.write_bytes(z.read(filename))
            spec = importlib.util.spec_from_file_location('unified_original_'+name, dest)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            modules[name] = mod
    return modules

def apply_plan(plan, media_modules):
    inbox, database = safe_plan(plan)
    results = []
    for item in plan['items']:
        if item['status'] not in {'new','identical_content','already_registered'}:
            results.append({'path':item['path'],'status':'held_'+item['status']})
            continue
        path = Path(item['path']).resolve(strict=True)
        if path.parent != inbox:  # no symlink escapes or unexpected subdirectory
            raise ValueError(f'Outside Inbox: {path}')
        if kind(path) != item['media_type']:
            raise ValueError(f'Unexpected type: {path}')
        if path.stat().st_size != item['size_bytes'] or sha256(path) != item['sha256']:
            raise ValueError(f'File changed since plan: {path}')
        out = register(database,path,item['media_type'],image_module=media_modules['image'],video_module=media_modules['video'])
        results.append({'path':str(path), **out})
    return results

def main():
    p = argparse.ArgumentParser(description='Clean-schema Inbox scan, plan, and registration')
    sub = p.add_subparsers(dest='action',required=True)
    s = sub.add_parser('scan',help='Build plan without changes')
    s.add_argument('--inbox',required=True)
    s.add_argument('--database',required=True)
    s.add_argument('--plan',required=True)
    a = sub.add_parser('run',help='Preview or apply plan')
    a.add_argument('plan')
    a.add_argument('--database',required=True,help='Expected DB path, protects against applying the wrong plan')
    a.add_argument('--apply',action='store_true')
    a.add_argument('--process-pdfs',action='store_true',help='Index PDF files after registration (requires --apply)')
    a.add_argument('--ocr-dir',help='Directory for separate searchable OCR derivatives')
    a.add_argument('--ai-api',help='Local model API (default LM Studio)')
    a.add_argument('--ai-model',help='Model identifier')
    args = p.parse_args()
    if args.action=='scan':
        plan = make_plan(args.inbox,args.database)
        dest=Path(args.plan).resolve()
        if dest.exists():
            raise SystemExit('Refusing to overwrite existing plan')
        dest.parent.mkdir(parents=True,exist_ok=True)
        dest.write_text(json.dumps(plan,indent=2),encoding='utf-8')
        print(json.dumps({'plan':str(dest),'statuses':{s:sum(i['status']==s for i in plan['items']) for s in sorted({i['status'] for i in plan['items']})}},indent=2))
    else:
        plan=json.loads(Path(args.plan).read_text(encoding='utf-8'))
        safe_plan(plan,args.database)
        if not args.apply:
            print(json.dumps({'mode':'preview','items':plan['items']},indent=2))
            return
        if args.process_pdfs and not args.ocr_dir:
            raise SystemExit('--process-pdfs requires --ocr-dir')
        # Load the existing metadata code into a transient location. Never edit source ZIP.
        import tempfile
        with tempfile.TemporaryDirectory(prefix='archive-media-modules-') as folder:
            modules=load_media_modules(HERE/'inbox_registration_sources.zip',folder)
            outputs=apply_plan(plan,modules)
        if args.process_pdfs:
            from pdf_pipeline import process_pdf, configure_model
            configure_model(args.ai_api, args.ai_model)
            for item in plan['items']:
                if item['media_type'] != 'pdf' or item['status'] == 'changed_on_disk':
                    continue
                pdf_path = Path(item['path']).resolve(strict=True)
                if pdf_path.parent != Path(plan['inbox']).resolve():
                    raise ValueError('PDF outside Inbox')
                if sha256(pdf_path) != item['sha256']:
                    raise ValueError('PDF changed since plan')
                outputs.append({'path':str(pdf_path),'processing':process_pdf(args.database,pdf_path,ocr_dir=args.ocr_dir)})
        print(json.dumps({'mode':'applied','items':outputs},indent=2))

if __name__=='__main__':main()
