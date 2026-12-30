"""Offline checks for the Hub browser and verified installs."""
import hashlib
import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/backend"))
import hf_models as hub
import model_download as downloads
import model_manager


class BrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = "test/Archive-GGUF"
        self.revision = "a" * 40
        self.data = {"repo":[self.repo], "revision":[self.revision], "choice":["tiny.gguf|mmproj.gguf"]}
        self.files = [("tiny.gguf", b"GGUFmodel"), ("mmproj.gguf", b"GGUFvision")]
        self.metadata = dict(id=self.repo, sha=self.revision, downloads=123, description="<unsafe>",
                             cardData=dict(license="apache-2.0"),
                             siblings=[dict(rfilename=n, lfs=dict(size=len(b), sha256=hashlib.sha256(b).hexdigest()))
                                       for n,b in self.files])
        self.addCleanup(hub.search.cache_clear)
        hub.search.cache_clear()
        for change in (patch.multiple(downloads, ROOT=root/"Models"/"test", EXISTING=root/"external"/"test"/"test"),
                       patch.object(hub, "memory", return_value=24*hub.GIB),
                       patch.object(hub, "get_json", side_effect=self.response) ):
            change.start()
            self.addCleanup(change.stop)

    def response(self, path):
        return [dict(id=self.repo)] if path.startswith("?") else self.metadata

    def test_draft_hidden_and_rejected_even_from_old_listing(self):
        name = "dspark-Inkling-2-Mini-Q8_0.gguf"
        self.metadata["siblings"].append(dict(self.metadata["siblings"][0], rfilename=name))
        html = hub.render({"search": ["1"]}, False)
        self.assertNotIn(name, html)
        self.assertIn("tiny.gguf|mmproj.gguf", html)
        self.data["choice"] = [name + "|mmproj.gguf"]
        with self.assertRaisesRegex(ValueError, "Draft model only"):
            hub.resolve(self.data)

    def test_mtp_sidecars_hidden_and_stale_requests_blocked(self):
        head = "mtp-Qwen4-35B-A3B-Uncensored-BF16.gguf"
        full = "Qwen4-with-MTP-Q4.gguf"
        for name in (head, "MTP_model-Q8.gguf", full):
            self.metadata["siblings"].append(dict(self.metadata["siblings"][0], rfilename=name))
        for fit in ("0", "1"):
            page = hub.render({"search":["1"],"fits":[fit]},False)
            self.assertNotIn(head,page)
            self.assertNotIn("MTP_model-Q8.gguf",page)
            self.assertIn(full,page)
        with self.assertRaisesRegex(ValueError,"MTP prediction head only"):
            hub.resolve(dict(self.data,choice=[head+"|mmproj.gguf"]))

    def test_mtp_structure_without_filename_and_integrated_head(self):
        def string(raw):
            return struct.pack("<Q",len(raw))+raw
        def model(blocks):
            header = struct.pack("<4sIQQ",b"GGUF",3,len(blocks),4)
            header += string(b"general.architecture")+struct.pack("<I",8)+string(b"qwen4exp")
            header += string(b"tokenizer.ggml.tokens")+struct.pack("<IIQ",9,8,1)+string(b"blk.0.fake")
            for key,value in [(b"block_count",3),(b"nextn_predict_layers",1)]:
                header += string(b"qwen4exp."+key)+struct.pack("<II",4,value)
            for block in blocks:
                kind = "nextn.hnorm" if block==2 else "attn_norm"
                header += string(f"blk.{block}.{kind}.weight".encode())+struct.pack("<IQIQ",1,1,0,0)
            return header
        path = downloads.ROOT.parent.parent / "neutral.gguf"
        path.write_bytes(model([2]))
        entry = model_manager.Entry(path,None,path.stat().st_size)
        self.assertIn("MTP prediction head only",entry.unavailable)
        self.assertNotIn("Verify and test",model_manager.installed_card(entry,False))
        self.assertFalse(model_manager.Catalog([entry]).eligible("text"))
        engine = model_manager.managed_engine
        with self.assertRaisesRegex(ValueError,"MTP prediction head only"):
            engine.checked_file(path)
        server = model_manager.local_ai.Connection("builtin",18080,str(path))
        with patch.object(engine,"BINARY",path), patch.object(engine.subprocess,"Popen") as launch:
            with self.assertRaisesRegex(ValueError,"MTP prediction head only"):
                engine.Engine().start(server,model_manager.local_ai.open_request)
            launch.assert_not_called()
        path.write_bytes(model([0,2]))
        self.assertIn("Missing main model layers",entry.unavailable)
        path.write_bytes(model([0,1,2]))
        self.assertFalse(entry.unavailable)
        self.assertEqual(engine.checked_file(path),str(path.resolve()))
        renamed = path.rename(path.with_name("mtp-integrated.gguf"))
        self.assertEqual(engine.checked_file(renamed),str(renamed.resolve()))

    def test_renamed_draft_and_projector_roles(self):
        def gguf(arch):
            return (b"GGUF" + struct.pack("<IQQ", 3, 0, 1) +
                    struct.pack("<Q20sIQ", 20, b"general.architecture", 8, len(arch)) + arch)
        model = downloads.ROOT.parent.parent / "renamed.gguf"
        projector = model.with_name("vision.gguf")
        projector.write_bytes(gguf(b"clip"))
        model.write_bytes(gguf(b"dflash"))
        entry = model_manager.Entry(model, projector, 100)
        check = model_manager.managed_engine.checked_file
        with self.assertRaisesRegex(ValueError, "Draft model only"):
            check(model)
        with patch.object(model_manager, "inventory", return_value=[entry]):
            self.assertIn("Draft model only", model_manager.installed_card(entry, False))
            self.assertIn("Draft model only", model_manager.choices()[0]["unavailable"])
        with self.assertRaisesRegex(ValueError, "Vision projector only"):
            check(projector)
        self.assertEqual(check(projector, projector=True), str(projector.resolve()))
        model.write_bytes(gguf(b"qwen2vl"))
        self.assertFalse(entry.unavailable)
        with self.assertRaisesRegex(ValueError, "Expected a vision projector"):
            check(model, projector=True)

    def test_impossible_disabled_when_filter_unchecked(self):
        self.assertIn('name="fits" value="1" checked', hub.render({}, False))
        self.metadata["siblings"][0]["lfs"]["size"] = 16*hub.GIB
        self.assertTrue(hub.possible(16*hub.GIB, False, 24*hub.GIB))
        self.assertTrue(hub.possible(16*hub.GIB, True, None))
        self.assertNotIn("tiny.gguf",hub.render({"search":["1"],"fits":["1"]},False))
        page=hub.render({"search":["1"],"fits":["0"]},False)
        self.assertIn("exceeds this Mac’s memory budget",page)
        self.assertIn('value="tiny.gguf|mmproj.gguf" required disabled',page)
        with self.assertRaisesRegex(ValueError,"minimum context"):
            hub.resolve(self.data)

    def test_same_listing_scales_with_installed_memory(self):
        self.metadata["siblings"][0]["lfs"]["size"] = 28*hub.GIB
        self.metadata["siblings"][1]["lfs"]["size"] = 2*hub.GIB
        args = {"search":["1"], "fits":["1"]}
        for gib in (24, 64, 32, 128):
            with self.subTest(gib=gib), patch.object(hub,"memory",return_value=gib*hub.GIB):
                page = hub.render(args,False)
                self.assertIn(f"{gib} GiB installed",page)
                if gib >= 64:
                    self.assertIn("tiny.gguf|mmproj.gguf",page)
                    self.assertIn("Fits memory estimate",page)
                    self.assertIsNotNone(hub.resolve(dict(self.data,fits=["1"])))
                else:
                    self.assertNotIn("tiny.gguf|mmproj.gguf",page)
                    with self.assertRaisesRegex(ValueError,"minimum context"):
                        hub.resolve(dict(self.data,fits=["0"]))

    def test_task_filter_rechecked_on_download(self):
        self.assertIn("tiny.gguf",hub.render({"search":["1"]},False))
        self.metadata["pipeline_tag"]="feature-extraction"
        self.assertFalse(hub.detail(self.repo)[1])
        with self.assertRaisesRegex(ValueError,"available main model"):
            hub.resolve(self.data)
        self.metadata["pipeline_tag"]="image-text-to-text"
        self.assertTrue(hub.detail(self.repo)[1])

    def test_estimated_fit_first_on_page(self):
        rev,weights,projectors,*rest=hub.detail(self.repo)
        large=[("large.gguf",13*hub.GIB,weights[0][2])]
        results=[("test/popular",(rev,large,projectors,*rest)),(self.repo,(rev,weights,projectors,*rest))]
        with patch.object(hub,"search",return_value=(results,False)):
            page=hub.render({"search":["1"],"fits":["0"]},False)
            self.assertLess(page.index("tiny.gguf"),page.index("large.gguf"))

    def test_filters(self):
        self.assertIn("Fits my Mac", hub.render({}, False))
        hub.get_json.assert_not_called()
        self.metadata["siblings"][0]["lfs"]["size"] = 12*hub.GIB
        self.metadata["siblings"][1]["lfs"]["size"] = hub.GIB
        args = {"search":["1"], "q":['Qwen & "'], "kind":["vision"]}
        html = hub.render(args, False)
        self.assertIn("Borderline", html)
        self.assertIn("&lt;unsafe&gt;", html)
        self.assertIn("Qwen &amp; &quot;", html)
        self.assertIn("tiny.gguf|mmproj.gguf", html)
        for filt in (dict(kind=["text"]), dict(size=["10"])):
            self.assertNotIn("tiny.gguf", hub.render(dict(args, **filt), False))
        self.assertTrue(hub.fits(12*hub.GIB,24*hub.GIB))
        self.assertFalse(hub.fits(13*hub.GIB,24*hub.GIB))
        self.assertFalse(hub.fits(1,None))
        page = hub.render(dict(args, fits=["1"]), False)
        self.assertIn("Borderline",page)
        self.assertIn('value="tiny.gguf|mmproj.gguf" required>',page)
        self.assertIsNotNone(hub.resolve(dict(self.data, fits=["1"])))

    def test_reject_untrusted_or_changed_selection(self):
        for changes in (dict(repo=["../outside"]),dict(repo=["https://other.com/x"]),
                        dict(revision=["b"*40]),dict(choice=["tiny.gguf|"]),dict(choice=["../abc.gguf|mmproj.gguf"])):
            with self.assertRaises(ValueError):
                hub.resolve(dict(self.data,**changes))
        self.metadata["siblings"][0]["rfilename"] = "model-00001-of-00002.gguf"
        self.assertFalse(hub.detail(self.repo)[1])
        self.metadata["gated"] = True
        with self.assertRaises(ValueError):
            hub.detail(self.repo)

    def test_install_reload_and_trash(self):
        job = hub.resolve(self.data)
        responses = []
        for _, data in self.files:
            f = io.BytesIO(data)
            f.geturl = lambda: "https://huggingface.co/file"
            responses.append(f)
        with patch("urllib.request.urlopen", side_effect=responses):
            job.run()
        self.assertEqual(job.status, "complete", job.error)
        self.assertEqual(dict(hub.installed())[job.key], job.package)
        with patch.object(model_manager.settings, "read_preferences", return_value={}), patch.object(
                model_manager.subprocess, "run") as finder:
            entry, = model_manager.inventory()
            self.assertEqual(entry.projector.name, "mmproj.gguf")
            self.assertEqual(entry.managed, job.key)
            saved = entry.projector.read_bytes()
            entry.projector.unlink()
            self.assertFalse(dict(hub.installed()))
            broken, = model_manager.choices()
            self.assertIn("Missing projector", broken["unavailable"])
            entry.projector.write_bytes(saved)
            model_manager.trash(job.key)
            finder.assert_called_once()
            (job.package.root / "model.json").write_text("[]")
            self.assertFalse(dict(hub.installed()))
            with self.assertRaises(ValueError):
                model_manager.trash(job.key)

    def test_text_only_and_network_failure(self):
        self.metadata["siblings"].pop()
        job = hub.resolve(dict(self.data, choice=["tiny.gguf|"]))
        self.assertEqual(len(job.package.files), 1)
        with patch.object(hub,"get_json",side_effect=OSError):
            self.assertIn("unavailable",hub.render({"search":["1"]},False))
