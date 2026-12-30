"""Offline tests for the independent installer inputs and notice index."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import reconstruct
from build_installer import stage_pillow


class ReconstructionTests(unittest.TestCase):
    def test_pillow_omits_only_avif_and_preserves_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            target = Path(tmp) / "output"
            (source / "PIL/.dylibs").mkdir(parents=True)
            record = Path("pillow-13.0.0.dist-info/RECORD")
            (source / record.parent).mkdir()
            excluded = ["AvifImagePlugin.py", "_avif.pyi", "_avif.cpython-313-darwin.so",
                        ".dylibs/libavif.16.4.2.dylib"]
            kept = ["Image.py", "WebPImagePlugin.py", ".dylibs/libwebp.7.dylib"]
            for name in excluded + kept:
                (source / "PIL" / name).write_text(name)
            rows = [f"PIL/{name},," for name in excluded + kept]
            (source / record).write_text("\n".join(rows))
            stage_pillow(source, target)
            self.assertEqual((source / record).read_text().splitlines(), rows)
            self.assertEqual((target / record).read_text().splitlines(), rows[len(excluded):])
            for name in excluded + kept:
                self.assertTrue((source / "PIL" / name).exists())
                self.assertEqual((target / "PIL" / name).exists(), name in kept)

    def test_conda_inputs_are_explicit(self):
        locks = ROOT / "app/locks"
        for name in ("media-intel", "media-arm64", "sdk-intel", "sdk-arm64", "tools"):
            header, *urls = (locks / (name + ".lock")).read_text().splitlines()
            self.assertEqual(header, "@EXPLICIT")
            self.assertTrue(urls)
            self.assertEqual(len(urls), len(set(urls)))
            for url in urls:
                self.assertRegex(url, r"^https://conda\.anaconda\.org/conda-forge/(osx-arm64|osx-64|noarch)/[^/]+#[a-f0-9]{64}$")
                if name.startswith("media"):
                    self.assertNotRegex(url, r"/(ffmpeg|openh264)-")

    def test_notices_are_local_and_escaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            with self.assertRaisesRegex(ValueError, "No bundled"):
                reconstruct.write_notices(root)
            for name in ("Packages", "Speech"):
                (root / name).mkdir()
                (root / name / "LICENSE").write_text("<script>example</script>")
            reconstruct.write_notices(root)
            page = (root / "docs/Third-party-notices.html").read_text()
            self.assertNotIn("<script>", page)
            self.assertEqual(page.count("&lt;script&gt;"), 1)
            for name in ("Packages", "Speech"):
                self.assertIn(name + "/LICENSE", page)

    def test_stale_bundled_media_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            resources = Path(tmp) / "Resources"
            resources.mkdir()
            for name in ("ffmpeg", "ffprobe", "libavcodec.63.dylib", "libavformat.dylib",
                         "libswresample.6.dylib", "libavutil.61.dylib", "_avif.cpython-313-darwin.so",
                         "libavif.16.dylib", "libaom.3.dylib", "libdav1d.7.dylib"):
                path = resources / name
                path.touch()
                with self.assertRaisesRegex(ValueError, "Unexpected bundled"):
                    reconstruct.verify_media(resources, ocr=False)
                path.unlink()
            reconstruct.verify_media(resources, ocr=False)
