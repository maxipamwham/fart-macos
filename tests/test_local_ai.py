"""Exercise local server discovery and inference without loading a model."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/backend"))
import local_ai
import generate_long_index
import video_live_workers
import image_processing
from PIL import Image
import io


class ProviderTest(unittest.TestCase):
    def setUp(self):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def send_json(self, value):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

            def do_GET(self):
                seen.append(self.path)
                if self.path == '/api/v1/models':
                    self.send_json(dict(models=[dict(type='embedding'), dict(type='llm', key='eyes',
                                        capabilities=dict(vision=True), loaded_instances=[1])]))
                else:
                    self.send_json(dict(data=[dict(id='eyes')]))

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, payload))
                if payload["model"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                    self.end_headers()
                else:
                    self.send_json(dict(choices=[dict(message=dict(content="Done"), finish_reason="stop")]))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.port = server.server_port
        self.addCleanup(setattr, local_ai, "active", local_ai.active)

    def test_model_discovery_and_requests(self):
        for provider in ("lmstudio", "llamacpp", "ollama", "custom"):
            local_ai.active = local_ai.Connection(provider, self.port)
            native = provider == 'lmstudio'
            self.assertEqual(local_ai.models(), [dict(id='eyes', vision=True if native else None,
                                                       loaded=True if native else None)])
            self.assertEqual(self.seen[-1], '/api/v1/models' if native else '/v1/models')
            self.assertEqual(generate_long_index.ask("summary", "input", model="eyes"), "Done")
            self.assertEqual(video_live_workers.ask("summary", "input", model="eyes"), "Done")
            with io.BytesIO() as image:
                Image.new('RGB', (4,4)).save(image, "PNG")
                self.assertEqual(image_processing.analyze_image(image, "eyes"), "Done")
            for path, payload in self.seen[-3:]:
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(payload['model'], 'eyes')

    def test_local_only(self):
        for address in ('https://example.org', 'http://localhost:80@other', 'http://localhost:1234/evil'):
            with self.assertRaises(ValueError):
                local_ai.completion_url(address)
        local_ai.active = local_ai.Connection("ollama", self.port)
        with self.assertRaises(ValueError):
            generate_long_index.ask("summary", "input", model="test:cloud")
        self.assertFalse(self.seen)
        with self.assertRaisesRegex(ValueError, "redirected"):
            generate_long_index.ask("summary", "input", model="redirect")
        self.assertEqual(len(self.seen), 1)

    def test_builtin_rejects_wrong_model_and_missing_projector(self):
        local_ai.active = local_ai.Connection("builtin", self.port, "/models/local.gguf")
        with patch.object(local_ai.managed_engine.engine, "start") as start:
            with self.assertRaisesRegex(ValueError, "loaded GGUF"):
                generate_long_index.ask("summary", "input", model="other")
            with self.assertRaisesRegex(ValueError, "projector"):
                local_ai.authorize(None, "local", "vision")
            start.assert_not_called()
        self.assertFalse(self.seen)


class DownloadTest(unittest.TestCase):
    def setUp(self):
        import hashlib
        import tempfile
        import model_download
        self.d = model_download
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Models" / "test"
        files = tuple((name, 4, hashlib.sha256(b'GGUF').hexdigest())
                      for name in ('model.gguf', 'projector.gguf'))
        change = patch.multiple(model_download, ROOT=self.root, EXISTING=self.root.parent / "absent",
                                FILES=files, TOTAL=8)
        change.start()
        self.addCleanup(change.stop)

    @staticmethod
    def response(contents):
        stream = io.BytesIO(contents)
        stream.geturl = lambda: 'https://huggingface.co/fixture'
        return stream

    def test_verification_and_reuse(self):
        with patch("urllib.request.urlopen", side_effect=[self.response(b'GGUF'), self.response(b'GGUF')]) as fetch:
            transfer = self.d.Transfer()
            transfer.run()
            self.assertEqual(transfer.status, 'complete')
            self.assertEqual(transfer.done, 8)
            self.assertEqual(self.d.available_pair(), (self.root/'model.gguf', self.root/'projector.gguf'))
            retry = self.d.Transfer()
            retry.run()
            self.assertEqual(retry.status, 'failed')
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(all(c.args[0].startswith(self.d.REPO + '/resolve/' + self.d.REVISION)
                                for c in fetch.call_args_list))

    def test_checksum_failure_and_cancel_leave_no_partial_files(self):
        with patch("urllib.request.urlopen", side_effect=[self.response(b'GGUF'), self.response(b'BAD!')]):
            transfer = self.d.Transfer()
            transfer.run()
            self.assertEqual(transfer.status, 'failed')
            self.assertEqual(list(self.root.parent.iterdir()), [])
            retry = self.d.Transfer()
            retry.cancel.set()
            retry.run()
            self.assertEqual(retry.status, 'cancelled')
            self.assertEqual(list(self.root.parent.iterdir()), [])

    def test_text_package_and_protected_removal(self):
        from dataclasses import replace
        import model_manager
        catalog = self.d.catalog()
        item = replace(catalog['text'], files=self.d.FILES[:1])
        catalog['text'] = item
        with patch.object(self.d, 'catalog', return_value=catalog), patch(
                'urllib.request.urlopen', return_value=self.response(b'GGUF')), patch.object(
                model_manager.settings, 'read_preferences', return_value={}) as prefs, patch.object(
                model_manager.subprocess, 'run') as trash:
            transfer = self.d.Transfer('text')
            transfer.run()
            self.assertEqual(transfer.status, 'complete')
            self.assertTrue(item.installed())
            prefs.return_value = {'local_ai': {'other.db': {'model': str(item.paths[0])}}}
            with self.assertRaises(ValueError):
                model_manager.trash('text')
            prefs.return_value = {}
            extra = item.root/'notes.txt'
            extra.write_text('keep')
            with self.assertRaises(ValueError):
                model_manager.trash('text')
            extra.unlink()
            item.paths[0].write_bytes(b'BAD!')
            with self.assertRaises(ValueError):
                model_manager.trash('text')
            trash.assert_not_called()
            item.paths[0].write_bytes(b'GGUF')
            model_manager.trash('text')
            trash.assert_called_once()
            self.assertEqual(trash.call_args.args[0][-1], str(item.root))
