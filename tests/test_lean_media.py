"""Exercise the packaging filter without requiring macOS binaries."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import lean_media
from build_installer import stage_media


class LeanMediaTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.source = self.root / "input runtime"
        self.lib = self.source / "lib"
        self.lib.mkdir(parents=True)
        (self.source / "bin").mkdir()
        for name in ("ffmpeg", "ffprobe", "python3.13", "tesseract"):
            (self.source / "bin" / name).touch()
        for name in ("video.1", "codec", "libopenvino_plugin", "ocr", "unused"):
            (self.lib / (name + ".dylib")).touch()
        (self.lib / "video.dylib").symlink_to("video.1.dylib")

    def test_staging(self):
        deps = {"ffmpeg": "@rpath/video.dylib", "video.1.dylib": "@loader_path/codec.dylib",
                "codec.dylib": "@rpath/video.dylib", "ffprobe": "/usr/lib/libSystem.B.dylib",
                "extension.so": "@rpath/ocr.dylib"}
        for folder in ("lib/python3.13", "share/tessdata", "share/licenses"):
            (self.source / folder).mkdir(parents=True)
        (self.lib / "python3.13/extension.so").touch()
        with patch.object(lean_media, "imports", lambda paths: ((p, deps[p.name]) for p in paths if p.name in deps)):
            for ocr in (False, True):
                out = self.root / str(ocr)
                stage_media(self.source, out, ocr=ocr, lean=True)
                for filename in ("bin/ffmpeg", "bin/ffprobe", "lib/video.dylib",
                                 "lib/codec.dylib", "lib/libopenvino_plugin.dylib"):
                    self.assertFalse((out / filename).exists())
                self.assertEqual((out / "lib/ocr.dylib").exists(), ocr)
                self.assertFalse((out / "lib/unused.dylib").exists())
        self.assertTrue((self.lib / "unused.dylib").exists())

    def test_unresolved_import_stops_staging(self):
        with patch.object(lean_media, "imports", return_value=[(self.source / "bin/tesseract", "@rpath/missing.dylib")]):
            with self.assertRaises(FileNotFoundError):
                lean_media.select_libraries(self.source, ocr=True)

    def test_external_alias_rejected(self):
        (self.root / "outside").touch()
        (self.lib / "escape.dylib").symlink_to("../../outside")
        with self.assertRaises(ValueError):
            lean_media.select_libraries(self.source, ocr=True)

    def test_parser_distinguishes_identity_and_reexports(self):
        binary = self.lib / "codec.dylib"
        sample = f"""{binary}:
      cmd LC_ID_DYLIB
     name @rpath/identity.dylib (offset 24)
      cmd LC_REEXPORT_DYLIB
     name @rpath/other.dylib (offset 24)
"""
        with patch.object(lean_media.subprocess, "check_output", return_value=sample):
            self.assertEqual(list(lean_media.imports([binary])), [(binary, "@rpath/other.dylib")])


class ComparisonTests(unittest.TestCase):
    def test_only_explicit_openh264_rows_are_excluded(self):
        from compare_media import reference_listing
        native = b" VFS..D h264 H.264 native\n"
        external = b" V....D libopenh264 OpenH264\n"
        other = b" V....D h264_videotoolbox VideoToolbox\n"
        listing = native + external + other
        for option in ("-encoders", "-decoders"):
            self.assertEqual(reference_listing(listing, option, True), native + other)
            self.assertEqual(reference_listing(listing, option, False), listing)
        self.assertEqual(reference_listing(listing, "-filters", True), listing)

    def test_missing_or_duplicate_baseline_is_an_error(self):
        from compare_media import reference_listing
        row = b" V....D libopenh264 OpenH264\n"
        for listing in (b"", row + row):
            with self.assertRaises(RuntimeError):
                reference_listing(listing, "-decoders", True)
