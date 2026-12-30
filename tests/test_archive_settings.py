"""Exercise archive setup without binding the live server or touching user preferences."""
import os
import shutil
import io
import json
import threading
import re
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import server as app


class SettingsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.folder = self.base / 'New & existing'
        for change in (patch.object(app.managed_engine, "available", return_value=False),
                       patch.multiple(app.model_download, ROOT=self.base/"models"/"vision",
                                      EXISTING=self.base/"external"/"publisher"/"repo"),
                       patch.multiple(app.settings, PREFERENCES=self.base/'config/archives.json',
                                      DEFAULT_FOLDER=self.folder, DEFAULT_INBOX=self.base/'Inbox'),
                       patch.multiple(app.app_paths, PROCESSING=self.base/'Processing',
                                      CACHE=self.base/'Cache', LEGACY_OUTPUT=self.base/'test_output'),
                       patch.multiple(app, DB=None, SESSION=None, TEST_INBOX=self.base)):
            change.start()
            self.addCleanup(change.stop)
        app.initialize_session()

    def page(self, path, data=None, status=200):
        h = object.__new__(app.Handler)
        h.path = path
        h.wfile = io.BytesIO()
        h.send_response = lambda code: setattr(h, 'status', code)
        self.headers = {}
        h.send_header = lambda name, value: self.headers.update({name: value})
        h.end_headers = lambda: None
        if data is None:
            h.do_GET()
        else:
            raw = urlencode({'archive_token': app.SESSION.token, **data}, doseq=True).encode()
            h.rfile = io.BytesIO(raw)
            h.headers = {'Content-Length': str(len(raw))}
            h.do_POST()
        body = h.wfile.getvalue().decode()
        self.assertEqual(h.status, status, body[-1200:])
        return body

    def create(self, name='Trial'):
        self.page('/settings/create', dict(folder=self.folder, name=name), 303)
        self.assertEqual(app.DB, self.folder / (name + '.db'))
        self.assertIn('Active database', self.page('/settings'))

    def test_enable_documents_from_settings_after_table_rename(self):
        self.folder.mkdir()
        archive = self.folder / 'Legacy.db'
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(archive)) as db:
            db.executescript(app.settings.SCHEMA.read_text().replace(
                'CREATE TABLE files (', 'CREATE TABLE "files" ('))
        self.page('/settings/open', dict(path=archive), 303)
        self.assertIn('Back up and enable documents', self.page('/settings'))
        result = self.page('/settings/documents', {})
        self.assertIn('Document support enabled. Verified backup saved', result)
        self.assertIn('Enabled for this archive.', self.page('/settings'))
        self.assertNotIn('Back up and enable documents', result)
        backup, = (self.folder / 'Backups').glob('*.db')
        with closing(app.settings.readonly(backup)) as old:
            self.assertFalse(app.settings.documents_enabled(old))
        with closing(app.settings.readonly(archive)) as upgraded:
            self.assertTrue(app.settings.documents_enabled(upgraded))

    def test_intel_text_setup(self):
        with patch.object(app.managed_engine, "intel_trial", return_value=True), \
             patch.object(app.managed_engine, "available", return_value=True), \
             patch.object(app.model_download, "ROOT", self.base / "Models" / "Vision"):
            self.create()
            self.assertEqual(app.local_ai.active.provider, "builtin")
            self.assertEqual(app.local_ai.active.projector, "")
            self.assertEqual(app.local_ai.active.model, "")  # No phantom path before download.
            page = self.page("/models?tab=recommended")
            self.assertIn("Intel CPU trial", page)
            self.assertIn("Download 1.12 GB", page)
            self.assertNotIn("Qwen 2.5 VL 7B", page)
            for route in ("/process-document", "/batch-start"):
                result = self.page(route, dict(file_id=1, model="absent"), 409)
                self.assertIn("Nothing was queued", result)
            with app.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM processing_runs").fetchone()[0], 0)

    def test_settings_sections(self):
        self.assertNotIn('data-settings="', self.page('/settings'))
        self.create()
        page = self.page('/settings')
        links = re.findall(r'href="#([a-z]+)"', page.split('aria-label="Settings sections"')[1].split('</nav>')[0])
        self.assertEqual(links, ['database', 'archives', 'inbox', 'ai', 'defaults', 'storage', 'network'])
        groups = page.split('<div data-settings="')[1:]
        self.assertEqual([g.split('"')[0] for g in groups], links)
        for group, marker in zip(groups, ['/settings/backup', '/settings/preview', '/settings/inbox',
                                         'id="local-ai"', 'id="response-limits"', 'href="/storage"', '/settings/network']):
            self.assertIn(marker, group)
        self.assertIn('href="/settings#archives"', self.page('/settings/preview', dict(folder=self.folder, name='Other')))

    def test_bundle_layout(self):
        resources = self.base / "Contents/Resources"
        home = self.base / "Fresh Home"
        home.mkdir()
        for item in ("LICENSE", "db/schema_audio_v1.sql", "app/backend/video_frame_worker_original.py",
                     "app/backend/inbox_registration_sources.zip", "docs/FART_User_Guide.html"):
            target = resources / item
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(app.ROOT / item, target)
        script = """
import sys
from pathlib import Path
sys.frozen = True
sys._MEIPASS = sys.argv[1]
import server, video_processing
paths = server.app_paths
assert paths.RESOURCES == Path(sys.argv[1]).parent / 'Resources'
assert paths.LEGACY_OUTPUT is None
assert (server.ROOT / 'docs/FART_User_Guide.html').is_file()
assert (server.ROOT / 'LICENSE').is_file()
assert (server.BACKEND / 'inbox_registration_sources.zip').is_file()
video_processing.load_module('video_frame_worker_original.py', 'fixture_worker')
settings = server.settings
assert not list(Path.home().iterdir())
target = settings.destination(str(settings.DEFAULT_FOLDER), 'Research')
assert target == Path.home() / 'AI Research Archive/Databases/Research.db'
settings.write_archive(target)
settings.validate(target)
settings.remember(target)
assert paths.PREFERENCES.is_file()
assert paths.PROCESSING.is_relative_to(Path.home())
assert paths.CACHE.is_relative_to(Path.home())
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(resources.parent / "Frameworks")],
                       cwd=app.ROOT / 'app', env=dict(os.environ, HOME=str(home)), check=True)

    def test_bundled_media_search_path(self):
        paths = app.app_paths
        with patch.dict(os.environ, PATH="/opt/homebrew/bin", TESSDATA_PREFIX="/old"), \
                patch.multiple(paths, RESOURCES=self.base, FROZEN=True):
            root = self.base / "MediaTools"
            paths.configure_media()
            self.assertNotIn("homebrew", os.environ["PATH"])
            self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(root / "bin"))
            self.assertEqual(os.environ["TESSDATA_PREFIX"], str(root / "share/tessdata"))
            self.assertFalse(root.exists())

    def test_development_media_search_path(self):
        paths = app.app_paths
        with patch.dict(os.environ, PATH="/original"), \
                patch.multiple(paths, RESOURCES=self.base, FROZEN=False):
            paths.configure_media()
            self.assertEqual(os.environ["PATH"], "/original")
            root = self.base / "build/MediaTools"
            root.mkdir(parents=True)
            paths.configure_media()
            self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(root / "bin"))

    def test_setup_paths(self):
        paths = app.app_paths
        self.assertEqual(paths.research_root(self.base), self.base / "AI Research Archive")
        old = self.base / "AI RESEARCH ARCHIVE"
        old.mkdir()
        self.assertEqual(paths.research_root(self.base), old)
        inbox = app.settings.DEFAULT_INBOX
        data = dict(folder=self.folder, name='Trial', inbox=inbox)
        self.assertIn(str(inbox), self.page('/settings/preview', data))
        self.assertFalse(inbox.exists())
        self.assertFalse(self.folder.exists())
        self.create()
        self.assertTrue(inbox.is_dir())
        self.assertEqual(app.TEST_INBOX, inbox)
        self.assertFalse(paths.PROCESSING.exists())
        self.assertFalse(paths.CACHE.exists())
        self.assertTrue(app.frame_root().is_relative_to(paths.CACHE))
        with patch.multiple(paths, DATABASES=self.folder, RESEARCH=self.base):
            self.assertEqual(paths.archive_folder(app.DB, "Exports"), self.base / "Exports")

    def test_custom_inbox_setup(self):
        inbox = self.base / 'Existing Inbox'
        data = dict(folder=self.folder, name='Trial', inbox=inbox)
        self.page('/settings/create', data, 409)
        self.assertFalse(self.folder.exists())
        inbox.mkdir()
        original = inbox / 'original.txt'
        original.write_text('keep')
        self.page('/settings/create', data, 303)
        app.initialize_session()
        self.assertEqual(app.TEST_INBOX, inbox)
        self.assertEqual(original.read_text(), 'keep')
        self.assertFalse(app.settings.DEFAULT_INBOX.exists())

    def test_review_keeps_inputs_on_error(self):
        self.create()
        folder = self.base / "QA Databases"
        folder.mkdir()
        data = dict(folder=str(folder) + "/", name="Atlas-QA")
        review = self.page("/settings/preview", data)
        self.assertIn("Create and open Atlas-QA.db?", review)
        self.assertFalse(list(folder.iterdir()))
        data["name"] = 'QA/<bad>"'
        failed = self.page("/settings/preview", data, 409)
        self.assertIn('role="alert" tabindex="-1" autofocus', failed)
        self.assertIn("Use a simple archive name", failed)
        self.assertIn('value="QA/&lt;bad&gt;&quot;"', failed)
        self.assertIn('value="' + data["folder"] + '"', failed)
        self.assertEqual(app.DB, self.folder / "Trial.db")
        self.assertFalse(list(folder.iterdir()))

    def test_license_before_and_after_setup(self):
        expected = (app.ROOT / 'LICENSE').read_text()
        self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE", expected)
        self.assertIn("Version 3, 19 November 2007", expected)
        for active in (False, True):
            if active:
                self.create()
            self.assertIn('href="/license"', self.page('/settings'))
            self.assertEqual(self.page('/license'), expected)

    def test_offline_notices_before_and_after_setup(self):
        document = self.base / "docs/Third-party-notices.html"
        document.parent.mkdir()
        with patch.object(app.app_paths, "RESOURCES", self.base), patch.object(app, "ROOT", self.base):
            self.assertNotIn('href="/notices"', self.page("/settings"))
            self.page("/notices", status=404)
            document.write_text("<h1>Third-party notices · Test</h1>")
            for active in (False, True):
                if active:
                    self.create()
                self.assertIn('href="/notices"', self.page("/settings"))
                self.assertEqual(self.page("/notices"), document.read_text())
                self.assertIn("default-src 'none'", self.headers["Content-Security-Policy"])

    def test_offline_help_before_and_after_setup(self):
        self.assertIn('href="/help"', self.page('/settings'))
        guide = self.page('/help')
        self.assertEqual(guide, (app.ROOT / 'docs' / 'FART_User_Guide.html').read_text())
        self.assertIn('id="recovery"', guide)
        chapters = re.findall(r'<section id="[^"]+">(.*?)</section>', guide, re.S)
        self.assertEqual(len(chapters), 10)
        for chapter in chapters:
            self.assertIn('<figure class="shot">', chapter)
        pictures = re.findall(r'<img [^>]+>', guide)
        self.assertGreaterEqual(len(pictures), 14)
        for picture in pictures:
            self.assertTrue('src="data:image/png;base64,' in picture)
            self.assertTrue(re.search(r'alt="[^"]+"', picture))
        self.assertFalse(self.folder.exists())
        self.create()
        self.assertIn('href="/help"', self.page('/'))
        self.assertEqual(self.page('/help'), guide)

    def test_document_mode_defaults(self):
        self.create()
        values = dict(text="writer", vision="eyes", whisper="speech", interval="10")
        self.assertIn('value="quick" selected', self.page("/settings"))
        self.page("/settings/defaults",dict(values, document_mode="page"))
        self.assertEqual(app.processing_defaults()["document_mode"], "page")
        self.assertIn('value="page" selected', self.page("/settings"))
        self.page("/settings/defaults",dict(values, document_mode="unknown"),409)
        self.page("/settings/defaults",dict(reset_defaults="1"))
        self.assertIn('value="quick" selected', self.page("/settings"))

    def test_archive_processing_defaults(self):
        self.create()
        original = app.processing_defaults()
        values = dict(text='text & more', vision='camera', whisper='speech', interval='12.5')
        saved = self.page('/settings/defaults', values)
        self.assertIn('Processing defaults saved', saved)
        self.assertIn('value="text &amp; more"', saved)
        self.assertEqual(app.processing_defaults(), dict(values, interval=12.5))
        for invalid in (dict(text='  '), dict(vision='x'*201), dict(whisper=''),
                        dict(interval='0'), dict(interval='nan'), dict(interval='inf')):
            self.page('/settings/defaults', dict(values, **invalid), 409)
        self.page('/settings/defaults', dict(values, archive_token='stale', interval='8'), 409)
        self.assertEqual(app.processing_defaults(), dict(values, interval=12.5))
        first = app.DB
        self.create('Second')
        self.assertEqual(app.processing_defaults(), original)
        self.page('/settings/open', dict(path=first), 303)
        self.assertEqual(app.processing_defaults()['vision'], 'camera')
        self.page('/settings/defaults', dict(reset_defaults='1'))
        self.assertEqual(app.processing_defaults(), original)

    def test_storage_report(self):
        self.create()
        output = app.output_root()
        legacy = app.app_paths.LEGACY_OUTPUT / "ocr"
        legacy.mkdir(parents=True)
        original = legacy / "protected.pdf"
        original.write_bytes(b"research")
        output.mkdir(parents=True)
        (output / "ocr").symlink_to(legacy, target_is_directory=True)
        with patch.object(app, "output_root", return_value=output):
            self.assertIn('href="/storage"', self.page('/settings'))
            report = self.page('/storage')
        self.assertIn('New &amp; existing', report)
        self.assertIn('Legacy OCR copies', report)
        self.assertIn('Partial count', report)
        self.assertEqual(report.count('8 bytes</td>'), 1)
        self.assertNotIn('protected.pdf', report)
        self.assertEqual(original.read_bytes(), b"research")
        self.assertFalse((output / "video_frames").exists())

    def setup_models(self):
        self.addCleanup(setattr, app.local_ai, "active", app.local_ai.active)
        self.addCleanup(setattr, app.model_download, "current", app.model_download.current)
        workers = patch.object(app, "_workers", set())
        workers.start()
        self.addCleanup(workers.stop)
        for change in (patch.object(app.managed_engine, "available", return_value=True),
                       patch.multiple(app.model_download, ROOT=self.base/"models"/"vision",
                                      EXISTING=self.base/"external"/"publisher"/"repo")):
            change.start()
            self.addCleanup(change.stop)

    def add_model(self, name, vision=False, folder=None):
        home = self.base / "external" / "publisher" / (folder or name)
        home.mkdir(parents=True)
        model = home / (name + ".gguf")
        model.write_bytes(b"GGUFmodel")
        if vision:
            (home / "mmproj.gguf").write_bytes(b"GGUFprojector")
        return next(e for e in app.model_manager.inventory() if e.model == model)

    def save_models(self, text, vision, status=200):
        return self.page("/settings/defaults", dict(text=text, vision=vision, whisper="speech",
                                                   interval=13, text_tokens=512, vision_tokens=768), status)

    def test_independent_defaults_automatic_and_per_archive(self):
        self.setup_models()
        self.create()
        text = self.add_model("writer")
        self.assertEqual(app.processing_defaults()["text"], "writer")
        self.assertFalse(app.processing_defaults()["vision"])
        eyes = self.add_model("eyes", True)
        self.assertFalse(app.processing_defaults()["text"])
        self.assertEqual(app.processing_defaults()["vision"], "eyes")
        self.assertIn("Automatic · eyes", self.page("/settings"))
        other = self.add_model("photo", True)
        self.assertFalse(app.processing_defaults()["vision"])
        self.save_models(text.key, eyes.key)
        self.save_models(eyes.key, text.key, 409)
        app.initialize_session()
        first = app.DB
        self.assertEqual(app.processing_defaults()["vision"], "eyes")
        self.assertEqual(app.processing_defaults()["text"], "writer")
        self.assertEqual(app.processing_defaults()["vision_tokens"], 768)
        self.create("Another")
        self.assertFalse(app.processing_defaults()["vision"])
        self.save_models(eyes.key, other.key)
        self.assertEqual(app.processing_defaults()["text"], "eyes")
        self.page("/settings/open", {"path":first}, 303)
        self.assertEqual(app.processing_defaults()["vision"], "eyes")
        self.assertEqual(app.processing_defaults()["text"], "writer")
        self.page("/settings/defaults", {"reset_defaults":1})
        self.assertFalse(app.processing_defaults()["text"])
        self.assertFalse(app.processing_defaults()["vision"])

    def test_role_load_controls_do_not_change_saved_choices(self):
        self.setup_models()
        self.create()
        writer = self.add_model("writer")
        eyes = self.add_model("eyes", True)
        alternate = self.add_model("alternate", True)
        self.save_models(writer.key, eyes.key)
        controls = self.page("/settings")
        self.assertIn("Load text model", controls)
        self.assertIn("Load vision model", controls)
        with patch.object(app.managed_engine.engine, "start") as start:
            self.page("/settings/ai-start", dict(key=alternate.key), 303)
            chosen = start.call_args.args[0]
            self.assertEqual(chosen.alias, "alternate")
            with patch.object(app.managed_engine.engine, "server", chosen), patch.object(
                    app.managed_engine.engine, "running", return_value=True):
                self.assertIn("Loaded · alternate", self.page("/settings"))
                entries = app.model_manager.choices()
                self.assertEqual([e["id"] for e in entries if e["loaded"]], ["alternate"])
            self.assertEqual(app.processing_defaults()["vision"], "eyes")
            self.page("/settings/ai-select", dict(key=alternate.key), 303)
            self.assertEqual(app.processing_defaults()["text"], "writer")
            self.assertEqual(app.processing_defaults()["vision"], "alternate")

    def test_job_override_and_mixed_batch_route_actual_models(self):
        from registration import register
        from PIL import Image
        self.setup_models()
        self.create()
        writer = self.add_model("writer")
        eyes = self.add_model("eyes", True)
        self.add_model("alternate")
        self.save_models(writer.key, eyes.key)
        doc, image = self.base/"sample.txt", self.base/"photo.png"
        doc.write_text("The field team studied twenty birds by Cedar Lake.")
        Image.new("RGB", (32, 32), "blue").save(image)
        register(app.DB, doc, "document")
        modules = app.load_media_modules(app.BACKEND / "inbox_registration_sources.zip", self.base)
        register(app.DB, image, "image", image_module=modules["image"])
        self.page("/process-image", dict(file_id=2, model="writer"), 409)
        custom = dict(file_id=["1","2"], batch_mode=["custom"])
        self.assertIsNone(app.setup_problem("/batch-start", custom))
        self.assertEqual(custom["extraction_text"], ["writer"])
        self.assertEqual(custom["extraction_vision"], ["eyes"])
        one_image = dict(file_id=["2"])
        self.assertIsNone(app.setup_problem("/custom-extraction", one_image))
        self.assertEqual(one_image["model"], ["eyes"])
        requests = []
        def answer(request, timeout):
            if request.full_url.endswith("/apply-template"):
                return io.BytesIO(b'{"prompt":"formatted"}')
            if request.full_url.endswith("/tokenize"):
                return io.BytesIO(b'{"tokens":[1,2,3]}')
            requests.append(json.loads(request.data)["model"])
            return io.BytesIO(b'{"choices":[{"message":{"content":"Complete sample card"}}]}')
        with patch.multiple(app.managed_engine.engine, server=app.local_ai.active, key="key"), patch.object(
                app.managed_engine.engine, "start", return_value="key") as launch, patch.object(
                app.local_ai, "open_request", side_effect=answer):
            self.page("/batch-start", dict(file_id=[1,2], batch_mode="missing"), 303)
            for thread in list(app._workers):
                thread.join(5)
            self.page("/process-document", dict(file_id=1, model="alternate"), 303)
            for thread in list(app._workers):
                thread.join(5)
            with app.connect() as db:
                runs = [tuple(row) for row in db.execute(
                    "SELECT status,model_id,error_text FROM processing_runs WHERE model_id IS NOT NULL ORDER BY id")]
            self.assertEqual([r[0] for r in runs], ["completed"]*3, runs)
            self.assertCountEqual([r[1] for r in runs], ["writer","eyes","alternate"])
            self.assertEqual(set(requests), {"writer","eyes","alternate"})
            for call in launch.call_args_list:
                server = call.args[0]
                self.assertEqual(bool(server.projector), server.alias == "eyes")
        self.assertEqual(app.processing_defaults()["text"], "writer")
        self.assertEqual(app.processing_defaults()["vision"], "eyes")

    def test_per_stage_defaults_and_bad_pair(self):
        self.setup_models()
        self.create()
        text = self.add_model("writer")
        eyes = self.add_model("eyes", True)
        self.save_models(text.key, eyes.key)
        data = dict(video_options=["1"], video_stage=["frames","summary","custom"])
        self.assertIsNone(app.setup_problem("/process-video", data))
        self.assertEqual((data["vision"],data["summary"],data["custom_model"]), (["eyes"],["writer"],["writer"]))
        pdf = dict(pdf_fallback=["vision"])
        self.assertIsNone(app.setup_problem("/process-pdf", pdf))
        self.assertEqual((pdf["pdf_model_single"],pdf["pdf_vision"]), (["writer"],["eyes"]))
        audio = dict(whisper=["untouched"])
        self.assertIsNone(app.setup_problem("/process-audio", audio))
        self.assertEqual(audio, dict(whisper=["untouched"], summary=["writer"]))
        eyes.projector.write_bytes(b"bad")
        self.assertFalse(app.processing_defaults()["vision"])
        self.assertIn("vision", app.setup_problem("/process-image", {}))
        self.assertIsNone(app.setup_problem("/process-document", {}))

    def test_duplicate_names_and_legacy_pair(self):
        self.setup_models()
        self.create()
        first = self.add_model("same", True)
        second = self.add_model("same", folder="other")
        self.save_models(second.key, first.key)
        defaults = app.processing_defaults()
        self.assertNotEqual(defaults["text"], defaults["vision"])
        routes = app.model_manager.Catalog().routes()
        self.assertEqual(routes[defaults["vision"]].model, str(first.model))
        self.assertEqual(routes[defaults["text"]].model, str(second.model))
        old = app.local_ai.Connection("builtin",18080,str(first.model),str(first.projector))
        app.settings.save_connection(app.DB, old)
        app.initialize_session()
        self.assertEqual(app.processing_defaults()["text"], defaults["vision"])
        self.assertEqual(app.processing_defaults()["vision"], defaults["vision"])

    def test_first_archive_setup_skip_and_return(self):
        self.setup_models()
        with patch.object(app.managed_engine.engine, "start") as start, patch(
                "urllib.request.urlopen") as network:
            self.page("/settings/create", dict(folder=self.folder, name="Trial"), 303)
            self.assertEqual(self.headers["Location"], "/models?setup=1")
            page = self.page("/models?setup=1")
            for word in ("Skip for now", "Download 1.12 GB", "Download 6.04 GB", "Hugging Face",
                         "Apache 2.0", "estimated memory", "SHA-256"):
                self.assertIn(word, page)
            self.assertIn('href="/models?setup=1"', self.page("/inbox"))
            app.initialize_session()
            self.assertIn("Local AI needs a model", self.page("/inbox"))
            self.page("/settings/create", dict(folder=self.folder, name="Second"), 303)
            self.assertEqual(self.headers["Location"], "/settings")
            self.page("/settings/open", dict(path=self.folder/"Trial.db"), 303)
            self.assertEqual(self.headers["Location"], "/settings")
            network.assert_not_called()
            start.assert_not_called()

    def test_first_open_existing_archive_and_cancel(self):
        self.setup_models()
        target = self.base/"Existing.db"
        app.settings.write_archive(target)
        self.page("/settings/open", dict(path=target), 303)
        self.assertEqual(self.headers["Location"], "/models?setup=1")
        job = app.model_download.Transfer("text")
        app.model_download.current = job
        job.status = "running"
        page = self.page("/models?setup=1")
        self.assertIn("Cancel download", page)
        self.assertIn("location.replace('/models?setup=1')", page)
        self.page("/settings/ai-cancel", dict(setup=1, transfer="stale"), 409)
        self.assertFalse(job.cancel.is_set())
        self.page("/settings/ai-cancel", dict(setup=1, transfer=job.token), 303)
        self.assertTrue(job.cancel.is_set())
        self.assertEqual(self.headers["Location"], "/models?setup=1")
        job.status = "cancelled"
        self.assertIn("download cancelled", self.page("/models?setup=1"))

    def test_setup_download_verify_test_and_persist(self):
        import hashlib
        from dataclasses import replace
        self.setup_models()
        self.create()
        catalog = app.model_download.catalog()
        raw = b"GGUFsample"
        catalog["text"] = replace(catalog["text"], files=(("sample.gguf", len(raw), hashlib.sha256(raw).hexdigest()),))
        def fetch(data):
            stream = io.BytesIO(data)
            stream.geturl = lambda: "https://huggingface.co/test"
            with patch("urllib.request.urlopen", return_value=stream):
                self.page("/settings/ai-download", dict(setup=1, package="text"), 303)
                self.assertEqual(self.headers["Location"], "/models?setup=1")
                for worker in list(app._workers):
                    worker.join(timeout=3)
        with patch.object(app.model_download, "catalog", return_value=catalog):
            fetch(b"GGUFbroken")
            self.assertIn("verification failed", self.page("/models?setup=1"))
            self.assertFalse(app.model_manager.inventory())
            fetch(raw)
            self.assertIn("verified. Choose Load and test", self.page("/models?setup=1"))
            entry, = app.model_manager.inventory()
            fields = dict(setup=1, key=entry.key)
            previous = app.SESSION.token
            with patch.object(app.managed_engine.engine, "start", return_value="secret"), patch.object(
                    app.local_ai, "open_request", side_effect=[io.BytesIO(b'{}'),
                    io.BytesIO(b'{"choices":[{"message":{"content":"Ready"}}]}')]) as call:
                self.assertIn("test request failed", self.page("/settings/ai-select", fields, 409))
                self.assertFalse(app.settings.connection(app.DB).model)
                self.assertEqual(app.SESSION.token, previous)
                page = self.page("/settings/ai-select", fields)
                self.assertIn("Ready to research", page)
                self.assertIn("Text passed (Ready)", page)
                self.assertIn("Open Inbox", page)
                req = call.call_args.args[0]
                self.assertEqual(req.full_url, "http://127.0.0.1:18080/v1/chat/completions")
                self.assertEqual(req.get_header("Authorization"), "Bearer secret")
                self.assertNotIn(str(app.DB), req.data.decode())
                self.page("/settings/ai-select", dict(fields, archive_token=previous), 409)
                self.assertEqual(call.call_count, 2)
            app.initialize_session()
            self.assertEqual(app.local_ai.active.alias, "sample")
            self.assertNotIn("Local AI needs a model", self.page("/inbox"))

    def test_verify_model_does_not_switch_archive_or_trust_arbitrary_replies(self):
        self.setup_models()
        self.create()
        entry = self.add_model("trial",vision=True)
        previous = app.local_ai.active
        self.assertIn("Verify and test",self.page("/models"))
        fields = dict(key=entry.key)
        replies = [io.BytesIO(json.dumps({"choices":[{"message":{"content":v}}]}).encode())
                   for v in ("Ready", "<red>", "", "blue","anything","blue")]
        with patch.object(app.managed_engine.engine,"start",return_value="key"), patch.object(
                app.local_ai,"open_request",side_effect=replies) as send:
            page = self.page("/settings/ai-verify",fields)
            self.assertIn("Integrity unverified",page)
            self.assertIn("Passed · Ready",page)
            self.assertIn("Failed",page)
            self.assertIn("&lt;red&gt;",page)
            self.assertNotIn("<red>",page)
            page = self.page("/settings/ai-verify",fields)
            self.assertIn("returned no text",page)
            self.assertIn("Passed · blue",page)
            self.assertIn("Expected ready",self.page("/settings/ai-select",dict(fields,setup=1),409))
            for call in send.call_args_list:
                self.assertNotIn(str(self.base),call.args[0].data.decode())
        self.assertEqual(app.local_ai.active,previous)

    def test_managed_integrity_blocks_changed_projector_before_inference(self):
        import hashlib
        self.setup_models()
        self.create()
        root = app.model_download.ROOT
        root.mkdir(parents=True)
        files = []
        for name in ("main.gguf","mmproj.gguf"):
            raw = b"GGUFsample"
            (root/name).write_bytes(raw)
            files.append((name,len(raw),hashlib.sha256(raw).hexdigest()))
        package = app.model_download.Package("Sample","","","",root,"","",tuple(files))
        with patch.object(app.model_download,"catalog",return_value={"vision":package}):
            entry, = app.model_manager.inventory()
            server = app.model_manager.connection_for(entry.key)
            self.assertEqual(app.model_download.verify_files(server),[("Model",True),("Vision projector",True)])
            package.paths[1].write_bytes(b"GGUFbroken")
            with self.assertRaisesRegex(ValueError,"Vision projector.*SHA-256 mismatch"):
                app.managed_engine.engine.start(server,app.local_ai.open_request)
            with patch.object(app.local_ai,"compatibility") as probe:
                page = self.page("/settings/ai-verify",dict(key=entry.key))
                self.assertIn("SHA-256 mismatch",page)
                probe.assert_not_called()
            package.paths[0].write_bytes(b"GGUF")
            with self.assertRaisesRegex(ValueError,"File size changed"):
                app.model_download.verify_files(server)

    def test_setup_vision_uses_generated_image(self):
        server = app.local_ai.Connection("builtin", 18080, "/sample.gguf", "/projector.gguf")
        response = io.BytesIO(b'{"choices":[{"message":{"content":"blue"}}]}')
        with patch.object(app.managed_engine.engine, "start", return_value="key"), patch.object(
                app.local_ai, "open_request", side_effect=[
                    io.BytesIO(b'{"choices":[{"message":{"content":"Ready."}}]}'), response]) as call:
            self.assertIn("Vision passed (blue)",app.local_ai.test_builtin(server))
            self.assertEqual(call.call_count,2)
            content = json.loads(call.call_args.args[0].data)["messages"][0]["content"]
            self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_clean_account_model_selection(self):
        self.addCleanup(setattr, app.local_ai, "active", app.local_ai.active)
        folder = self.base / "models"
        with patch.object(app.managed_engine, "available", return_value=True), patch.multiple(
                app.model_download, ROOT=folder/"vision", EXISTING=self.base/"external"/"publisher"/"repo"):
            self.assertIn("downloaded separately", self.page("/settings"))
            self.create()
            self.assertEqual(app.local_ai.active.model, "")
            self.assertIn("Choose a model before AI analysis", self.page("/settings"))
            self.assertEqual(json.loads(self.page("/lm-models?installed=1"))["models"], [])
            self.assertIn("Use and load", app.setup_problem("/process-document", {"model":["pasted"]}))
            self.assertIsNone(app.setup_problem("/process-video", {"video_options":["1"],"video_stage":["transcript"]}))
            files = app.model_download.package("text")
            files.root.mkdir(parents=True)
            with files.paths[0].open("wb") as f:
                f.write(b"GGUF")
                f.truncate(files.total)
            entry, = json.loads(self.page("/lm-models?installed=1"))["models"]
            self.assertFalse(entry["loaded"] or entry["selected"] or entry["vision"])
            selection = dict(key=entry["key"], inline=1)
            self.page("/settings/ai-select", dict(key="unknown", inline=1), 409)
            old = app.SESSION.token
            with patch.object(app.managed_engine.engine, "start") as start:
                result = json.loads(self.page("/settings/ai-select", selection))
                start.assert_called_once_with(app.local_ai.active, app.local_ai.open_request, window=0)
            self.assertEqual(result["token"], app.SESSION.token)
            self.assertNotEqual(old, result["token"])
            self.page("/settings/ai-select", dict(selection, archive_token=old), 409)
            self.assertEqual(app.processing_defaults()["text"], files.paths[0].stem)
            self.assertIn("vision model", app.setup_problem("/process-image", {}))
            self.assertIsNone(app.setup_problem("/process-document", {}))
            self.assertIn("differs", app.setup_problem("/process-document", {"model":["pasted"]}))
            self.assertEqual(app.processing_defaults()["vision"], "")
            before = app.local_ai.active
            other = self.base / "other.gguf"
            other.write_bytes(b"GGUF")
            entry = app.model_manager.Entry(other, None, 4)
            selection["key"] = entry.key
            with patch.object(app.model_manager, "inventory", return_value=[entry]), patch.object(
                    app.managed_engine.engine, "start", side_effect=ValueError("load failed")):
                self.assertIn("load failed", self.page("/settings/ai-select", selection, 409))
            self.assertEqual(app.settings.connection(app.DB), before)

    def test_adapter_is_not_a_standalone_model(self):
        import struct
        path = self.base / "weights.gguf"
        path.write_bytes(b"GGUF" + struct.pack("<Q12sIQ7s", 12, b"general.type", 8, 7, b"adapter"))
        entry = app.model_manager.Entry(path, None, path.stat().st_size)
        with patch.object(app.model_manager, "inventory", return_value=[entry]):
            choice, = app.model_manager.choices()
            self.assertIn("requires a base model", choice["unavailable"])
            with patch.object(app.managed_engine, "available", return_value=True):
                with self.assertRaisesRegex(ValueError, "Adapter only"):
                    app.model_manager.load_choice(choice["key"])
            self.assertIn("Adapter only", app.model_manager.installed_card(entry, False))
            with self.assertRaisesRegex(ValueError, "adapter"):
                app.managed_engine.checked_file(path)

    def test_missing_projector_remains_visible(self):
        model = self.base / "camera.gguf"
        model.write_bytes(b"GGUF")
        projector = self.base / "missing.gguf"
        with patch.object(app.model_manager, "packages", return_value={}), patch.object(
                app.settings, "read_preferences", return_value={"gguf_files": {str(model): str(projector)}}), patch.object(
                app.model_download, "EXISTING", self.base/"external"/"publisher"/"repo"), patch.object(
                app.local_ai, "active", app.local_ai.Connection()):
            choice, = app.model_manager.choices()
            self.assertIn("Missing projector", choice["unavailable"])
            projector.write_bytes(b"GGUF")
            restored, = app.model_manager.choices()
            self.assertEqual(restored["key"], choice["key"])
            self.assertTrue(restored["vision"])
            self.assertFalse(restored["unavailable"])

    def test_builtin_connection(self):
        self.addCleanup(setattr, app.local_ai, 'active', app.local_ai.active)
        model = self.base / 'test.gguf'
        projector = self.base / 'view.gguf'
        for file in (model, projector):
            file.write_bytes(b'GGUF')
        with patch.object(app.managed_engine, "available", return_value=True), patch.object(
                app.model_download, 'available_pair', return_value=(model, projector)):
            self.create()
            self.assertEqual(app.local_ai.active.provider, 'builtin')
            self.assertEqual(app.processing_defaults()['vision'], 'test')
            self.assertEqual(app.processing_defaults()['text'], 'test')
            self.assertIn("Load and test", self.page("/models?setup=1"))
            self.create("Second")
            self.assertEqual(app.processing_defaults()['vision'], 'test')
            self.assertIn('Use them in place', self.page('/settings'))
            self.page('/settings/ai', dict(provider='builtin', model=model, port=18080,
                                          projector=model), 409)
            self.page('/settings/ai', dict(provider='builtin', model=model, port=18081,
                                          projector=projector), 303)
            app.initialize_session()
            self.assertEqual(app.local_ai.active.port, 18081)
            self.assertEqual(app.local_ai.active.projector, str(projector))
            with patch.object(app.managed_engine.engine, 'start') as start:
                self.page('/settings/ai-start', {}, 303)
                start.assert_called_once()
            with patch.object(app.managed_engine.engine, 'stop') as stop:
                self.page('/settings/ai-stop', {}, 303)
                stop.assert_called_once()

    def test_model_manager_inventory_and_selection(self):
        self.addCleanup(setattr, app.local_ai, 'active', app.local_ai.active)
        self.create()
        folder = self.base / "external" / "publisher" / "vision"
        folder.mkdir(parents=True)
        model = folder / "Archive & test.gguf"
        projector = folder / "mmproj-f16.gguf"
        model.write_bytes(b"GGUF")
        projector.write_bytes(b"GGUF")
        with patch.object(app.managed_engine, 'available', return_value=True), patch.multiple(
                app.model_download, ROOT=self.base/'models'/'vision', EXISTING=folder):
            self.assertIn('href="/models"', self.page('/settings'))
            installed = self.page('/models')
            self.assertIn("Installed (1)", installed)
            self.assertIn("Archive &amp; test", installed)
            self.assertIn("Text and vision", installed)
            self.assertNotIn('Move to Trash', installed)
            rec = self.page('/models?tab=recommended')
            self.assertIn('Qwen 2.5 1.5B', rec)
            self.assertIn('6.04 GB', rec)
            self.assertIn('1.12 GB', rec)
            self.assertIn('Browse Hugging Face', rec)
            self.page('/settings/ai-download', dict(package='../bad'), 409)
            self.page('/settings/ai-trash', dict(package=str(folder)), 409)
            self.page('/settings/ai', dict(provider='builtin', port=18080, model=model,
                      projector=projector, manager=1), 303)
            self.assertIn('Selected for this archive', self.page('/models'))
            self.assertEqual(app.processing_defaults()['vision'], model.stem)
            self.assertEqual(model.read_bytes(), b"GGUF")
            self.assertEqual(projector.read_bytes(), b"GGUF")

    def test_manager_transfer_progress_and_cancel(self):
        self.create()
        transfer = app.model_download.Transfer('text')
        transfer.status = 'running'
        transfer.done = transfer.package.total // 2
        with patch.object(app.model_download, 'current', transfer):
            self.assertEqual(json.loads(self.page('/ai-progress'))['percent'], 50)
            self.assertIn('Cancel download', self.page('/models'))
            self.page('/settings/ai-cancel', dict(transfer='stale'), 409)
            self.assertFalse(transfer.cancel.is_set())
            self.page('/settings/ai-cancel', dict(transfer=transfer.token, manager=1), 303)
            self.assertTrue(transfer.cancel.is_set())

    def test_local_server_per_archive(self):
        self.addCleanup(setattr, app.local_ai, 'active', app.local_ai.active)
        self.create()
        first = app.DB
        token = app.SESSION.token
        for provider, port in [('unknown', 80), ('custom', 'host'), ('ollama', 0),
                               ('llamacpp', 8766), ('custom', 65536)]:
            self.page('/settings/ai', dict(provider=provider, port=port), 409)
        self.page('/settings/ai', dict(provider='ollama', port=11434), 303)
        saved = self.page("/settings")
        self.assertIn("127.0.0.1:11434/v1", saved)
        self.page('/settings/ai', dict(provider='custom', port=7777, archive_token=token), 409)
        app.initialize_session()
        self.assertEqual(app.local_ai.active.provider, 'ollama')
        self.create('Separate')
        self.assertEqual(app.local_ai.active.provider, 'lmstudio')
        self.page('/settings/open', dict(path=first), 303)
        self.assertEqual(app.local_ai.active.port, 11434)
        with patch.object(app.settings, 'busy', return_value=True):
            self.page('/settings/ai', dict(provider='custom', port=7777), 409)
        self.assertEqual(app.local_ai.active.port, 11434)

    def test_processing_setup(self):
        self.assertNotIn('id="check-studio"', self.page('/settings'))
        self.create()
        output = self.base / 'A & B' / 'output'
        with patch.object(app, 'output_root', return_value=output), \
             patch.object(app.settings.shutil, 'which', return_value=None), \
             patch.object(app.local_ai, 'open_request') as request:
            page = self.page('/settings')
            request.assert_not_called()
        self.assertIn('A &amp; B/output', page)
        self.assertIn('GiB free', page)
        self.assertNotIn('Not found: ffmpeg', page)
        self.assertIn('Choose FFmpeg', page)
        self.assertIn('ffprobe', page)
        self.assertIn('tesseract (text recognition)', page)
        self.assertIn('id="check-studio"', page)
        self.assertFalse(output.parent.exists())
        with patch.object(app.settings.shutil, 'disk_usage', side_effect=PermissionError):
            self.assertIn('Free space unavailable', self.page('/settings'))

    def test_first_run(self):
        self.assertIn('Welcome to F.A.R.T.', self.page('/'))
        self.assertFalse(self.folder.exists())
        review = self.page('/settings/preview', dict(folder=self.folder, name='Trial'))
        self.assertIn('Trial.db', review)
        self.assertIn(app.SESSION.token, review)
        self.assertFalse(self.folder.exists())
        self.create()
        before = app.DB.read_bytes()
        self.page('/settings/create', dict(folder=self.folder, name='Trial'), 409)
        self.assertEqual(app.DB.read_bytes(), before)
        self.assertIn(app.SESSION.token, self.page('/workspaces'))
        for path in ['/', '/?recent=1', '/processing']:
            self.assertIn('Manage databases', self.page(path))
        app.initialize_session()
        self.assertEqual(app.DB, self.folder/'Trial.db')
        app.DB.rename(self.folder/'Moved.db')
        app.initialize_session()
        self.assertIn('Archive unavailable', self.page('/'))
        self.assertFalse(app.DB.exists())
        self.page('/settings/open', dict(path=self.folder/'Moved.db'), 303)

    def make_ocr_pair(self):
        self.create()
        with app.connect() as db:
            for fid, name in enumerate(('scan.pdf', 'copy.pdf'), 1):
                path = self.base / name
                path.write_text(name)
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?, ?, ?, 'pdf', ?, ?, ?)""",
                           (fid, str(path), name, app.sha256(path), path.stat().st_size, app.now()))
            db.execute("INSERT INTO derivatives(source_file_id,derivative_file_id,kind,created_utc) VALUES(1,2,'ocr_pdf','now')")
            db.execute("INSERT INTO cards(file_id,editable_card,original_ai_card) VALUES(2,'OCRworking','OCRmachine')")
            db.execute("INSERT INTO analysis_pdf_card_edits VALUES(2,2,'OldCorrection','now')")
            db.execute("INSERT INTO analysis_outputs(file_id,analysis_kind,response_text,created_utc) VALUES(2,'pdf_analysis','OlderResult','now')")
            db.execute("INSERT INTO analysis_output_edits VALUES(1,2,'EditedResult','now')")

    def test_filtered_card_navigation(self):
        self.make_ocr_pair()
        with app.connect() as db:
            for fid in (3, 4, 5):
                name = f"scan{fid}.pdf"
                db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                              VALUES(?, ?, ?, 'pdf', ?, 1, 'now')""",
                           (fid, str(self.base / name), name, str(fid)*64))
                if fid != 4:
                    db.execute("""INSERT INTO cards(file_id,original_ai_card,editable_card,generated_utc)
                                  VALUES(?, 'AI', 'Working', ?)""", (fid, f"2026-01-0{6-fid}"))
        query = "type=pdf&processing=processed"
        first = self.page("/?" + query)
        self.assertIn("disabled>◀ Previous", first)
        self.assertIn("1 of 3", first)
        editor = self.page("/edit-card?source_id=3&card_id=3&" + query)
        self.assertIn("2 of 3", editor)
        self.assertIn("beforeunload", editor)
        self.assertIn('/?id=1&amp;type=pdf&amp;processing=processed">◀ Previous', editor)
        self.assertIn('/?id=5&amp;type=pdf&amp;processing=processed">Next ▶', editor)
        last = self.page("/?id=5&" + query)
        self.assertIn("3 of 3", last)
        self.assertIn("disabled>Next ▶", last)

    def test_card_return_preserves_filters(self):
        self.make_ocr_pair()
        filters = dict(q="scan.pdf", type="pdf", review="all", workspace="all",
                       processing="processed", recent="1")
        page = self.page("/?" + urlencode(filters))
        editor = self.page("/edit-card?source_id=1&card_id=2&" + urlencode(filters))
        for form, body in [("edit-card", page), ("save-card", editor)]:
            fields = body.split(f'action="/{form}">')[1].split("</form>")[0]
            for key, value in filters.items():
                self.assertIn(f'name="{key}" value="{value}"', fields)
        target = "/?id=1&" + urlencode(filters)
        self.assertIn(target.replace("&", "&amp;") + '">Cancel', editor)
        self.page("/save-card", dict(source_id=1, card_id=2, version=app.card_version("OCRworking"),
                                     card_text="Revised card", **filters), 303)
        self.assertEqual(self.headers["Location"], target)
        self.assertIn("Revised card", self.page(target))

    def test_no_section_summaries_filter(self):
        self.make_ocr_pair()
        query = "/?no_sections=1&processing=processed&q=OCRworking"
        page = self.page(query)
        self.assertIn("Archive items (1)", page)
        self.assertIn('name="no_sections" value="1" checked', page)
        self.assertIn("Recently added (1)", self.page(query+"&recent=1"))
        with app.connect() as db:
            db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                          VALUES(3,'photo.jpg','photo.jpg','image',hex(zeroblob(32)),10,'now')""")
            job = db.execute("""INSERT INTO processing_runs(file_id,job_type,status)
                                VALUES(2,'pdf_interface','failed')""").lastrowid
            app.checkpoints.save(db,job,"test",0,0,"temporary input")
        self.assertIn("Archive items (1)", self.page("/?no_sections=1"))
        with app.connect() as db:
            app.checkpoints.save(db,job,"test",1,5,"partial notes")
        page = self.page("/?no_sections=1&id=1")
        self.assertIn("Archive items (0)",page)
        self.assertNotIn("<h1>scan.pdf</h1>",page)
        self.assertIn("Archive items (0)",self.page(query))
        self.assertIn("Archive items (2)",self.page("/"))
        search = self.page("/?q=partial")
        self.assertIn(f"sections={job}&amp;part=1#section-1",search)
        tab = self.page(f"/?id=1&sections={job}&part=1")
        self.assertIn('id="section-1" open',tab)
        self.assertIn("partial notes",tab)
        self.assertIn(f'job={job}&amp;file_id=2&amp;download=1',tab)

    def test_ocr_archive_identity(self):
        self.make_ocr_pair()
        self.assertIn('1 items ·', self.page('/settings'))
        for base, label in [('/?', 'Archive items'), ('/?recent=1&', 'Recently added')]:
            for term in ('', 'copy.pdf', 'OCRworking', 'OCRmachine', 'OldCorrection', 'OlderResult', 'EditedResult'):
                page = self.page(base + 'q=' + term)
                self.assertIn(label + ' (1)', page)
                self.assertIn('<h1>scan.pdf</h1>', page)
                self.assertNotIn('aria-label="Select copy.pdf"', page)
            self.assertIn(label + ' (0)', self.page(base + 'review=no_card'))
            self.assertIn(label + ' (1)', self.page(base + 'processing=processed'))
            self.assertIn(label + ' (0)', self.page(base + 'processing=unprocessed'))
        page = self.page('/?id=2')
        for expected in ('<h1>scan.pdf</h1>', 'Open original PDF', 'Open OCR copy',
                         'source_id=1&amp;card_id=2', 'saved-analysis?file_id=2&amp;output_id=1',
                         'saved-pdf-card?file_id=2&amp;card_id=2'):
            self.assertIn(expected, page)
        self.assertIn('EditedResult', self.page('/saved-analysis?file_id=2&output_id=1'))
        self.assertIn('OldCorrection', self.page('/saved-pdf-card?file_id=2&card_id=2'))
        with app.connect() as db:
            db.execute("INSERT INTO cards(file_id,editable_card) VALUES(1,'Primary')")
        self.page('/save-card', dict(source_id=1,card_id=2,version=app.card_version('OCRworking'),card_text='ChangedOCR'),303)
        page = self.page('/?q=ChangedOCR')
        self.assertIn('Primary',page)
        self.assertIn('ChangedOCR',page)
        self.assertEqual(self.page('/card-export?source_id=1&card_id=2'),'ChangedOCR')

    def setup_scan(self):
        import pymupdf
        from registration import register
        self.create()
        self.source = self.base / 'sketch.pdf'
        with pymupdf.open() as pdf:
            for n in range(2):
                page = pdf.new_page()
                page.draw_rect((20, 20, 200, 300))
            pdf.save(self.source)
        register(app.DB, self.source, 'pdf')
        root = patch.object(app, 'output_root', return_value=self.base/'generated')
        root.start()
        self.addCleanup(root.stop)
        def fake_ocr(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(self.source.read_bytes())
            return subprocess.CompletedProcess(cmd, 0)
        mock = patch("pdf_pipeline.subprocess.run", side_effect=fake_ocr)
        self.ocr = mock.start()
        self.addCleanup(mock.stop)

    def submit_scan(self, action, batch=False, mode='missing'):
        fields = dict(file_id=1, pdf_fallback=action, pdf_vision='eyes')
        if batch:
            self.page('/batch-start', dict(fields, pdf_model='text', batch_mode=mode), 303)
        else:
            self.page('/process-pdf', dict(fields, pdf_model_single='text'))
        for thread in list(app._workers):
            thread.join(5)
            self.assertFalse(thread.is_alive())
        with app.connect() as db:
            row = db.execute("SELECT status,error_text FROM processing_runs WHERE file_id=1 AND job_type LIKE 'pdf_%' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertNotEqual(row[0], 'failed', row[1])
            return row[0]

    def test_nemotron_recommendation(self):
        self.create()
        with patch.object(app.managed_engine, "available", return_value=True), patch.object(app.managed_engine, "intel_trial", return_value=False):
            for path in ("/models?tab=recommended", "/models?setup=1"):
                body = self.page(path)
                self.assertLess(body.index("About our recommendations"), body.index("Nemotron 3.5"))
                self.assertIn("IQ2_M", body)
        transfer = app.model_download.Transfer("nemotron")
        import hashlib
        self.assertEqual(transfer.package.root.name, "hf-" + hashlib.sha256(transfer.manifest).hexdigest())

    def test_diagnostics_excludes_private_data(self):
        import base64
        self.create()
        secret = "/Users/Private/Personal.txt"
        with app.connect() as db:
            settings = dict(prompt=secret, response_limits=dict(reasoning="off", token_mode="auto"),
                            load_estimate=dict(model=2**30, tokens=4096))
            db.execute("""INSERT INTO processing_runs(job_type,model_id,status,settings_json,error_text)
                       VALUES('pdf_interface',?,'failed',?,?)""",
                       (secret, json.dumps(settings), "Too little estimated memory " + secret))
        for path in ("/settings", "/processing"):
            self.assertIn("Export diagnostic report", self.page(path))
        body = self.page("/diagnostics")
        report = base64.b64decode(re.search('base64,([^"]+)', body)[1]).decode()
        self.assertIn(report, body)
        self.assertNotIn(secret, report)
        for label in ("Insufficient estimated memory", "1.00 GiB", "Reasoning off", "Responses auto"):
            self.assertIn(label, report)

    def test_inbox_process_over_500(self):
        self.create()
        folder = self.base / "bulk"
        folder.mkdir()
        names, snapshot = [], []
        for i in range(501):
            path = folder / f"source-{i:04}.txt"
            path.write_text(f"Research note {i}")
            names.append(path.name)
            snapshot.append(json.dumps({"name":path.name, "sha256":app.sha256(path)}))
        result = self.page("/register-inbox", dict(database=app.DB, folder=folder,
                          scan_item=snapshot, filename=names, process_filename=names))
        ids = re.findall(r'name="file_id" value="(\d+)"', result)
        self.assertEqual(len(ids), len(names))
        preview = self.page("/batch-preview", dict(file_id=ids + ids[:1]))
        self.assertIn("Review 501 selected items", preview)
        self.assertEqual(re.findall(r'name="file_id" value="(\d+)"', preview), ids)
        with patch.object(app, "start_worker") as start:
            self.page("/batch-start", dict(file_id=ids, pdf_model="writer"), 303)
            start.assert_called_once()
        with app.connect() as db:
            rows = db.execute("SELECT filename FROM interface_batch_items WHERE run_id IS NOT NULL ORDER BY position")
            self.assertEqual([r[0] for r in rows], names)
            self.assertEqual(db.execute("SELECT count(*) FROM interface_batches").fetchone()[0], 1)

    def test_bulk_pdf_page_selection(self):
        import pymupdf
        from registration import register
        self.create()
        source = self.base / 'large.pdf'
        with pymupdf.open() as pdf:
            for _ in range(1200):
                pdf.new_page()
            pdf.save(source)
        register(app.DB, source, 'pdf')
        page = self.page('/pdf-pages?file_id=1')
        self.assertIn('type="button" id="pdf-select-all"', page)
        self.assertIn('type="button" id="pdf-clear"', page)
        self.assertIn('0 of 1200 flagged pages selected', page)
        numbers = re.findall(r'name="page" value="(\d+)"', page)
        self.assertEqual(len(numbers), 1200)
        with patch.object(app, 'start_worker'), patch.object(app.shutil, 'which', return_value='tesseract'):
            self.page('/process-pdf', dict(file_id=1, page_action='contrast', page=numbers))
        with app.connect() as db:
            row = db.execute("SELECT settings_json FROM processing_runs WHERE job_type='pdf_reanalysis'").fetchone()
            self.assertEqual(json.loads(row[0])['pdf_pages'], list(range(1, 1201)))

    def test_selected_page_recovery(self):
        self.setup_scan()
        before = self.source.read_bytes()
        self.assertIn("Page 2", self.page("/pdf-pages?file_id=1"))
        with patch.object(app.pdf_fallback, "analyze_image", return_value="Sketch") as vision, \
             patch.object(app.pdf_fallback, "contrast_ocr", return_value="Faded title") as contrast, \
             patch.object(app.shutil, "which", return_value="tesseract"):
            for action in ("vision", "contrast"):
                self.page("/process-pdf", dict(file_id=1, page_action=action, page=2, pdf_vision="eyes"))
                for thread in list(app._workers):
                    thread.join(5)
            vision.assert_called_once()
            contrast.assert_called_once()
        with app.connect() as db:
            results = [r[0] for r in db.execute("SELECT response_text FROM analysis_outputs ORDER BY id")]
            self.assertEqual(len(results), 2)
            self.assertIn("Page 2\nSketch", results[0])
            self.assertIn("Page 2\nFaded title", results[1])
            self.assertFalse(db.execute("SELECT 1 FROM cards").fetchone())
        self.assertEqual(before, self.source.read_bytes())

    def test_pdf_quality(self):
        from pdf_pipeline import page_issue, pdf_highlights
        self.assertTrue(page_issue("Title"))
        self.assertTrue(page_issue("I ? a E . # " * 30))
        self.assertFalse(page_issue("An ordinary page of correspondence with several readable sentences and a complete heading."))
        inputs = [dict(pages=[1], text="An ordinary page of correspondence with several readable sentences and a complete heading."),
                  dict(pages=[2], text="Title")]
        with patch.object(app.pdf_generator, "ask", return_value="Result") as ask:
            self.assertIn("pages 2.", pdf_highlights(inputs))
            self.assertEqual(ask.call_args.args[1], "".join(s["text"] for s in inputs))

    def test_page_mode_scan(self):
        self.setup_scan()
        with patch.object(app.pdf_fallback, "analyze_image", side_effect=["Sketch", "Map"]), \
                patch.object(app.pdf_generator, "ask", return_value="Scan summary") as ask:
            self.page("/process-pdf",dict(file_id=1,pdf_model_single="text",pdf_fallback="vision",
                                         pdf_vision="eyes",document_mode="page"))
            for thread in list(app._workers):
                thread.join(5)
            self.assertIn("Page 2\nMap",ask.call_args.args[1])
            with app.connect() as db:
                self.assertEqual(app.checkpoints.history(db,1)[0]["sections"],2)
                self.assertEqual(db.execute("SELECT editable_card FROM cards").fetchone()[0],"Scan summary")

    def test_empty_pdf_hold_then_batch_vision(self):
        self.setup_scan()
        before = self.source.read_bytes()
        self.assertIn('Analyze as image', self.page('/?id=1'))
        self.assertIn('Retry OCR', self.page('/batch-preview', dict(file_id=1)))
        self.assertEqual(self.submit_scan('review'), 'held')
        self.assertIn('Review PDF processing options', self.page('/processing?tab=failed'))
        with app.connect() as db:
            db.execute("UPDATE ocr_jobs SET status='pending', last_error=NULL")
            db.execute("UPDATE processing_runs SET status='failed', error_text=? WHERE status='held'", (app.pdf_fallback.EMPTY,))
        self.assertIn('Previous OCR found no text', self.page('/?id=1'))
        with patch.object(app.pdf_fallback, 'analyze_image', return_value='Sketch') as vision:
            self.assertEqual(self.submit_scan('vision', True), 'completed')
            self.assertEqual(vision.call_count, 2)
            self.assertEqual(vision.call_args.args[1], 'eyes')
            with app.connect() as db:
                output = db.execute('SELECT model_id,response_text,prompt FROM analysis_outputs').fetchone()
                self.assertEqual(output[0], 'eyes')
                self.assertIn('Page 2', output[1])
                self.assertIn('rendered as images', output[2])
                db.execute("UPDATE cards SET editable_card='Keep this'")
            self.assertEqual(self.submit_scan('vision'), 'completed')
            self.assertEqual(self.submit_scan('vision', True, 'fresh'), 'completed')
        self.ocr.assert_called_once()
        self.assertEqual(self.source.read_bytes(), before)
        with app.connect() as db:
            self.assertEqual(db.execute('SELECT editable_card FROM cards').fetchone()[0], 'Keep this')
            self.assertEqual(db.execute('SELECT count(*) FROM analysis_outputs').fetchone()[0], 3)

    def test_limits_and_truncated_pdf_batch(self):
        self.setup_scan()
        values = dict(text='writer', vision='qwen2.5-vl-7b-instruct', whisper='speech',
                      interval=10, text_tokens=1200, vision_tokens=2800)
        self.assertIn('name="vision_tokens" min="64" max="32768" step="1" value="2048"',
                      self.page('/settings'))
        self.page('/settings/defaults', values)
        for invalid in ('-1', '63', '1.5', '32769', 'NaN'):
            self.page('/settings/defaults', dict(values, text_tokens=invalid), 409)
        self.assertEqual(app.processing_defaults()['text_tokens'], 1200)
        with patch.object(app.pdf_fallback, 'analyze_image', return_value='Original'):
            self.submit_scan('vision')
        calls = []
        def provider(req, **kwargs):
            calls.append(json.loads(req.data))
            reason = 'stop' if len(calls) == 1 else 'length'
            return io.BytesIO(json.dumps({'choices':[{'message':{'content':'Partial'},'finish_reason':reason}]}).encode())
        with patch('local_ai.open_request', provider):
            self.page('/batch-start', dict(file_id=1, pdf_model='writer', pdf_vision='eyes',
                                           pdf_fallback='vision', batch_mode='fresh'), 303)
            for worker in list(app._workers):
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertEqual([x['max_tokens'] for x in calls], [2800, 2800])
        with app.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM analysis_outputs').fetchone()[0], 1)
            self.assertIn('Original', db.execute('SELECT editable_card FROM cards').fetchone()[0])
            self.assertEqual(db.execute("SELECT status FROM interface_batches").fetchone()[0], "completed_with_errors")
        attention = self.page('/processing?tab=failed')
        self.assertIn('Response cut off', attention)
        self.assertIn('Adjust response limits', attention)
        self.assertIn('2,800', attention)
        self.page('/settings/defaults', dict(reset_defaults='1'))
        self.assertEqual(app.processing_defaults()['vision'], 'qwen2.5-vl-7b-instruct')

    def test_automatic_reasoning_off_across_all_sections(self):
        from registration import register
        self.setup_models()
        self.create()
        self.add_model("writer")
        src = self.base / "long.txt"
        src.write_text("Atlas sample. " * 3800)
        register(app.DB, src, "document")
        self.page("/settings/defaults", dict(text="auto", vision="auto", whisper="speech",
                  interval=10, token_mode="auto", reasoning="off", text_tokens=3000, vision_tokens=5000))
        calls = []
        def answer(request, timeout):
            data = json.loads(request.data)
            if request.full_url.endswith("/apply-template"):
                return io.BytesIO(json.dumps(dict(prompt=data["messages"][-1]["content"])).encode())
            if request.full_url.endswith("/tokenize"):
                return io.BytesIO(json.dumps(dict(tokens=[1]*len(data["content"]))).encode())
            calls.append(data)
            return io.BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"Summary."}}]}')
        with patch.multiple(app.managed_engine.engine, server=app.local_ai.active,
                            key="test", context=16384, thinking=True), patch.object(
                app.managed_engine.engine, "start", return_value="test"), patch.object(
                app.local_ai, "open_request", side_effect=answer):
            self.page("/process-document", dict(file_id=1, model="writer"), 303)
            for worker in list(app._workers):
                worker.join(5)
        # One token per character in this fixture. Four sections fit, then one synthesis.
        self.assertEqual(len(calls), 5)
        self.assertEqual("".join(call["messages"][-1]["content"].split("\n",1)[1]
                                 for call in calls[:-1]), src.read_text())
        self.assertEqual(calls[-1]["messages"][-1]["content"].count("Summary."),4)
        for data in calls:
            self.assertFalse(data["chat_template_kwargs"]["enable_thinking"])
            self.assertEqual(data["max_tokens"], 16384 - 512 - len(data["messages"][-1]["content"]))
        page = self.page("/processing?tab=completed")
        self.assertIn("Reasoning · Off", page)
        self.assertIn("Token limits · Automatic", page)
        self.assertIn("Last text request", page)

    def test_builtin_controls_persist_on_queue_restore(self):
        self.setup_models()
        self.create()
        self.add_model("writer")
        self.assertEqual(app.processing_defaults()["token_mode"], "auto")
        prefs = dict(text="auto", vision="auto", interval=10, whisper="voice",
                     token_mode="auto", reasoning="off", text_tokens=1200, vision_tokens=2300,
                     context_mode="manual", context_tokens=8192)
        self.page("/settings/defaults", prefs)
        self.assertIn('value="off" selected', self.page("/settings"))
        with app.connect() as db:
            rid = db.execute("INSERT INTO processing_runs(job_type,status) VALUES('document_interface','queued')").lastrowid
        with patch.object(app.PROCESSING_LOCK, "start"):
            first, restored = threading.Thread(), threading.Thread()
            app.start_worker(first, [rid])
            self.page("/settings/defaults", dict(prefs, token_mode="manual", reasoning="default", context_mode="auto"))
            app.start_worker(restored, [rid])
        self.assertEqual(restored.response_limits, first.response_limits)
        self.assertEqual(restored.response_limits["reasoning"], "off")
        self.assertEqual(restored.response_limits["token_mode"], "auto")
        self.assertEqual(restored.response_limits["context_mode"], "manual")
        self.assertEqual(restored.response_limits["context_tokens"], 8192)
        self.assertEqual(app.processing_defaults()["context_mode"], "auto")
        self.assertIn('name="context_tokens"', self.page("/settings"))
        self.assertEqual(app.processing_defaults()["token_mode"], "manual")
        self.assertEqual(app.processing_defaults()["text_tokens"], 1200)

    def test_queued_limits_survive_preferences_change(self):
        self.create()
        values = dict(text='writer', vision='eyes', whisper='speech', interval=10,
                      text_tokens=1500, vision_tokens=3500)
        self.page('/settings/defaults', values)
        with app.connect() as db:
            rid = db.execute("INSERT INTO processing_runs(job_type,status) VALUES('pdf_interface','queued')").lastrowid
        with patch.object(app.PROCESSING_LOCK, 'start'):
            one, two = threading.Thread(), threading.Thread()
            app.start_worker(one, [rid])
            self.page('/settings/defaults', dict(values, text_tokens=3000))
            app.start_worker(two, [rid])
            self.assertEqual(two.response_limits, dict(text_tokens=1500, vision_tokens=3500))
            self.assertEqual(one.response_limits, two.response_limits)

    def test_empty_pdf_retry_ocr(self):
        import pymupdf
        self.setup_scan()
        self.assertEqual(self.submit_scan('retry', True), 'held')
        self.assertEqual(self.ocr.call_count, 2)
        self.assertIn('--deskew', self.ocr.call_args.args[0])
        def retry(cmd, **kwargs):
            with pymupdf.open(self.source) as copy:
                copy[0].insert_text((50, 50), 'Recognized')
                copy.save(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0)
        self.ocr.side_effect = retry
        with patch.object(app.pdf_generator, 'ask', return_value='Summary'):
            self.assertEqual(self.submit_scan('retry'), 'completed')
        self.assertEqual(self.ocr.call_count, 3)
        self.assertFalse(Path(self.ocr.call_args.args[0][-1]).exists())
        with app.connect() as db:
            self.assertIn('Check pages 2', db.execute('SELECT editable_card FROM cards').fetchone()[0])

    def test_pending_ocr_retry_uses_new_folder(self):
        import pymupdf
        self.create()
        source = self.base / "scan.pdf"
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.save(source)
        old = self.base / "old"
        new = app.output_root() / "ocr"
        with patch("pdf_pipeline.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 1, stdout="unavailable")) as ocr:
            for folder in (old, new):
                with self.assertRaisesRegex(RuntimeError, "OCR failed"):
                    app.process_pdf(app.DB, source, ocr_dir=folder)
                self.assertEqual(Path(ocr.call_args.args[0][-1]).parent, folder)
        self.assertEqual(list(old.iterdir()), [])

    def test_interrupted_ocr_stays_one_item(self):
        import pymupdf
        self.create()
        source = self.base / "scan.pdf"
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.save(source)

        def fake_ocr(command, **kwargs):
            with pymupdf.open() as copy:
                copy.new_page().insert_text((72, 72), "Recognized text")
                copy.save(command[-1])
            return subprocess.CompletedProcess(command, 0)

        with patch("pdf_pipeline.subprocess.run", side_effect=fake_ocr) as ocr, patch.object(
                app.pdf_generator, "ask", return_value="SavedOCR") as model:
            with self.assertRaisesRegex(RuntimeError, "INJECTED"):
                app.process_pdf(app.DB, source, ocr_dir=self.base/"ocr", inject_failure="after_card")
            self.assertIn("Archive items (1)", self.page("/"))
            self.assertIn("Recently added (1)", self.page("/?recent=1"))
            self.assertIn("1 items ·", self.page("/settings"))
            self.assertIn("<h1>scan.pdf</h1>", self.page("/?id=2"))
            source = source.rename(self.base/"new name.pdf")
            self.page("/reconnect-original", self.verified_location(source), 303)
            app.process_pdf(app.DB, source, ocr_dir=app.output_root()/"ocr")
            self.assertFalse(app.output_root().exists())
            ocr.assert_called_once()
            model.assert_called_once()
        page = self.page("/?q=SavedOCR")
        self.assertIn("Archive items (1)", page)
        self.assertIn("<h1>new name.pdf</h1>", page)
        self.assertIn("Open OCR copy", page)

    def verified_location(self, target, choose=False, fid=1):
        request = dict(file_id=fid, choose=1) if choose else dict(file_id=fid, path=target)
        body = self.page('/verify-original', request)
        self.assertIn("Verified match", body)
        token = re.search(r'name="confirmation" value="([a-f0-9]+)"', body)[1]
        return dict(file_id=fid, path=target, confirmation=token)

    def test_locate_moved_original(self):
        self.make_ocr_pair()
        self.page("/create-workspace", dict(title="Research"),303)
        self.page("/add-to-workspaces", dict(file_id=1,workspace_id=1),303)
        self.page("/set-item-review-status", dict(file_id=1,review_status="reviewed"),303)
        old = self.base/"scan.pdf"
        new = old.rename(self.base/"new & improved.pdf")
        self.assertIn("Locate missing original", self.page("/?id=1"))
        self.assertIn("Verify this location", self.page("/inbox?folder="+str(self.base)))
        with patch.object(app.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, str(new)+"\n", "")):
            fields = self.verified_location(new, choose=True)
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM files WHERE id=1").fetchone()[0], str(old))
        self.page("/reconnect-original", fields, 303)
        page = self.page("/?q=improved&workspace=1&review=reviewed")
        self.assertIn("Archive items (1)",page)
        self.assertIn("new &amp; improved.pdf",page)
        self.assertIn("Open OCR copy",page)
        self.assertIn("OCRworking",page)
        self.assertNotIn("Locate missing original",page)
        self.assertIn("EditedResult",self.page("/saved-analysis?file_id=2&output_id=1"))
        with app.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT id,path,filename FROM files WHERE id=1").fetchone()),
                             (1,str(new),new.name))
        self.assertEqual(new.read_text(),"scan.pdf")
        self.assertFalse(old.exists())
        self.page("/reconnect-original", fields, 409)

    def test_reconnect_other_media(self):
        self.create()
        for fid, (media, suffix) in enumerate([("video","mp4"), ("audio","wav"),
                                               ("document","docx"), ("image","jpg")], 1):
            with self.subTest(media=media):
                old = self.base / f"old.{suffix}"
                old.write_bytes(media.encode())
                with app.connect() as db:
                    db.execute("""INSERT INTO files(id,path,filename,media_type,sha256,size_bytes,registered_utc)
                                  VALUES(?,?,?,?,?,?,?)""",
                               (fid,str(old),old.name,media,app.sha256(old),old.stat().st_size,app.now()))
                new = old.rename(self.base / f"new.{suffix}")
                fields = self.verified_location(new, fid=fid)
                self.page('/reconnect-original', fields, 303)
                self.assertIn(f"<h1>{new.name}</h1>",self.page(f"/?id={fid}"))

    def test_reconnect_rejects_conflicts(self):
        self.make_ocr_pair()
        old = self.base/"scan.pdf"
        new = old.rename(self.base/"moved.pdf")
        fields = self.verified_location(new)
        other = self.base/"other.pdf"
        other.write_bytes(new.read_bytes())
        self.page("/reconnect-original",dict(fields,path=other),409)
        self.page("/reconnect-original",dict(fields,confirmation="forged"),409)
        self.page("/verify-original",dict(file_id=1,path=self.base/"copy.pdf"),409)
        self.page("/verify-original",dict(file_id=2,path=new),409)
        self.page("/verify-original",dict(file_id=1,path=self.base),409)
        self.page("/verify-original",dict(file_id=1,path=old),409)
        old.write_bytes(new.read_bytes())
        self.page("/reconnect-original",fields,409)
        old.rename(self.base/"again.pdf")
        new.write_bytes(b"xxxx.pdf")
        self.assertIn("do not match",self.page("/verify-original",dict(file_id=1,path=new),409))
        self.page("/reconnect-original",fields,409)
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM files WHERE id=1").fetchone()[0],str(old))

    def test_reconnect_blocks_busy_item_and_cancel(self):
        self.make_ocr_pair()
        old = self.base/"scan.pdf"
        new = old.rename(self.base/"new.pdf")
        with patch.object(app.subprocess, "run", return_value=subprocess.CompletedProcess([],1,"","-128")):
            self.page("/verify-original",dict(file_id=1,choose=1),303)
        fields = self.verified_location(new)
        with app.connect() as db:
            db.execute("INSERT INTO processing_runs(file_id,job_type,status) VALUES(1,'pdf_interface','queued')")
        self.assertIn("queued or running",self.page("/reconnect-original",fields,409))
        with app.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM files WHERE id=1").fetchone()[0],str(old))

    def test_ocr_workspace_and_review(self):
        self.make_ocr_pair()
        self.page('/create-workspace', dict(title='Collection'), 303)
        with app.connect() as db:
            db.execute("INSERT INTO workspace_files(workspace_id,file_id,added_utc) VALUES(1,2,'now')")
            db.execute("INSERT INTO archive_item_reviews VALUES(2,'reviewed','now')")
        self.assertIn('Archive items (1)',self.page('/?workspace=1&review=reviewed&q=Collection'))
        self.page('/add-to-workspaces',dict(file_id=1,workspace_id=1),303)
        with app.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM workspace_files').fetchone()[0],1)
            db.execute("INSERT INTO workspace_files(workspace_id,file_id,added_utc) VALUES(1,1,'now')")
        self.page('/set-item-review-status',dict(file_id=2,review_status='needs_further_review'),303)
        self.assertIn('Archive items (1)',self.page('/?review=needs_further_review'))
        self.assertIn('Archive items (0)',self.page('/?review=reviewed'))
        self.assertIn('1 item(s)',self.page('/workspaces'))
        page = self.page('/workspace?id=1')
        self.assertIn('scan.pdf', page)
        self.assertNotIn('copy.pdf',page)
        self.assertIn('Needs further review',page)
        self.assertIn('scan.pdf',self.page('/batch-preview',dict(file_id=2)))
        with app.connect() as db:
            self.assertEqual(app.archive_items.original_ids(db, [2, 1, 2]), [1])

    def test_switch_backup_inbox_and_stale_tab(self):
        self.create()
        old = app.DB
        self.page('/settings/inbox', dict(folder=self.base), 303)
        self.page('/create-workspace', dict(title='Archive A'), 303)
        self.assertIn('Backup verified', self.page('/settings/backup', dict(folder=self.folder/'Backups')))
        backup, = (self.folder/'Backups').glob('*.db')
        token = app.SESSION.token
        self.create('Second')
        self.assertNotEqual(app.TEST_INBOX, self.base)
        self.page('/create-workspace', dict(title='Old tab', archive_token=token), 409)
        self.assertNotIn('Old tab', self.page('/workspaces'))
        self.page('/settings/open', dict(path=backup), 303)
        self.assertIn('Archive A', self.page('/workspaces'))
        self.page('/settings/open', dict(path=old), 303)
        self.assertEqual(app.TEST_INBOX, self.base)
        self.assertIn('Second.db', self.page('/settings'))

    def test_blocked_switches(self):
        self.create()
        other = self.base/'unrelated.db'
        other.write_text('invalid')
        self.page('/settings/open', dict(path=other), 409)
        self.assertEqual(other.read_text(), 'invalid')
        with app.request_slot():
            self.page('/settings/create', dict(folder=self.folder, name='Race'), 409)
        with app.connect() as db:
            db.execute("INSERT INTO processing_runs(job_type,status) VALUES('video_interface','queued')")
        self.page('/settings/create', dict(folder=self.folder, name='Blocked'), 409)
        self.assertIn('Wait for all', self.page('/settings'))
        self.assertEqual(list(self.folder.iterdir()), [app.DB])


if __name__ == '__main__':
    unittest.main()
