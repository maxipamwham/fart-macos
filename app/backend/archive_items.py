"""Resolve archive item identities and maintain references to original files."""
import document_checkpoints
import hmac
from pathlib import Path
import stat

from registration import sha256
from unified_inbox import kind
from workspace_history import signature


# The pipeline registers the copy before indexing and commits the final link
# afterwards. Only hide a pending copy when both registered identities match.
PENDING_OCR = """SELECT copy.id AS copy_id, src.id AS original_id
                 FROM ocr_jobs job JOIN files src ON src.id=job.source_file_id
                 JOIN files copy ON copy.path=job.derivative_path
                 WHERE job.status='ocr_ready' AND copy.id<>src.id
                   AND src.sha256=job.source_sha256 AND copy.sha256=job.derivative_sha256"""


def original_ids(db, ids):
    """Resolve old links and mixed selections in order, once per original."""
    ids = list(dict.fromkeys(map(int, ids)))
    mapping = {}
    for start in range(0, len(ids), 500):
        group = ids[start:start + 500]
        slots = ",".join("?" for _ in group)
        mapping.update(db.execute(f"""SELECT copy_id, original_id FROM ({PENDING_OCR})
                                      WHERE copy_id IN ({slots})""", group))
        mapping.update(db.execute(f"""SELECT derivative_file_id, source_file_id FROM derivatives
                                      WHERE kind='ocr_pdf' AND derivative_file_id IN ({slots})""", group))
    return list(dict.fromkeys(mapping.get(fid, fid) for fid in ids))


def prepare_views(db):
    """These views exist only on this request's connection."""
    db.execute("""CREATE TEMP VIEW item_workspaces AS
                  SELECT wf.workspace_id, COALESCE(d.source_file_id, wf.file_id) AS file_id,
                         MIN(wf.added_utc) AS added_utc
                  FROM workspace_files wf LEFT JOIN derivatives d
                    ON d.derivative_file_id=wf.file_id AND d.kind='ocr_pdf'
                  GROUP BY wf.workspace_id, COALESCE(d.source_file_id, wf.file_id)""")
    # An explicit review on the original wins. Otherwise retain the latest copy review.
    db.execute(f"""CREATE TEMP VIEW archive_items AS
                  SELECT f.*, c.editable_card, c.generated_utc AS card_generated_utc,
                         c.model_id AS card_model_id,
                         COALESCE(ir.status, (
                             SELECT r.status FROM derivatives d
                             JOIN archive_item_reviews r ON r.file_id=d.derivative_file_id
                             WHERE d.source_file_id=f.id AND d.kind='ocr_pdf'
                             ORDER BY r.updated_utc DESC, d.id DESC LIMIT 1
                         ), 'preliminary') AS review_status
                  FROM files f LEFT JOIN cards c ON c.file_id=f.id
                  LEFT JOIN archive_item_reviews ir ON ir.file_id=f.id
                  WHERE NOT EXISTS (SELECT 1 FROM derivatives d
                      WHERE d.derivative_file_id=f.id AND d.kind='ocr_pdf')
                    AND f.id NOT IN (SELECT copy_id FROM ({PENDING_OCR}))""")


def without_sections(db):
    """Filter originals, counting partial runs and analyses saved on OCR copies."""
    clause = "f.media_type IN ('pdf','document')"
    if document_checkpoints.available(db):
        clause += """ AND f.id NOT IN (
            SELECT COALESCE(d.source_file_id, r.file_id)
            FROM processing_runs r
            LEFT JOIN derivatives d ON d.kind='ocr_pdf' AND d.derivative_file_id=r.file_id
            WHERE r.file_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM document_checkpoints c WHERE c.run_id=r.id AND c.part>0))"""
    return clause


def detailed_candidates(db):
    """Recheck eligibility in the enqueue transaction as well as the preview."""
    prepare_views(db)
    return {row[0] for row in db.execute(f"""
        SELECT f.id FROM archive_items f WHERE {without_sections(db)}
        AND f.id NOT IN (
            SELECT COALESCE(d.source_file_id,r.file_id) FROM processing_runs r
            LEFT JOIN derivatives d ON d.kind='ocr_pdf' AND d.derivative_file_id=r.file_id
            WHERE r.status IN ('queued','running') AND r.file_id IS NOT NULL)""")}


