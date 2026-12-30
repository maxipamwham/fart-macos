"""Route-level tests with a disposable database, without starting another server."""
import csv
import html
import io
from pathlib import Path
import re
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
import server as app


def fields(page):
    return {key: html.unescape(value) for key, value in
            re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', page)}


class WorkspaceHistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        archive = patch.object(app, 'DB', self.base / 'trial.db')
        archive.start()
        app.DB.touch(exist_ok=False)
        self.addCleanup(archive.stop)
        self.original = self.base / 'source.pdf'
        self.original.write_text('original')
        with app.connect() as db:
            db.executescript((ROOT / 'db/schema_audio_v1.sql').read_text())
            db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                          VALUES(1,?,'source.pdf','pdf',?,8,'now')""", (str(self.original), 'a'*64))
            db.execute("INSERT INTO cards(file_id,editable_card) VALUES(1,'edited')")
            db.execute("INSERT INTO analysis_outputs(file_id,analysis_kind,response_text,created_utc) VALUES(1,'pdf_analysis','saved','now')")
            for wid in [1, 2]:
                db.execute("""INSERT INTO investigation_workspaces VALUES(?, '../Foo & Bar', 'Description',
                              'active','created','updated')""", (wid,))
                db.execute("INSERT INTO workspace_files VALUES(?,1,'today','reference','file note')", (wid,))
                db.execute("""INSERT INTO workspace_notes(workspace_id,file_id,note,created_utc,updated_utc)
                              VALUES(?,1,'Text <é>','start','end')""", (wid,))

    def page(self, path, data=None, status=200):
        handler = object.__new__(app.Handler)
        handler.path = path
        handler.wfile = io.BytesIO()
        handler.send_response = lambda code: setattr(handler, 'status', code)
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        if data is None:
            handler.do_GET()
        else:
            raw = urlencode(data, doseq=True).encode()
            handler.headers = {'Content-Length': str(len(raw))}
            handler.rfile = io.BytesIO(raw)
            handler.do_POST()
        result = handler.wfile.getvalue().decode()
        self.assertEqual(handler.status, status, result[-500:])
        return result

    def review(self, wid=1):
        page = self.page(f'/delete-workspace?id={wid}')
        self.assertIn('name="preserve" value="yes" checked', page)
        return fields(page)

    def edit_fields(self):
        body = self.page('/workspace?id=1')
        return fields(body.split('action="/edit-workspace">')[1].split('</form>')[0])

    def remove_fields(self):
        return fields(self.page('/remove-workspace-item?workspace_id=1&file_id=1'))

    def test_bulk_workspace_controls_in_both_views(self):
        with app.connect() as db:
            db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                          VALUES(2,?,'second.pdf','pdf',?,8,'now')""", (str(self.base/'second.pdf'), 'b'*64))
        for recent in ('0','1'):
            page = self.page('/?id=1&recent=' + recent)
            self.assertIn('Add this file to workspace', page)
            self.assertIn("typeof picker.showModal", page)
            self.assertIn("picker.setAttribute('open'", page)
            self.assertIn("picker.removeAttribute('open')", page)
            self.assertEqual(page.count('class="add-selection"'), 2)
            self.assertIn('form="archive-selection-form"', page)
            self.assertIn('id="detail-bulk" data-current="1" hidden', page)
            form = page.split('id="archive-selection-form">')[1].split('</form>')[0]
            self.assertIn(f'name="recent" value="{recent}"', form)
            self.assertEqual(form.count('name="file_id"'), 2)
            result = self.page('/add-selected-to-workspace', dict(file_id=[1,2], workspace_id=1, recent=recent))
            self.assertIn('Items received: <strong>2', result)
            self.assertIn('source.pdf — Already present', result)
            self.assertIn('second.pdf — ' + ('Added' if recent == '0' else 'Already present'), result)
            self.assertEqual('recent=1' in result.split('Return to archive results')[0].split('href=')[-1], recent == '1')
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM workspace_files WHERE workspace_id=1").fetchone()[0], 2)

    def test_rename_description_and_search(self):
        old = self.edit_fields()
        self.page('/edit-workspace', dict(old, title="  "), 409)
        self.page('/edit-workspace', dict(old, title="New", description="x"*501), 409)
        self.page('/edit-workspace', dict(old, title='New & revised',description='Evidence'),303)
        self.page('/edit-workspace', dict(old, title='Stale'),409)
        page = self.page('/workspace?id=1')
        self.assertIn('New &amp; revised',page)
        self.assertIn('Evidence',page)
        self.assertIn('source.pdf',page)
        self.assertIn('New &amp; revised',self.page('/?q=Evidence'))
        results = self.page('/?q=Text')
        self.assertIn('/workspace?id=1&amp;q=Text#notes',results)
        self.assertIn('1 matching note(s)',results)
        self.assertIn('Text &lt;é&gt;',self.page('/workspace?id=1&q=Text'))
        self.assertIn('No matching notes',self.page('/workspace?id=1&q=absent'))
        self.page('/edit-workspace', dict(self.edit_fields(), title='New'),303)
        self.assertNotIn('Evidence',self.page('/workspace?id=1'))

    def test_remove_preserves_notes_and_other_workspace(self):
        self.assertIn('/remove-workspace-item?workspace_id=1&amp;file_id=1',self.page('/workspace?id=1'))
        request = self.remove_fields()
        self.page('/remove-workspace-item',dict(request,workspace_id=2),409)
        self.page('/remove-workspace-item',request,303)
        self.page('/remove-workspace-item',request,409)
        page = self.page('/workspace?id=1')
        self.assertIn('0 item(s)',page)
        self.assertIn('file note',page)
        self.assertIn('Text &lt;é&gt;',page)
        self.assertIn('1 item(s)',self.page('/workspace?id=2'))
        self.assertEqual(self.original.read_text(),'original')
        with app.connect() as db:
            for table in ('files','cards','analysis_outputs','workspace_files'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM workspace_notes WHERE file_id=1').fetchone()[0],3)
        self.page('/add-to-workspaces', dict(workspace_id=1,file_id=1),303)
        self.page('/remove-workspace-item',request,409)
        self.assertIn('1 item(s)',self.page('/workspace?id=1'))

    def test_membership_change_and_closed_workspace(self):
        old = self.remove_fields()
        with app.connect() as db:
            db.execute("UPDATE workspace_files SET notes='Revised' WHERE workspace_id=1")
        self.page('/remove-workspace-item',old,409)
        request = self.remove_fields()
        edit = self.edit_fields()
        self.page('/workspace-status',dict(workspace_id=1,status='archived'),303)
        self.page('/remove-workspace-item',request,409)
        self.page('/edit-workspace',dict(edit,title='Renamed'),409)
        page = self.page('/workspace?id=1')
        self.assertIn('1 item(s)',page)
        self.assertNotIn('/remove-workspace-item',page)
        self.assertNotIn('/edit-workspace',page)

    def test_remove_ocr_pair_together(self):
        with app.connect() as db:
            db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                          VALUES(2,'copy.pdf','copy.pdf','pdf',?,8,'now')""", ('b'*64,))
            db.execute("INSERT INTO derivatives(source_file_id,derivative_file_id,kind,created_utc) VALUES(1,2,'ocr_pdf','now')")
            db.execute("INSERT INTO workspace_files VALUES(1,2,'today','reference','OCR note')")
        self.assertIn('1 item(s)',self.page('/workspace?id=1'))
        self.page('/remove-workspace-item',self.remove_fields(),303)
        page = self.page('/workspace?id=1')
        self.assertIn('0 item(s)',page)
        self.assertIn('OCR note',page)
        self.assertIn('file note',page)
        self.assertIn('Open OCR copy',self.page('/?id=1'))

    def export_fixture(self):
        with app.connect() as db:
            db.execute("UPDATE files SET sha256=? WHERE id=1", (app.sha256(self.original),))
            db.execute("UPDATE investigation_workspaces SET status='archived' WHERE id=1")
            other = self.base / 'second' / 'source.pdf'
            other.parent.mkdir()
            other.write_bytes(b'new copy')
            for fid, path in [(2,other),(3,self.base/'ocr.pdf')]:
                if fid == 3:
                    path.write_bytes(b'OCR text')
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?,?,?,'pdf',?,8,'now')""", (fid,str(path),path.name,app.sha256(path)))
                db.execute("INSERT INTO workspace_files(workspace_id,file_id,added_utc) VALUES(1,?,'now')",(fid,))
            db.execute("INSERT INTO derivatives(source_file_id,derivative_file_id,kind,created_utc) VALUES(1,3,'ocr_pdf','now')")
            db.execute("INSERT INTO analysis_output_edits VALUES(1,1,'correction','now')")
            db.execute("INSERT INTO analysis_outputs(file_id,analysis_kind,response_text,created_utc) VALUES(2,'audio_transcript','spoken','now')")

    def prepare_export(self, options=None):
        job = app.exports.Export(app.DB,1,options or set(app.exports.OPTIONS),self.base/'Exports')
        job.run(app.connect)
        self.assertEqual(job.state,'review',job.error)
        return job

    def test_export_closed_workspace(self):
        self.export_fixture()
        with patch.multiple(app, _workers=set(), _export_job=None):
            self.assertIn('Export workspace',self.page('/workspace?id=1'))
            form = self.page('/workspace-export?id=1')
            self.assertEqual(form.count("AI can invent details"),1)
            self.assertIn('value="originals" checked',form)
            self.assertNotIn('value="ocr" checked',form)
            self.page('/workspace-export',dict(workspace_id=1,folder=self.base/'Exports',
                      include=list(app.exports.OPTIONS),action='preview'),303)
            job = app._export_job
            for worker in list(app._workers):
                worker.join(5)
            self.assertEqual(job.state,'review',job.error)
            self.assertFalse(job.target.exists())
            review = self.page('/workspace-export?job='+job.key)
            self.assertIn("Estimated space",review)
            self.assertEqual(review.count("AI can invent details"),1)
            self.assertLess(review.index("AI can invent details"),review.index("Create ZIP"))
            self.page('/workspace-export',dict(job=job.key,action='create'),303)
            for worker in list(app._workers):
                worker.join(5)
            self.assertEqual(job.state,'complete',job.error)
            self.assertIn('Show in Finder',self.page('/workspace-export?job='+job.key))
        with zipfile.ZipFile(job.target) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.read('Original Files/1 - source.pdf'),b'original')
            self.assertEqual(z.read('Original Files/2 - source.pdf'),b'new copy')
            self.assertEqual(z.read('OCR Copies/1-ocr-3 - ocr.pdf'),b'OCR text')
            self.assertEqual(z.read('Index Cards/1 - source.txt'),b'edited')
            self.assertIn('Text <é>',z.read('Workspace Notes.txt').decode())
            self.assertIn(b'file note',z.read('Workspace Notes.txt'))
            self.assertEqual(len(z.read('File Index.csv').decode().splitlines()),3)
            self.assertNotIn(str(self.base),z.read('File Index.csv').decode())
            self.assertIn(b'correction',z.read('Analyses/1 - source - 1 pdf_analysis - edited.txt'))
            self.assertIn(b'spoken',z.read('Transcripts/2 - source - 2 audio_transcript - original.txt'))
            self.assertTrue(all('..' not in Path(name).parts for name in z.namelist()))
        self.assertNotEqual(self.prepare_export().target,job.target)
        self.assertEqual(self.original.read_bytes(),b'original')

    def test_export_omissions_and_notes_only(self):
        self.export_fixture()
        self.original.write_bytes(b'mismatch')
        (self.base/'second/source.pdf').unlink()
        job = self.prepare_export({'originals','notes','index'})
        self.assertEqual(len(job.skipped),2)
        self.assertIn('without listed files',app.exports.status_page(job))
        job.state='writing'
        job.run(app.connect)
        self.assertEqual(job.state,'complete',job.error)
        with zipfile.ZipFile(job.target) as z:
            self.assertEqual(set(z.namelist()),{'README.txt','Workspace Notes.txt','File Index.csv'})
            self.assertIn(b'Contents changed',z.read('README.txt'))
            self.assertIn(b'Omitted',z.read('File Index.csv'))
        job = self.prepare_export({'notes'})
        self.assertFalse(job.skipped)
        self.assertEqual(job.count,2)

    def test_export_cancel_and_changes(self):
        self.export_fixture()
        job = self.prepare_export()
        original = job.transfer
        def cancel(*args):
            job.stop.set()
            original(*args)
        job.state='writing'
        with patch.object(job,'transfer',cancel):
            job.run(app.connect)
        self.assertEqual(job.state,'cancelled')
        self.assertFalse(job.target.exists())
        job = self.prepare_export()
        with app.connect() as db:
            db.execute("UPDATE workspace_notes SET note='changed' WHERE workspace_id=1")
        job.state='writing'
        job.run(app.connect)
        self.assertEqual(job.state,'failed')
        self.assertFalse(job.target.exists())
        job = self.prepare_export()
        self.original.write_bytes(b'mismatch')
        job.state='writing'
        job.run(app.connect)
        self.assertEqual(job.state,'failed')
        self.assertFalse(job.target.exists())

    def test_export_disk_space_and_collision(self):
        self.export_fixture()
        job = self.prepare_export()
        job.state='writing'
        with patch.object(app.exports.shutil,"disk_usage") as usage:
            usage.return_value.free=0
            job.run(app.connect)
        self.assertIn("Insufficient",job.error)
        self.assertFalse(job.target.exists())
        job = self.prepare_export()
        job.target.parent.mkdir()
        job.target.write_bytes(b'existing')
        job.state='writing'
        job.run(app.connect)
        self.assertEqual(job.state,'failed')
        self.assertEqual(job.target.read_bytes(),b'existing')

    def test_default_and_shared_item(self):
        self.assertIn('/delete-workspace?id=1', self.page('/workspace?id=1'))
        result = self.page('/delete-workspace', dict(self.review(), preserve='yes'))
        location = Path(fields(result)['folder'])
        self.assertEqual(location.parent, self.base / 'Workspace History')
        notes = (location / 'Workspace Notes.txt').read_text()
        for value in ['Text <é>', 'start', 'end', 'Description', '../Foo & Bar', 'Deleted:']:
            self.assertIn(value, notes)
        with (location / 'File Index.csv').open(encoding='utf-8-sig') as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(row['Original path'], str(self.original))
        self.assertEqual(row['SHA-256'], 'a'*64)
        self.assertEqual(row['File notes'], 'file note')
        self.assertIn(html.escape(str(location)), self.page('/workspaces'))
        with patch.object(app.subprocess, 'run') as run:
            self.page('/reveal-history', fields(result), 303)
            run.assert_called_once_with(['open','-R',str(location)], check=True, timeout=10)
        self.assertEqual(self.original.read_text(), 'original')
        with app.connect() as db:
            for table in ['files','cards','analysis_outputs','investigation_workspaces','workspace_notes','workspace_files']:
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT workspace_id FROM workspace_notes').fetchone()[0], 2)
        self.page('/delete-workspace', dict(self.review(2), preserve='yes'))
        self.assertEqual(len(list(location.parent.iterdir())), 2)

    def test_discard_requires_fresh_confirmation(self):
        form = self.review()
        self.page('/delete-workspace', dict(form, action='discard'), 409)
        confirm = self.page('/delete-workspace', form)
        self.assertIn('Delete permanently without a copy', confirm)
        self.review()
        self.page('/delete-workspace', fields(confirm))
        self.page('/delete-workspace?id=1', status=404)
        self.assertFalse((self.base / 'Workspace History').exists())

    def test_write_failure_and_stale_confirmation(self):
        form = dict(self.review(), preserve='yes')
        with patch.object(app.history.os, 'fsync', side_effect=[None, OSError('disk full')]):
            self.assertIn('disk full', self.page('/delete-workspace', form, 409))
        self.assertFalse(list((self.base / 'Workspace History').iterdir()))
        self.review()
        with app.connect() as db:
            db.execute("UPDATE workspace_notes SET note='new text' WHERE workspace_id=1")
        self.page('/delete-workspace', form, 409)
        self.review()

    def test_verification_failure_and_changed_destination(self):
        form = dict(self.review(), preserve='yes')
        self.page('/delete-workspace', dict(form, folder=str(self.base)), 409)
        with patch.object(Path, 'read_bytes', return_value=b'incomplete'):
            self.assertIn('Could not verify', self.page('/delete-workspace', form, 409))
        self.review()
        with app.connect() as db:
            self.assertEqual(len(app.history.history(db)), 0)
            self.assertEqual(db.execute('SELECT count(*) FROM workspace_notes').fetchone()[0], 2)

    def test_custom_folder(self):
        other = self.base / 'alternative & location'
        other.mkdir()
        with patch.object(app.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = str(other) + '\n'
            form = fields(self.page('/choose-history-folder', self.review()))
        self.assertEqual(form['folder'], str(other))
        self.page('/delete-workspace', dict(form, preserve='yes'))
        self.assertEqual(len(list(other.glob('*/Workspace Notes.txt'))), 1)


if __name__ == '__main__':
    unittest.main()
