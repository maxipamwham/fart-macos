"""Exercise the review boundary without building a macOS bundle."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from stage_notices import reviewed_member, verify_payload


class NoticeStagingTest(unittest.TestCase):
    def test_reviewed_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "notices.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("index.html", "test")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(reviewed_member(path, digest, "index.html"), b"test")
            with self.assertRaisesRegex(ValueError, "Unreviewed archive"):
                reviewed_member(path, "0" * 64, "index.html")

    def test_payload_drift(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lib = root / "library"
            lib.write_bytes(b"v1")
            alias = root / "alias"
            alias.symlink_to("library")
            expected = dict(files={"library": hashlib.sha256(b"v1").hexdigest()},
                            symlinks={"alias": "library"})
            verify_payload(root, expected)
            lib.write_bytes(b"v2")
            with self.assertRaisesRegex(ValueError, "library"):
                verify_payload(root, expected)
            lib.write_bytes(b"v1")
            alias.unlink()
            with self.assertRaisesRegex(ValueError, "alias"):
                verify_payload(root, expected)
            alias.symlink_to("..")
            with self.assertRaisesRegex(ValueError, "External link"):
                verify_payload(root, expected)
