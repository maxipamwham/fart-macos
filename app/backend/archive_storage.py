"""On-demand storage inventory. Never infer disposal rights from a directory name."""
from html import escape
import os
import app_paths
from pathlib import Path
import stat


def size_label(size):
    for unit in ('bytes', 'KiB', 'MiB', 'GiB', 'TiB'):
        if size < 1024 or unit == 'TiB':
            return f'{size:,} bytes' if unit == 'bytes' else f'{size:,.1f} {unit}'
        size /= 1024


def inventory(folder):
    """Count logical file sizes without following links or opening file contents."""
    count = total = skipped = 0
    pending = [folder]
    while pending:
        current = pending.pop()
        try:
            if not stat.S_ISDIR(current.lstat().st_mode):
                skipped += 1
                continue
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(info.st_mode):
                            count += 1
                            total += info.st_size
                        else:
                            skipped += 1
                    except OSError:
                        skipped += 1
        except FileNotFoundError:
            if current == folder:
                return 'Folder absent'
            skipped += 1
        except OSError:
            if current == folder:
                return 'Unavailable'
            skipped += 1
    suffix = f' · Partial count ({skipped} skipped)' if skipped else ''
    return f'{count:,} files · {size_label(total)}{suffix}'


def storage_page(database, output, ocr_paths):
    def row(title, path, note, blocked=False):
        usage = 'Skipped linked folder' if blocked else inventory(path)
        return (f'<tr><td><strong>{title}</strong><br><code style="overflow-wrap:anywhere">'
                f'{escape(str(path))}</code></td><td>{usage}</td><td>{note}</td></tr>')

    rows = []
    locations = [(output, '')]
    legacy = app_paths.LEGACY_OUTPUT
    if legacy and legacy.is_dir():
        locations.extend([(legacy / output.name, 'Legacy archive '), (legacy, 'Legacy ')])
    for base, prefix in locations:
        skip = base.parent.is_symlink() or base.is_symlink()
        frames = base if prefix else app_paths.CACHE / output.name
        skip_frames = skip if prefix else frames.is_symlink() or frames.parent.is_symlink()
        ocr = base / 'ocr'
        references = sum(Path(p).parent == ocr for p in ocr_paths)
        rows.append(row(prefix + 'OCR copies', ocr,
                        f'Keep for research. {references} OCR paths recorded here by this archive.', skip))
        rows.append(row(prefix + 'Temporary video frames', frames / 'video_frames',
                        'Working files. Saved JPEGs and frame checkpoints are in the database.', skip_frames))
        rows.append(row(prefix + 'Reanalysis runs', base / 'reanalysis_runs',
                        'May contain unfinished work or older analysis databases. Preserve for review.', skip))

    other = {Path(p).parent for p in ocr_paths} - {base / 'ocr' for base, _ in locations}
    for folder in sorted(other):
        rows.append(f'<tr><td>Recorded OCR folder<br><code style="overflow-wrap:anywhere">'
                    f'{escape(str(folder))}</code></td><td>Not scanned</td>'
                    '<td>Preserve these linked copies with your backups.</td></tr>')

    folders = ''.join(row(title, app_paths.archive_folder(database, title), note) for title, note in (
        ('Backups', 'Keep verified recovery copies.'),
        ('Workspace History', 'May contain the only copy of notes from deleted workspaces.'),
        ('Exports', 'ZIP files may include original research and notes.')))
    return f"""<section class="panel"><a href="/settings">Back to Settings</a>
<h1>Storage</h1><p><strong>{escape(database.name)}</strong> · {size_label(database.stat().st_size)} (database file only)</p>
<code style="overflow-wrap:anywhere">{escape(str(database))}</code>
<p><strong>Keep OCR copies and original files with your backups.</strong> A database backup does not include them.
Legacy folders can serve several archives. Zero references in this archive does not mean a folder is safe to delete.</p>
<h2>Processing files</h2><table><thead><tr><th>Folder</th><th>Contents</th><th>What to keep</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<h2>Default archive folders</h2><p>Other archives may share these locations. Custom destinations are not scanned.</p>
<table><thead><tr><th>Folder</th><th>Contents</th><th>What to keep</th></tr></thead><tbody>{folders}</tbody></table>
<p>Read-only snapshot of file sizes. Counts may change during processing. Links and inaccessible entries are skipped.</p>
<a href="/storage">Refresh storage report</a></section>"""
