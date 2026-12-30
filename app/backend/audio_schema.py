"""Reversible, validated audio-type schema migration for a local test database."""
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


def quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def enable_audio(database, *, backup_dir=None, _test_fail_at=None):
    database = Path(database).resolve(strict=True)
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup_parent = Path(backup_dir).resolve() if backup_dir is not None else database.parent
    backup_path = backup_parent / (database.name + '.before_audio_' + timestamp + '_' + uuid.uuid4().hex[:8] + '.db')
    with sqlite3.connect(database, timeout=30) as db:
        original_sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='files'").fetchone()
        if not original_sql:
            raise ValueError('The files table was not found.')
        original_sql = original_sql[0]
        old_check = "media_type IN ('pdf','image','video')"
        new_check = "media_type IN ('pdf','image','video','audio')"
        if new_check in original_sql:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_details'").fetchone():
                raise ValueError('Audio is permitted but audio_details is missing; inspect the schema.')
            return None
        if original_sql.count(old_check) != 1:
            raise ValueError('The files media-type constraint differs from the expected schema.')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='files_audio_migration_tmp'").fetchone():
            raise ValueError('A temporary migration table already exists.')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='audio_details'").fetchone():
            raise ValueError('audio_details already exists but the files constraint does not match.')
        if db.execute("SELECT 1 FROM processing_runs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise ValueError('Processing is active. Wait for jobs to finish before migration.')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('The database failed its integrity check before migration.')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('The database already has foreign-key errors; no migration performed.')
        views = db.execute("SELECT name,sql FROM sqlite_master WHERE type='view' AND sql IS NOT NULL").fetchall()
        if any(re.search(r'\bfiles\b', sql, flags=re.I) for _, sql in views):
            raise ValueError('A database view refers to files; inspect it before migrating.')
        backup_parent.mkdir(parents=True, exist_ok=True)
        with backup_path.open('xb'):
            pass
        with sqlite3.connect(backup_path) as backup:
            db.backup(backup)

        triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL").fetchall()
        triggers = [(name, sql) for name, sql in triggers if re.search(r'\bfiles\b', sql, flags=re.I)]
        indexes = db.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='files' AND sql IS NOT NULL").fetchall()
        new_sql = original_sql.replace(old_check, new_check, 1)
        new_sql, replacements = re.subn(r'^CREATE\s+TABLE\s+files\b', 'CREATE TABLE files_audio_migration_tmp', new_sql, count=1, flags=re.I)
        if replacements != 1:
            raise ValueError('Could not safely construct the replacement files table.')

        db.execute('PRAGMA foreign_keys=OFF')
        db.execute('ATTACH DATABASE ? AS migration_baseline', (str(backup_path),))
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute(new_sql)
            db.execute('INSERT INTO files_audio_migration_tmp SELECT * FROM files')
            for name, _ in triggers:
                db.execute('DROP TRIGGER ' + quote_identifier(name))
            db.execute('DROP TABLE files')
            if _test_fail_at == 'after_drop':
                raise RuntimeError('Injected migration failure after table drop')
            db.execute('ALTER TABLE files_audio_migration_tmp RENAME TO files')
            for _, sql in indexes:
                db.execute(sql)
            for _, sql in triggers:
                db.execute(sql)
            db.execute("""CREATE TABLE audio_details (
                file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                duration_seconds REAL CHECK(duration_seconds IS NULL OR duration_seconds >= 0),
                audio_codec TEXT, sample_rate INTEGER, channels INTEGER,
                metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json))
            )""")
            different = db.execute("SELECT COUNT(*) FROM (SELECT * FROM main.files EXCEPT SELECT * FROM migration_baseline.files)").fetchone()[0]
            missing = db.execute("SELECT COUNT(*) FROM (SELECT * FROM migration_baseline.files EXCEPT SELECT * FROM main.files)").fetchone()[0]
            if different or missing:
                raise ValueError('File records changed during migration; rolling back.')
            if db.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Foreign-key validation failed; rolling back.')
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Integrity validation failed; rolling back.')
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.execute('DETACH DATABASE migration_baseline')
            db.execute('PRAGMA foreign_keys=ON')
    return backup_path
