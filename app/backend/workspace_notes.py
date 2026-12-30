"""Workspace note storage. Call writes inside a connection context."""

class NoteConflictError(ValueError):
    pass

def list_workspace_notes(db, workspace_id, query=''):
    return db.execute(
        """SELECT n.id, n.note, n.created_utc, n.updated_utc,
                  n.file_id, f.filename
           FROM workspace_notes n
           LEFT JOIN files f ON f.id=n.file_id
           WHERE n.workspace_id=? AND n.note LIKE ? ORDER BY n.created_utc, n.id""",
        (workspace_id, f'%{query}%'),
    ).fetchall()

def save_workspace_note(db, workspace_id, text, timestamp, note_id=None, version=None):
    if not text.strip():
        raise ValueError('A note cannot be empty.')
    if len(text) > 60000:
        raise ValueError('A note cannot exceed 60,000 characters.')
    db.execute('BEGIN IMMEDIATE')
    if not db.execute('SELECT 1 FROM investigation_workspaces WHERE id=?', (workspace_id,)).fetchone():
        raise ValueError('Workspace not found.')
    if note_id is None:
        cursor = db.execute(
            """INSERT INTO workspace_notes
               (workspace_id, note, created_utc, updated_utc)
               VALUES (?, ?, ?, ?)""",
            (workspace_id, text, timestamp, timestamp),
        )
        note_id = cursor.lastrowid
    else:
        cursor = db.execute(
            """UPDATE workspace_notes SET note=?, updated_utc=?
               WHERE id=? AND workspace_id=? AND updated_utc=?""",
            (text, timestamp, note_id, workspace_id, version),
        )
        if cursor.rowcount != 1:
            raise NoteConflictError('Note changed or is no longer available.')
    db.execute('UPDATE investigation_workspaces SET updated_utc=? WHERE id=?',
               (timestamp, workspace_id))
    return note_id
