"""Regression checks for local paths in macOS packages."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import installer_paths


class InstallerPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prefix = "/Users/fixture/local build"

    def test_binary_and_compressed_member(self):
        with zipfile.ZipFile(self.root / "data.zip", "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("config", self.prefix)
        (self.root / "lib").write_bytes(self.prefix.encode("utf-16le"))
        hits = set(installer_paths.findings(self.root, [self.prefix]))
        self.assertIn(Path("lib"), hits)
        self.assertIn(Path("data.zip/config"), hits)

    def test_links(self):
        (self.root / "lib").touch()
        (self.root / "alias").symlink_to("lib")
        installer_paths.verify(self.root)
        (self.root / "escape").symlink_to("..")
        with self.assertRaisesRegex(ValueError, "Unsafe link"):
            installer_paths.verify(self.root)

    @patch("installer_paths.subprocess.run")
    def test_relocated_runtime(self, run):
        config = self.root / "lib/python3.13/_sysconfigdata.py"
        config.parent.mkdir(parents=True)
        config.write_text("build_time_vars = {\n 'prefix': '/Users/fixture/local build',\n"
                          "'flags': '-I/Users/fixture/local build/include', 'number': 1}")
        installer_paths.relocate_python(self.root)
        installer_paths.verify(self.root, [self.prefix])
        scope = {"__file__": str(config)}
        exec(config.read_text(), scope)
        self.assertEqual(scope["build_time_vars"], dict(prefix=str(self.root.resolve()),
                         flags=f"-I{self.root.resolve()}/include", number=1))
