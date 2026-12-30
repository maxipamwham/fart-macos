import io
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server as app


class ProcessingViewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        change = patch.multiple(app, DB=self.base/"archive.db", PROCESSING_LOCK=app.ProcessingGate(),
                                _workers=set(), SESSION=None)
        change.start()
        self.addCleanup(change.stop)
        app.settings.write_archive(app.DB)
        with app.connect() as db:
            for n in range(1, 5):
                path = self.base / f"record{n}.pdf"
                path.write_text(str(n))
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?,?,?,'pdf',?,1,?)""", (n,str(path),path.name,app.sha256(path),app.now()))
        self.batch, self.jobs = app.enqueue_batch(app.DB, [1,2,3], self.base, {"pdf"}, {"pdf_model":"test-model"})

    def page(self, path, data=None, expected=200):
        h = object.__new__(app.Handler)
        h.path = path
        h.wfile = io.BytesIO()
        h.send_response = lambda code: setattr(h, 'status', code)
        h.send_header = lambda *args: None
        h.end_headers = lambda: None
        if data is None:
            h.do_GET()
        else:
            raw = urlencode(data).encode()
            h.rfile = io.BytesIO(raw)
            h.headers = {'Content-Length': str(len(raw))}
            h.do_POST()
        body = h.wfile.getvalue().decode()
        self.assertEqual(h.status, expected, body[-500:])
        return body

    def confirmation(self):
        review = self.page('/review-queue')
        return {'queue_signature':re.search('name="queue_signature" value="([^"]+)"', review)[1]}

    def scoped_review(self, scope):
        review = self.page('/review-queue?scope='+scope)
        return dict(re.findall('name="(scope|queue_signature)" value="([^"]+)"', review))

    def test_skip_outcomes(self):
        bid, rows = app.enqueue_batch(app.DB,[1,2],self.base,{"pdf"},{"pdf_model":"test"})
        self.assertFalse(any(r.get("run_id") for r in rows))
        self.assertIn("Nothing to process",self.page(f"/batch-status?id={bid}"))
        self.assertIn("2 skipped",self.page("/batches"))
        with app.connect() as db:
            db.execute("UPDATE interface_batches SET status='completed' WHERE id=?", (bid,))
        self.assertIn("Nothing to process",self.page("/batches"))
        bid, _ = app.enqueue_batch(app.DB,[1,4],self.base,{"pdf"},{"pdf_model":"test"})
        def complete(job,settings):
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (job["run_id"],))
        app.run_batch(app.DB,bid,complete,app.PROCESSING_LOCK)
        page = self.page(f"/batch-status?id={bid}")
        self.assertIn("Completed with skipped items",page)
        self.assertIn("1 completed · 1 skipped",page)
        self.assertIn("1 of 1 file completed",page)

    def test_targeted_cancel_preserves_paused_queue(self):
        bid, _ = app.enqueue_batch(app.DB,[4],self.base,{"pdf"},{"pdf_model":"another"})
        calls = []
        def complete(job,settings):
            calls.append(job["file_id"])
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (job["run_id"],))
        with patch.object(app,"dispatch_batch_item",complete):
            app.recover_interrupted_jobs()
            try:
                self.assertEqual(app.PROCESSING_LOCK.snapshot(),(True,False))
                all_before = self.confirmation()
                first = self.scoped_review("job-1")
                self.page("/cancel-queued",dict(first,scope="all"),409)
                self.page("/cancel-queued",first,303)
                self.page("/cancel-queued",all_before,409)
                self.page("/cancel-queued",self.scoped_review(f"batch-{bid}"),303)
                self.assertIn("Cancelled",self.page(f"/batch-status?id={bid}"))
                self.assertEqual(calls,[])
                with app.connect() as db:
                    self.assertEqual([r[0] for r in db.execute("SELECT status FROM processing_runs ORDER BY id")],
                                     ["held","queued","queued","held"])
            finally:
                self.page('/resume-processing',{},303)
                for worker in app._workers:
                    worker.join(3)
        self.assertEqual(calls,[2,3])
        self.assertIn("Partially cancelled",self.page("/batch-status?id=1"))

    def test_restart_preserves_order_and_interrupts_only_running(self):
        with app.connect() as db:
            db.execute("UPDATE processing_runs SET status='completed' WHERE id=1")
            db.execute("UPDATE processing_runs SET status='running' WHERE id=2")
            db.execute("UPDATE interface_batches SET status='running'")
            db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status)
                          VALUES(4,'pdf_interface','pdf_pipeline','single','queued')""")
        second,_ = app.enqueue_batch(app.DB,[1],self.base,{"pdf"},{"pdf_model":"last"})
        calls = []
        def worker(run_id,source,model):
            calls.append((run_id,source.name,model))
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (run_id,))
        with patch.object(app,"run_pdf_job",worker):
            app.recover_interrupted_jobs()
            try:
                self.assertIn("Processing paused",self.page("/processing"))
                self.assertIn("Review retry",self.page("/batch-status?id=1"))
                self.assertIn("Server restarted during processing",self.page("/processing?tab=failed"))
                self.assertEqual(calls,[])
            finally:
                self.page('/resume-processing',{},303)
                for thread in app._workers:
                    thread.join(3)
        self.assertEqual(calls,[(3,"record3.pdf","test-model"),(4,"record4.pdf","single"),(5,"record1.pdf","last")])
        with app.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM interface_batches ORDER BY id")],
                             ["interrupted","completed"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM processing_runs").fetchone()[0],5)

    def test_changed_queue_and_display(self):
        form = self.confirmation()
        with app.connect() as db:
            db.execute("UPDATE processing_runs SET status='running',started_utc=?,notes='Reading <pages>' WHERE id=1", (app.now(),))
        self.page('/cancel-queued',form,409)
        page = self.page('/processing')
        self.assertLess(page.index('record1.pdf'), page.index('record2.pdf'))
        self.assertLess(page.index('record2.pdf'), page.index('record3.pdf'))
        for text in ['Elapsed','0 of 3 files completed','Reading &lt;pages&gt;', 'test-model', 'Waiting · 1 of 2', 'PDF analysis']:
            self.assertIn(text, page)
        self.page('/cancel-queued', self.confirmation(),303)
        self.assertIn('Currently processing',self.page('/processing'))
        self.assertIn('Review retry',self.page('/processing?tab=failed'))
        with app.connect() as db:
            self.assertEqual([r[0] for r in db.execute('select status from processing_runs order by id')],['running','held','held'])

    def test_paused_cancellation(self):
        gate = app.PROCESSING_LOCK
        gate.pause()
        dispatched = []
        def dispatch(job, settings):
            dispatched.append(job['run_id'])
        thread = threading.Thread(target=app.run_batch, args=(app.DB,self.batch,dispatch,gate),daemon=True)
        app.start_worker(thread)
        self.page('/cancel-queued', self.confirmation(),303)
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(dispatched,[])
        self.assertEqual(gate.snapshot(), (True,False))
        self.assertIn('Cancelled',self.page('/batch-status?id=1'))
        app.run_pdf_job(1, self.base/'record1.pdf', 'test-model')
        with app.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM processing_runs WHERE id=1').fetchone()[0],'held')

    def test_running_cancellation(self):
        entered, finish = threading.Event(), threading.Event()
        def dispatch(job, settings):
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='running' WHERE id=?", (job['run_id'],))
            entered.set()
            finish.wait(3)
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (job['run_id'],))
        worker = threading.Thread(target=app.run_batch,args=(app.DB,self.batch,dispatch,app.PROCESSING_LOCK),daemon=True)
        app.start_worker(worker)
        try:
            self.assertTrue(entered.wait(2))
            self.page('/cancel-queued',self.confirmation(),303)
        finally:
            finish.set()
            worker.join(4)
        with app.connect() as db:
            self.assertEqual([r[0] for r in db.execute('select status from processing_runs order by id')],['completed','held','held'])
            self.assertEqual(db.execute('select status from interface_batches').fetchone()[0],'partially_cancelled')

    def test_retry_creates_new_run(self):
        with app.connect() as db:
            db.execute("UPDATE processing_runs SET status='failed',error_text='connection error' WHERE id=1")
        page = self.page('/processing?tab=failed')
        self.assertIn("Check the local AI server", page)
        retry = re.search(r'<form method="post" action="/process-pdf">(.*?)</form>', page)[1]
        params = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', retry))
        with patch.object(app, "run_pdf_job") as job:
            self.page('/process-pdf', params)
            for worker in app._workers:
                worker.join(2)
            job.assert_called_once_with(4,self.base/"record1.pdf","test-model")
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM processing_runs WHERE id=1").fetchone()[0], "failed")

    def test_move_to_top_crosses_batches_without_moving_other_jobs(self):
        with app.connect() as db:
            for n in (5, 6):
                path = self.base / f"record{n}.pdf"
                path.write_text(str(n))
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?,?,?,'pdf',?,1,?)""", (n,str(path),path.name,app.sha256(path),app.now()))
            db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status)
                          VALUES(4,'pdf_interface','pdf_pipeline','single','queued')""")
        app.enqueue_batch(app.DB,[5,6],self.base,{"pdf"},{"pdf_model":"later"})
        calls = []
        started, release = threading.Event(), threading.Event()
        def complete(rid):
            calls.append(rid)
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='running' WHERE id=?", (rid,))
            if rid == 1:
                started.set()
                release.wait(5)
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (rid,))
        def dispatch(job, settings):
            complete(job["run_id"])
        with patch.object(app,"dispatch_batch_item",dispatch), patch.object(app,"run_restored_item",complete):
            app.recover_interrupted_jobs()
            try:
                self.assertEqual(self.page("/processing").count(">Move to top<"),5)
                app.PROCESSING_LOCK.resume()
                self.assertTrue(started.wait(3))
                self.page("/move-to-top", {"run_id":1},409)
                app.PROCESSING_LOCK.pause()
                for rid in (3,4,6):
                    self.page("/move-to-top", {"run_id":rid},303)
                page = self.page("/processing")
                self.assertEqual(re.findall(r'id="job-(\d+)"', page),list("164325"))
                self.assertEqual(calls,[1])
                self.assertEqual(app.PROCESSING_LOCK.snapshot(), (True,True))
            finally:
                release.set()
                app.PROCESSING_LOCK.resume()
                for worker in app._workers:
                    worker.join(3)
        self.assertEqual(calls,[1,6,4,3,2,5])

    def test_priority_survives_restart_and_cancellation(self):
        for rid in (2,3):
            self.page("/move-to-top", {"run_id":rid},303)
        app.PROCESSING_LOCK = app.ProcessingGate()
        calls = []
        def dispatch(job, settings):
            calls.append(job["run_id"])
            with app.connect() as db:
                db.execute("UPDATE processing_runs SET status='completed' WHERE id=?", (job["run_id"],))
        with patch.object(app, "dispatch_batch_item",dispatch):
            app.recover_interrupted_jobs()
            try:
                self.page("/cancel-queued", self.scoped_review("job-3"),303)
                self.page("/move-to-top", {"run_id":3},409)
                self.assertEqual(calls,[])
            finally:
                app.PROCESSING_LOCK.resume()
                for worker in app._workers:
                    worker.join(3)
        self.assertEqual(calls,[2,1])

    def test_fifo(self):
        gate = app.PROCESSING_LOCK
        gate.pause()
        calls = []
        workers = [threading.Thread(target=app.run_serial_job,args=(calls.append,i),daemon=True) for i in range(10)]
        for worker in workers:
            app.start_worker(worker)
        gate.resume()
        for worker in workers:
            worker.join(2)
        self.assertEqual(calls,list(range(10)))


if __name__ == '__main__':
    unittest.main()
