"""Exercise the item form and queue against a disposable archive."""
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError

import pymupdf
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import server as app


class ExtractionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        archive = patch.object(app, "DB", base / "trial.db")
        archive.start()
        app.DB.touch(exist_ok=False)
        self.addCleanup(archive.stop)
        with app.connect() as db:
            db.executescript((ROOT / "db/schema_audio_v1.sql").read_text())
            for fid, media in enumerate(["pdf", "image", "audio", "video", "pdf"], 1):
                path = base / f"{fid}.{media}"
                if media == "pdf":
                    with pymupdf.open() as pdf:
                        pdf.new_page().insert_text((72, 72), f"Source {fid}")
                        pdf.save(path)
                elif media == "image":
                    Image.new("RGB", (80, 80), "blue").save(path, "PNG")
                else:
                    path.write_bytes(b"dummy")
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?,?,?,?,?,?,?)""", (fid, str(path), path.name, media, app.sha256(path),
                                                        path.stat().st_size, app.now()))
                db.execute("INSERT INTO cards(file_id,editable_card,review_status) VALUES(?,'Edited','reviewed')", (fid,))
            db.execute("INSERT INTO derivatives(source_file_id,derivative_file_id,kind,created_utc) VALUES(1,5,'ocr_pdf','now')")
            for fid, kind, content in [(3, "audio_transcript", "Spoken"), (4, "video_transcript", "Voice"),
                                       (4, "video_frame_analysis", "Frames" * 1500)]:
                db.execute("""INSERT INTO analysis_outputs(file_id,analysis_kind,response_text,created_utc)
                              VALUES(?,?,?,'now')""", (fid, kind, content))
        web = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(web.server_close)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.shutdown)
        self.base = f"http://127.0.0.1:{web.server_port}"

    def request(self, path, **fields):
        with urlopen(self.base + path, urlencode(fields).encode() if fields else None, timeout=5) as r:
            return r.read().decode()

    def extract(self, fid, prompt="Find <dates>", **options):
        self.request("/custom-extraction", file_id=fid, model="chosen", prompt=prompt, **options)
        for _ in range(200):
            with app.connect() as db:
                run = db.execute("SELECT * FROM processing_runs ORDER BY id DESC LIMIT 1").fetchone()
                if run["status"] not in ("queued", "running"):
                    return run
            time.sleep(.01)
        self.fail("Job did not finish")

    def test_all_media(self):
        payloads = []

        def model(request, **kwargs):
            payloads.append(json.loads(request.data))
            return io.BytesIO(b'{"choices":[{"message":{"content":"Found"}}]}')

        with patch("local_ai.open_request", model):
            for fid in range(1, 5):
                self.assertIn('action="/custom-extraction"', self.request(f"/?id={fid}"))
                run = self.extract(fid)
                self.assertEqual(run["status"], "completed", run["error_text"])
                with app.connect() as db:
                    row = db.execute("SELECT * FROM analysis_outputs WHERE processing_run_id=?", (run["id"],)).fetchone()
                    self.assertEqual(row["prompt"], "Find <dates>")
                    self.assertEqual(row["model_id"], "chosen")
                    self.assertEqual(tuple(db.execute("SELECT editable_card,review_status FROM cards WHERE file_id=?", (fid,)).fetchone()), ("Edited", "reviewed"))
                self.assertIn("Find &lt;dates&gt;", self.request(f"/saved-analysis?file_id={fid}&output_id={row['id']}"))
                self.assertEqual(self.request(f"/analysis-export?file_id={fid}&kind=output&record_id={row['id']}"), row["response_text"])
        self.assertIn("Part 3 of 3", row["response_text"])
        self.assertIn("Source 5", str(payloads[0]))
        self.assertIn("image_url", str(payloads[1]))
        self.assertIn("Spoken", str(payloads[2]))
        self.assertIn("Voice", str(payloads[3]))
        self.assertIn("Frames", str(payloads[4]))
        self.assertTrue(all(p["model"] == "chosen" and "Find <dates>" in str(p) for p in payloads))

    def test_search_edits_and_originals(self):
        self.request("/save-analysis-edit", file_id=3, kind="output", record_id=1,
                     version=app.card_version("Spoken"), analysis_text="CorrectedName")
        with app.connect() as db:
            db.execute("UPDATE cards SET original_ai_card='InitialOCR' WHERE file_id=5")
            db.execute("INSERT INTO analysis_pdf_card_edits VALUES(1,5,'CorrectedOCR','now')")
        for needle in ("Spoken", "CorrectedName", "CorrectedOCR"):
            self.assertIn("Archive items (1)", self.request("/?q=" + needle))
        for needle in ("Spoken", "CorrectedName", "InitialOCR", "CorrectedOCR"):
            self.assertIn("Recently added (1)", self.request("/?recent=1&q=" + needle))
        self.assertIn("Archive items (0)", self.request("/?q=CorrectedName&type=pdf"))

    def test_audio_version_and_provenance(self):
        with app.connect() as db:
            db.execute("INSERT INTO analysis_output_edits VALUES(1,3,'Smyth','2026-12-13T10:00:00Z')")
        self.assertIn('name="source_version"', self.request("/?id=3"))
        with patch.object(app.custom_extraction.generator, "ask", return_value="Result") as ask:
            for options, expected, label in [({}, "Smyth", "Edited copy saved"),
                                             ({"source_version":"original"}, "Spoken", "Original machine text")]:
                run = self.extract(3, **options)
                self.assertEqual(run["status"], "completed", run["error_text"])
                self.assertTrue(ask.call_args.args[1].endswith(expected))
                with app.connect() as db:
                    oid = db.execute("SELECT id FROM analysis_outputs WHERE processing_run_id=?", (run["id"],)).fetchone()[0]
                self.assertIn(label, self.request(f"/saved-analysis?file_id=3&output_id={oid}"))

    def test_changed_edit_stops_queued_extraction(self):
        with app.connect() as db:
            db.execute("INSERT INTO analysis_output_edits VALUES(1,3,'Smyth','now')")
        with app.connect() as db:
            rid = app.custom_extraction.queue(db, 3, "model", "Names")
            db.execute("UPDATE analysis_output_edits SET edited_text='Smith'")
        with patch.object(app.custom_extraction.generator, "ask") as ask:
            app.custom_extraction.run(app.connect, app.now, rid)
            ask.assert_not_called()
        with app.connect() as db:
            row = db.execute("SELECT status,error_text FROM processing_runs WHERE id=?", (rid,)).fetchone()
            self.assertEqual(row[0], "failed")
            self.assertIn("Edited source changed", row[1])

    def test_invalid_and_failed(self):
        with app.connect() as db:
            db.execute("DELETE FROM analysis_outputs WHERE file_id=3")
        for fid, prompt in [(3, "test"), (1, "  "), (2, "x"*4001)]:
            with self.assertRaises(HTTPError) as err:
                self.extract(fid, prompt)
            err.exception.close()
            self.assertEqual(err.exception.code, 400)
        with patch("local_ai.open_request", side_effect=ValueError("unavailable")):
            self.assertEqual(self.extract(4)["status"], "failed")
        with app.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM analysis_outputs WHERE analysis_kind='custom_extraction'").fetchone())


if __name__ == "__main__":
    unittest.main()
