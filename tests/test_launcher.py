"""Launcher lifecycle checks using a temporary home and ephemeral loopback port."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
import launcher
import server


class LauncherTests(unittest.TestCase):
    def test_conflict_leaves_other_server_and_archive_alone(self):
        with socket.socket() as listener, patch.object(server, 'prepare_session') as prepare:
            listener.bind((server.HOST, 0))
            listener.listen()
            events = []
            launcher.serve([], events.append, listener.getsockname()[1])
            self.assertEqual(events, ['CONFLICT'])
            prepare.assert_not_called()
            with socket.create_connection(listener.getsockname(), timeout=2):
                pass

    def test_ready_and_stop(self):
        with tempfile.TemporaryDirectory() as home:
            script = """import runpy, server
server.PORT = 0
runpy.run_path('launcher.py', run_name='__main__')
"""
            env = dict(os.environ, HOME=home, FART_DATABASE='')
            env.pop('FART_PAUSED_BATCH', None)
            result = subprocess.run([sys.executable, '-B', '-c', script], env=env, cwd=APP,
                                    input="QUIT\n", timeout=25, check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "READY")
            self.assertIn('GET /settings HTTP/1.1" 200', result.stderr)
            self.assertFalse((Path(home) / 'AI Research Archive').exists())

    def test_quit_guards(self):
        gate = server.ProcessingGate()
        workers = set()
        with patch.multiple(server, PROCESSING_LOCK=gate, _workers=workers,
                            _requests=0, _stopping=False):
            with server.request_slot():
                self.assertEqual(launcher.request_stop(), 'REQUEST')
            with gate:
                gate.pause()
                self.assertEqual(launcher.request_stop(), 'WORKING')
            workers.add(threading.current_thread())
            self.assertEqual(launcher.request_stop(), 'WORKING')
            workers.clear()

            def queued():
                with gate:
                    pass
            worker = threading.Thread(target=queued)
            workers.add(worker)
            gate.start(worker, [1])
            try:
                self.assertEqual(launcher.request_stop(), 'STOP')
                with server.request_slot() as allowed:
                    self.assertFalse(allowed)
            finally:
                gate.resume()
                worker.join(2)
