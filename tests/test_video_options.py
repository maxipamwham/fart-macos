import io
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server as app
import video_processing as video


class VideoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        paths = patch.multiple(app.app_paths, PROCESSING=self.base/"Processing", CACHE=self.base/"Cache")
        paths.start()
        self.addCleanup(paths.stop)
        change = patch.multiple(app, DB=self.base/"archive.db", ROOT=self.base,
                                PROCESSING_LOCK=app.ProcessingGate(), _workers=set(), SESSION=None)
        change.start()
        self.addCleanup(change.stop)
        (self.base/"db").mkdir()
        (self.base/"db/schema_audio_v1.sql").write_bytes(app.settings.SCHEMA.read_bytes())
        app.settings.write_archive(app.DB)
        self.source = self.base/"clip.mp4"
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","color=c=blue:s=64x64:d=1",
                        "-c:v","mpeg4",str(self.source)],check=True)
        with app.connect() as db:
            db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                          VALUES(1,?,?,'video',?,?,?)""", (str(self.source),self.source.name,
                          app.sha256(self.source), self.source.stat().st_size, app.now()))
            db.execute("INSERT INTO cards(file_id,editable_card,review_status) VALUES(1,'Edited','reviewed')")
        for name, value in [("transcribe","[0–1s] spoken"), ("ask","Summary")]:
            mock = patch.object(video.live,name,return_value=value)
            setattr(self,name,mock.start())
            self.addCleanup(mock.stop)
        ask = patch.object(app.custom_extraction.generator,'ask',return_value='Extracted')
        self.custom = ask.start()
        self.addCleanup(ask.stop)
        orig = video.load_module
        self.frames = []
        def load(filename, name):
            mod = orig(filename,name)
            if filename.startswith("video_frame"):
                def analyze(frame):
                    self.frames.append(frame.name)
                    return "Blue"
                mod.analyze = analyze
            return mod
        worker = patch.object(video,"load_module",side_effect=load)
        worker.start()
        self.addCleanup(worker.stop)

    def page(self,path,fields=None,expected=200):
        h=object.__new__(app.Handler)
        h.path=path
        h.wfile=io.BytesIO()
        h.send_response=lambda code:setattr(h,'status',code)
        h.send_header=lambda *args:None
        h.end_headers=lambda:None
        if fields is None:
            h.do_GET()
        else:
            data=urlencode(fields,doseq=True).encode()
            h.rfile=io.BytesIO(data)
            h.headers={'Content-Length':str(len(data))}
            h.do_POST()
        body=h.wfile.getvalue().decode()
        self.assertEqual(h.status,expected,body[-1500:])
        for worker in list(app._workers):
            worker.join(10)
            self.assertFalse(worker.is_alive())
        with app.connect() as db:
            self.assertFalse([tuple(r) for r in db.execute("SELECT id,error_text FROM processing_runs WHERE status='failed'")])
            self.assertEqual(db.execute("SELECT editable_card FROM cards").fetchone()[0],"Edited")
        return body

    def outputs(self):
        with app.connect() as db:
            return [r[0] for r in db.execute("SELECT analysis_kind FROM analysis_outputs ORDER BY id")]

    def run_frames(self, analyze):
        with app.connect() as db:
            digest = db.execute("SELECT sha256 FROM files WHERE id=1").fetchone()[0]
            rid = db.execute("""INSERT INTO processing_runs(file_id,job_type,status)
                                VALUES(1,'video_interface','queued')""").lastrowid
        settings = video.make_settings(digest, .25, 'vision', '', '', ['frames'])
        worker = video.load_module('video_frame_worker_original.py', 'trial')
        worker.analyze = analyze
        with patch.object(video, 'load_module', return_value=worker):
            video.run_video_job(app.DB, 1, self.source, rid, settings, self.base/'frames')
        with app.connect() as db:
            status = db.execute("SELECT status FROM processing_runs WHERE id=?", (rid,)).fetchone()[0]
            count = db.execute("SELECT COUNT(*) FROM video_frame_checkpoints").fetchone()[0]
        return status, count

    def test_gallery_retention_regeneration_and_playback(self):
        self.assertEqual(self.run_frames(lambda f: "Blue <sky>"), ("completed", 4))
        self.assertIn("Open frame gallery", self.page("/?id=1"))
        self.assertIn("Open frame gallery", self.page("/saved-analysis?file_id=1&output_id=1"))
        url = "/frame-gallery?output=1"
        body = self.page(url)
        for text in ("4 of 4 images saved", "Blue &lt;sky&gt;", 'data-seek="0.25"', "00:00:00.25"):
            self.assertIn(text, body)
        key = app.frame_gallery.ticket(app.DB, 1)
        def get(route, header):
            h = object.__new__(app.Handler)
            h.path = f"/frame-{route}?output=1&key={key}&position=0"
            h.headers = header
            h.wfile = io.BytesIO()
            h.send_response = lambda code: setattr(h, "status", code)
            h.send_header = lambda *args: None
            h.end_headers = lambda: None
            h.do_GET()
            return h.status, h.wfile.getvalue()
        self.assertTrue(get("image", {})[1].startswith(b"\xff\xd8"))
        self.assertEqual(get("video", {"Range":"bytes=2-11"}), (206, self.source.read_bytes()[2:12]))
        self.assertEqual(get("video", {"Range":"bytes=-20"}), (206, self.source.read_bytes()[-20:]))
        self.assertEqual(get("video", {"Range":"bytes=99999999-"})[0], 416)
        self.page("/frame-images", dict(output=1, action="purge"), 303)
        self.assertIn("0 of 4 images saved", self.page(url))
        self.assertIn("Blue &lt;sky&gt;", self.page(url))
        with patch.object(video, "load_module", side_effect=AssertionError("No AI")):
            self.page("/frame-images", dict(output=1, action="regenerate"), 303)
        self.assertIn("4 of 4 images saved", self.page(url))
        self.source.write_bytes(b"changed")
        self.page("/frame-images", dict(output=1, action="regenerate"), 409)
        self.assertIn("4 of 4 images saved", self.page(url))
        self.assertEqual(get("video", {})[0], 404)
        self.assertEqual(self.outputs(), ["video_frame_analysis"])

    def test_gallery_opt_out_and_fresh_history(self):
        self.page("/frame-preference", {}, 303)
        self.assertEqual(self.run_frames(lambda f: "Blue"), ("completed", 4))
        self.assertIn("0 of 4 images saved", self.page("/frame-gallery?output=1"))
        self.page("/frame-preference", {"keep":"1"}, 303)
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='frames',
                                        fresh=1,vision='vision',interval=1))
        self.assertIn("1 of 1 images saved", self.page("/frame-gallery?output=2"))
        self.assertIn("0 of 4 images saved", self.page("/frame-gallery?output=1"))
        self.page("/frame-images", dict(output=1, action="regenerate"), 303)
        self.page("/frame-images", dict(output=2, action="purge"), 303)
        self.assertIn("4 of 4 images saved", self.page("/frame-gallery?output=1"))
        self.assertIn("0 of 1 images saved", self.page("/frame-gallery?output=2"))

    def test_full_hash_count_and_checkpoint_resume(self):
        old = self.base / "frames" / "frame_001.jpg"
        old.parent.mkdir()
        old.write_bytes(b"legacy")
        def stop(frame):
            if len(self.frames) == 2:
                raise RuntimeError("Interrupted")
            self.frames.append(frame.name)
            return "Blue"
        self.assertEqual(self.run_frames(stop), ("failed", 2))
        self.assertEqual(self.outputs(), [])
        with patch.object(video, "sha256", wraps=video.sha256) as hashes:
            self.assertEqual(self.run_frames(lambda f: self.frames.append(f.name) or "Blue"),
                             ("completed", 4))
        self.assertEqual(sum(c.args[0] == self.source for c in hashes.call_args_list), 2)
        self.assertEqual(old.read_bytes(), b"legacy")
        self.assertFalse(list(self.base.glob("frames_1_*")))
        self.assertEqual(len(set(self.frames)), 4)
        self.assertEqual(len(self.frames), 4)
        self.assertEqual(self.outputs(), ["video_frame_analysis"])

    def test_source_replacement_stops_before_checkpoint(self):
        def replace(frame):
            copy = self.base/'replacement.mp4'
            copy.write_bytes(self.source.read_bytes())
            copy.replace(self.source)
            return "Blue"
        self.assertEqual(self.run_frames(replace), ("failed", 0))
        self.assertEqual(self.outputs(), [])

    def test_frame_modification_stops_before_checkpoint(self):
        def modify(frame):
            frame.write_bytes(b'changed')
            return "Blue"
        self.assertEqual(self.run_frames(modify), ("failed", 0))
        self.assertEqual(self.outputs(), [])

    def test_final_hash_catches_change_even_with_stale_metadata(self):
        def modify(frame):
            with self.source.open('r+b') as stream:
                stream.write(b'changed')
            return "Blue"
        with patch.object(video, 'source_stamp', return_value=video.source_stamp(self.source)):
            self.assertEqual(self.run_frames(modify)[0], "failed")
        self.assertEqual(self.outputs(), [])

    def test_transcript_then_frames(self):
        self.assertIn('video_stage', self.page('/?id=1'))
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='transcript',whisper='speech'))
        self.assertEqual(self.outputs(),['video_transcript'])
        self.assertFalse(self.frames or self.ask.called)
        self.page('/custom-extraction',dict(file_id=1,model='text',prompt='Find words'),303)
        self.assertIn('spoken',self.custom.call_args.args[1])
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='summary',summary='text'))
        self.assertIn('Only transcript',self.ask.call_args.args[1])
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage=['frames','transcript','summary'],
                                        vision='vision',interval=1,whisper='other',summary='text'))
        self.assertEqual(self.transcribe.call_count,1)
        self.assertEqual(len(self.frames),1)
        self.assertEqual(self.outputs().count('video_summary'),2)
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='transcript',fresh=1,whisper='new'))
        self.assertEqual(self.outputs().count('video_transcript'),2)
        self.assertEqual(len(self.frames),1)

    def test_fresh_batch_repeats_only_requested_stage(self):
        for mode in ("missing", "fresh"):
            self.page("/batch-start",dict(file_id=1,video_options=1,video_stage="transcript",
                      whisper_model="audio", batch_mode=mode),303)
        self.assertEqual(self.outputs(), ["video_transcript", "video_transcript"])
        root = app.output_root() / "reanalysis_runs"
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(len(self.frames), 0)

    def test_failed_reanalysis_preserves_scratch_database(self):
        with app.connect() as db:
            digest = db.execute("SELECT sha256 FROM files WHERE id=1").fetchone()[0]
            rid = db.execute("""INSERT INTO processing_runs(file_id,job_type,status)
                                VALUES(1,'video_interface','queued')""").lastrowid
        config = video.make_settings(digest, 10, '', 'speech', '', ['transcript'])
        with patch.object(app, "run_video_job", side_effect=ValueError("Interrupted")):
            app.run_media_reanalysis(rid, 1, self.source, "video", config)
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM processing_runs WHERE id=?", (rid,)).fetchone()[0], "failed")
        self.assertEqual(self.outputs(), [])
        self.assertEqual(len(list(app.output_root().glob("reanalysis_runs/run_*/analysis.db"))), 1)

    def test_saved_defaults_for_new_forms(self):
        with patch.object(app.settings, 'PREFERENCES', self.base/'preferences.json'):
            app.settings.save_defaults(app.DB, dict(text='my-text', vision='my-vision',
                                                    whisper='my-speech', interval='16.5'))
            single = self.page('/?id=1')
            batch = self.page('/batch-preview', dict(file_id=1))
            for page in (single, batch):
                for value in ('my-text', 'my-vision', 'my-speech', '16.5'):
                    self.assertIn(f'value="{value}"', page)
                self.assertIn('name="custom_model" value="my-text"', page)
            self.assertIn('name="extraction_text" value="my-text"', batch)
            saved = app.video_controls_html(dict(frame_interval=3, vision_model='prior'))
            self.assertIn('name="interval" value="3"', saved)
            self.assertIn('name="vision" value="prior"', saved)

    def test_batch(self):
        self.assertIn('video_stage',self.page('/batch-preview',dict(file_id=1)))
        self.page('/batch-start',dict(file_id=1,video_options=1,video_stage=['frames','custom','summary'],
                  vision_model='vision',frame_interval=1,summary_model='test',custom_model='text',video_prompt='Colors?'),303)
        self.assertEqual(self.outputs(),['video_frame_analysis','video_summary','custom_extraction'])
        self.assertFalse(self.transcribe.called)
        self.assertIn('Blue',self.custom.call_args.args[1])
        self.page('/batch-start',dict(file_id=1,video_options=1,video_stage='transcript',whisper_model='audio'),303)
        self.assertEqual(self.outputs()[-1],'video_transcript')
        self.assertEqual(len(self.frames),1)
        self.page('/custom-extraction',dict(file_id=1,model='text',prompt='Find words',choose_sources=1,video_source='video_transcript'),303)
        self.assertEqual(self.custom.call_count,2)
        self.assertIn('spoken',self.custom.call_args.args[1])

    def test_custom_source_versions_in_batch_and_individual(self):
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='transcript',whisper='speech'))
        with app.connect() as db:
            db.execute("INSERT INTO analysis_output_edits VALUES(1,1,'Corrected voice','now')")
        self.page('/batch-start',dict(file_id=1,video_options=1,video_stage=['frames','transcript','custom'],
                  vision_model='vision',frame_interval=1,whisper_model='speech',custom_model='text',video_prompt='Who?'),303)
        self.assertIn("Corrected voice", self.custom.call_args.args[1])
        result = self.page('/saved-analysis?file_id=1&output_id=3')
        self.assertIn("Edited copy saved", result)
        self.assertIn("Original machine text", result)
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='custom',
                  source_version='original',custom_model='text',video_prompt='Who?'))
        self.assertIn("spoken",self.custom.call_args.args[1])
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage=['transcript','custom'],
                  fresh=1,whisper='speech',custom_model='text',video_prompt='Who?'))
        self.assertIn("Video transcript #5", self.page('/saved-analysis?file_id=1&output_id=6'))

    def test_paused_handoff(self):
        legacy = dict(frame_interval=1,vision_model="vision",whisper_model="speech",summary_model="text")
        bid, results = app.enqueue_batch(app.DB,[1],self.base,{"video"},legacy)
        with app.connect() as db:
            db.execute("UPDATE interface_batches SET status='running'")
            db.execute("UPDATE processing_runs SET settings_json=?,status='running'", (json.dumps(legacy),))
        with self.assertRaises(ValueError):
            app.restore_paused_batch(bid)
        with app.connect() as db:
            db.execute("UPDATE processing_runs SET status='queued'")
        app.restore_paused_batch(bid)
        try:
            self.assertEqual(app.PROCESSING_LOCK.snapshot(),(True,False))
            self.assertEqual(self.outputs(),[])
            self.assertIn("Processing paused",self.page_status())
            self.assertFalse(self.frames)
        finally:
            app.PROCESSING_LOCK.resume()
            for worker in app._workers:
                worker.join(5)
        self.assertEqual(self.outputs(),["video_frame_analysis","video_transcript","video_summary"])
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM interface_batches").fetchone()[0],"completed")

    def page_status(self):
        with app.connect() as db:
            return app.jobs_ui.dashboard(db,{},app.processing_controls(),app.format_analysis_time)[0]

    def test_default_interval_and_workload(self):
        with app.connect() as db:
            db.execute("INSERT INTO video_details(file_id,duration_seconds) VALUES(1,3600)")
        for page, name in [(self.page("/?id=1"), "interval"),
                           (self.page("/batch-preview",dict(file_id=1)), "frame_interval")]:
            self.assertIn(f'name="{name}" value="10"',page)
            self.assertIn('data-workload="[[3600.0, false]]"',page)
            self.assertIn("can take hours",page)
        self.assertIn('name="interval" value="5"',app.video_controls_html({"frame_interval":5}))

    def test_invalid(self):
        self.page('/process-video',dict(file_id=1,video_options=1),400)
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='summary',summary='text'),400)
        self.page('/process-video',dict(file_id=1,video_options=1,video_stage='frames',interval=-1,vision='vision'),400)
        self.assertEqual(self.outputs(),[])


if __name__=='__main__':
    unittest.main()


class HighlightTests(unittest.TestCase):
    def test_short_video_one_call(self):
        checksum = 'b' * 64
        frames = f'frame_001.jpg at 0s [{checksum}]: Blue'
        with patch.object(video.live, 'ask', return_value='Card') as ask:
            video.concise_summary(frames, '[0–1s] spoken', 'clip.mp4', 'local')
        ask.assert_called_once()
        self.assertNotIn(checksum, ask.call_args.args[1])
        self.assertIn('Blue', ask.call_args.args[1])
        self.assertIn('spoken', ask.call_args.args[1])
        self.assertEqual(ask.call_args.kwargs['max_tokens'], 240)

    def test_verbose_model_bounded_work(self):
        for count, expected in [(28, 29), (80, 85)]:
            frames = '\n'.join(f'frame_{i}.jpg at {i}s: ' + 'detail ' * 850 for i in range(count))
            with patch.object(video.live, 'ask', return_value='Very verbose. ' * 1000) as ask:
                video.concise_summary(frames, '', 'long.mp4', 'local')
            self.assertEqual(ask.call_count, expected)
            for i, call in enumerate(ask.call_args_list[:count]):
                self.assertIn(f'frame_{i}.jpg', call.args[1])
                self.assertEqual(call.kwargs['max_tokens'], 120)
            self.assertLessEqual(len(ask.call_args.args[1]), 12000)
            self.assertIn('Only frame descriptions', ask.call_args.args[1])