def search(db, query, media, review, workspace, recent, processing="all", no_sections=False):
    # Match any member of a PDF family, but apply filters to the original.
    hits = "SELECT NULL AS original, NULL AS member, NULL AS job, NULL AS part, NULL AS rn WHERE 0"
    section_filter = "AND " + without_sections(db) if no_sections else ""
    if query and document_checkpoints.available(db):
        hits = """SELECT COALESCE(d.source_file_id,r.file_id),r.file_id,r.id,c.part,
                         row_number() OVER (PARTITION BY COALESCE(d.source_file_id,r.file_id)
                                            ORDER BY r.id DESC,c.part<0,abs(c.part))
                  FROM document_checkpoints c JOIN processing_runs r ON r.id=c.run_id
                  LEFT JOIN derivatives d ON d.kind='ocr_pdf' AND d.derivative_file_id=r.file_id
                  WHERE c.part<>0 AND c.summary LIKE :q"""
    return db.execute(f"""
        WITH hits(original,member,job,part,rn) AS ({hits}), analyzed AS (
            SELECT a.file_id, COALESCE(r.finished_utc, a.created_utc) AS processed_utc
            FROM analysis_outputs a
            LEFT JOIN processing_runs r ON r.id=a.processing_run_id AND r.status='completed'
            WHERE trim(a.response_text) != ''
            UNION ALL SELECT c.file_id, c.generated_utc FROM cards c JOIN files src ON src.id=c.file_id
            WHERE trim(c.original_ai_card) != '' AND src.media_type IN ('pdf','document')
        ), processed AS (
            SELECT COALESCE(d.source_file_id,a.file_id) AS file_id,
                   MAX(a.processed_utc) AS latest_utc
            FROM analyzed a
            LEFT JOIN derivatives d ON d.kind='ocr_pdf' AND d.derivative_file_id=a.file_id
            WHERE a.file_id IS NOT NULL GROUP BY COALESCE(d.source_file_id,a.file_id)
        )
        SELECT f.id, f.filename, f.media_type, f.registered_utc, f.review_status,
               h.member AS section_file,h.job AS section_job,h.part AS section_part
        FROM archive_items f
        LEFT JOIN hits h ON h.original=f.id AND h.rn=1
        LEFT JOIN processed p ON :processing!='all' AND p.file_id=f.id
        WHERE (:empty OR h.job IS NOT NULL OR EXISTS (
            SELECT 1 FROM files member
            LEFT JOIN cards c ON c.file_id=member.id
            WHERE member.id IN (SELECT f.id UNION ALL SELECT derivative_file_id FROM derivatives
                                WHERE source_file_id=f.id AND kind='ocr_pdf')
              AND (member.filename LIKE :q OR c.editable_card LIKE :q OR c.original_ai_card LIKE :q
                OR EXISTS (SELECT 1 FROM analysis_pdf_card_edits pe
                           WHERE pe.source_file_id=member.id AND pe.edited_text LIKE :q)
                OR EXISTS (SELECT 1 FROM workspace_files wf
                           JOIN investigation_workspaces w ON w.id=wf.workspace_id
                           WHERE wf.file_id=member.id AND w.title LIKE :q)
                OR EXISTS (SELECT 1 FROM analysis_outputs ao
                           LEFT JOIN analysis_output_edits ae ON ae.output_id=ao.id AND ae.source_file_id=ao.file_id
                           WHERE ao.file_id=member.id AND ao.analysis_kind IN
                             ('document_analysis','custom_extraction','image_analysis','pdf_analysis',
                              'video_frame_analysis','video_summary','video_transcript','audio_summary','audio_transcript')
                             AND (ao.response_text LIKE :q OR ae.edited_text LIKE :q)))
        ))
        {section_filter}
        AND (:processing='all' OR (p.file_id IS NOT NULL)=(:processing='processed'))
        AND (:media='all' OR f.media_type=:media)
        AND (:review='all' OR f.review_status=:review OR
             (:review='no_card' AND NOT EXISTS (
                 SELECT 1 FROM cards WHERE file_id IN (SELECT f.id UNION ALL
                     SELECT derivative_file_id FROM derivatives WHERE source_file_id=f.id AND kind='ocr_pdf'))))
        AND (:workspace='all' OR f.id IN (SELECT file_id FROM item_workspaces WHERE workspace_id=:workspace))
        AND (:recent=0 OR f.id IN (
            SELECT newest.id FROM archive_items newest WHERE NOT EXISTS (
                SELECT 1 FROM derivatives d WHERE d.derivative_file_id=newest.id)
            ORDER BY newest.registered_utc DESC, newest.id DESC LIMIT 47))
        ORDER BY p.latest_utc DESC, """ + ("f.registered_utc DESC, f.id DESC" if recent else "f.filename, f.id"),
        dict(empty=not query, q=f"%{query}%", media=media, review=review,
             workspace=workspace, recent=int(recent), processing=processing)).fetchall()


