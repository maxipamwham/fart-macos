"""Context planning without allocating models or changing machine state."""
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/backend"))
import context_window as cw
import managed_engine
import local_ai


class WindowTest(unittest.TestCase):
    def test_metadata_and_projector(self):
        with tempfile.TemporaryDirectory() as root:
            path, vision = Path(root)/"m.gguf", Path(root)/"mmproj.gguf"
            data = bytearray(b"GGUF")
            for key, number in [("context_length", 32768), ("block_count", 28),
                                ("embedding_length", 3584), ("attention.head_count", 28),
                                ("attention.head_count_kv", 4)]:
                field = ("qwen2vl." + key).encode()
                data.extend(struct.pack("<Q", len(field)) + field + struct.pack("<II",4,number))
            path.write_bytes(data)
            vision.write_bytes(b"test")
            self.assertEqual(cw.profile(path, vision, b"qwen2vl"),
                             cw.Profile(32768, 57344, len(data)+4, True))

    def test_model_memory_and_missing_information(self):
        info = cw.Profile(128000, 131072, 5*cw.GIB, False)
        self.assertEqual(cw.plan(info, (64*cw.GIB, 40*cw.GIB))[0], cw.AUTO_MAX)
        small = cw.plan(info, (24*cw.GIB, 10*cw.GIB))[0]
        self.assertLess(small, cw.AUTO_MAX)
        self.assertLess(cw.plan(cw.Profile(128000,131072,5*cw.GIB,True),
                                (24*cw.GIB,10*cw.GIB))[0], small)
        self.assertEqual(cw.plan(info, None)[0], 16384)
        self.assertEqual(cw.plan(cw.Profile(8192,0,0,False),None)[0],8192)
        with self.assertRaisesRegex(ValueError, "Too little"):
            cw.plan(info, (8*cw.GIB,4*cw.GIB))

    def test_manual_limits(self):
        info = cw.Profile(32768, 131072, 5*cw.GIB, False)
        self.assertEqual(cw.plan(info, None, 8192)[0], 8192)
        for n in (0, 4097, -4096, "nan", 999999):
            with self.assertRaises(ValueError):
                cw.preferences(dict(context_mode="manual",context_tokens=n))
        with self.assertRaisesRegex(ValueError, "model limit"):
            cw.plan(info, None, 65536)
        with self.assertRaisesRegex(ValueError, "budget"):
            cw.plan(info, (24*cw.GIB, 10*cw.GIB), 32768)

    def test_reload_only_when_setting_changes_and_read_real_slot(self):
        with tempfile.TemporaryDirectory() as root:
            m = Path(root)/"m.gguf"
            m.write_bytes(b"GGUF")
            server = local_ai.Connection("builtin", 18080, str(m))
            engine = managed_engine.Engine()
            proc = Mock()
            proc.poll.return_value = None
            def opener(request,timeout):
                obj = (dict(data=[dict(id="m")]) if request.full_url.endswith("/models")
                       else dict(default_generation_settings=dict(n_ctx=8192)))
                return io.BytesIO(json.dumps(obj).encode())
            with patch.object(managed_engine, "BINARY", m), patch.object(cw,"memory",return_value=None), \
                    patch("managed_engine.socket.socket"), patch("managed_engine.subprocess.Popen",return_value=proc) as start:
                engine.start(server,opener)
                self.assertEqual(engine.context,8192)
                engine.start(server,opener)
                self.assertEqual(start.call_count,1)
                engine.start(server,opener,window=8192)
                self.assertEqual(start.call_count,2)
                args=start.call_args.args[0]
                self.assertEqual(args[args.index("-c")+1],"8192")
                engine.stop()

    def test_recheck_memory_after_engine_shutdown(self):
        info = cw.Profile(32768, 131072, 5*cw.GIB, False)
        samples = [(24*cw.GIB, 4*cw.GIB), (24*cw.GIB, 16*cw.GIB)]
        with patch.object(cw, "memory", side_effect=samples) as probe, patch("context_window.time.sleep"):
            self.assertEqual(cw.choose(info, 8192, True)[0], 8192)
            self.assertEqual(probe.call_count, 2)

    def test_first_load_retries_only_memory_shortages(self):
        info = cw.Profile(32768, 131072, 5*cw.GIB, False)
        low, high = (24*cw.GIB, 4*cw.GIB), (24*cw.GIB, 16*cw.GIB)
        with patch.object(cw, "memory", side_effect=[low, high, low, low, high]) as sample, \
             patch.object(cw.time, "sleep") as sleep, \
             patch.object(cw.threading.current_thread(), "report_load", create=True) as report:
            self.assertGreaterEqual(cw.choose(info, 0, False)[0], 4096)
            with self.assertRaisesRegex(cw.MemoryShortage, "response limit"):
                cw.choose(info, 0, False)
            self.assertEqual(report.call_args.args[0]["available"], low[1])
            self.assertEqual(report.call_args.args[0]["attempt"], 2)
            with self.assertRaisesRegex(ValueError, "Model context limit"):
                cw.choose(cw.Profile(2048, 131072, 1, False), 0, False)
            self.assertEqual(sample.call_count, 5)
            self.assertEqual(sleep.call_count, 2)

    def test_memory_reads_page_size_and_ignores_swap(self):
        stats = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                 "Pages free: 300.\nPages inactive: 100.\nPages speculative: 5.\nSwapouts: 480.")
        with patch("context_window.subprocess.check_output", side_effect=[str(24*cw.GIB), stats]):
            self.assertEqual(cw.memory(),(24*cw.GIB,405*16384))
        with patch("context_window.subprocess.check_output", side_effect=OSError):
            self.assertIsNone(cw.memory())