def add_member(db, workspace_id, file_id, timestamp):
    return db.execute("""INSERT OR IGNORE INTO workspace_files(workspace_id,file_id,added_utc)
                         SELECT ?,?,? WHERE NOT EXISTS (
                             SELECT 1 FROM derivatives d JOIN workspace_files wf ON wf.file_id=d.derivative_file_id
                             WHERE d.source_file_id=? AND d.kind='ocr_pdf' AND wf.workspace_id=?)""",
                      (workspace_id, file_id, timestamp, file_id, workspace_id)).rowcount


def missing_original(db, fid, target):
    row = db.execute("""SELECT id,path,filename,media_type,sha256,size_bytes
                        FROM files WHERE id=?""", (fid,)).fetchone()
    if (not row or row["path"].startswith("sample://") or original_ids(db, [fid]) != [fid]
            or db.execute("SELECT 1 FROM derivatives WHERE derivative_file_id=?", (fid,)).fetchone()):
        raise ValueError("Choose a registered original file.")
    if Path(row["path"]).is_file():
        raise ValueError("The original is available again. Refresh the archive item.")
    if db.execute("""SELECT 1 FROM processing_runs WHERE status IN ('queued','running')
                     AND (file_id=?1 OR file_id IN
                        (SELECT derivative_file_id FROM derivatives WHERE source_file_id=?1))""",
                  (fid,)).fetchone():
        raise ValueError("This item has queued or running work. Wait for it to finish before reconnecting.")
    if db.execute("SELECT 1 FROM files WHERE path=?", (str(target),)).fetchone():
        raise ValueError("That location is already registered. Choose another file.")
    return dict(row)


def file_stamp(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Choose a regular file.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def reconnect(db, database, fid, path, confirmation=None):
    """Verify twice across review and confirmation. Avoid a database write lock during hashing."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise ValueError("Choose a file or enter its full path.")
    target = candidate.resolve(strict=True)
    record = missing_original(db, fid, target)
    if kind(target) != record["media_type"]:
        raise ValueError("Choose a file of the original media type.")
    if record["media_type"] == "document" and target.suffix.lower() != Path(record["filename"]).suffix.lower():
        raise ValueError("Keep the original document extension so the correct text reader is used.")
    stamp = file_stamp(target)
    token = signature(database, (record, stamp), target, "reconnect-original")
    if confirmation is not None and (not confirmation.isascii() or not hmac.compare_digest(confirmation, token)):
        raise ValueError("The file or registration changed. Verify the location again.")
    if stamp[2] != record["size_bytes"] or sha256(target) != record["sha256"]:
        raise ValueError("The contents do not match the registered original. Choose an identical file.")
    if confirmation is not None:
        db.execute("BEGIN IMMEDIATE")
        if missing_original(db, fid, target) != record:
            raise ValueError("The registration changed. Verify the location again.")
    if file_stamp(target) != stamp or target.resolve(strict=True) != target:
        raise ValueError("The selected file changed during verification. Try again.")
    if confirmation is not None:
        db.execute("UPDATE files SET path=?, filename=? WHERE id=?", (str(target), target.name, fid))
    return record, target, token
