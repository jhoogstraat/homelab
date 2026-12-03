"""The pin job points Quadlets at published patched images, including an app's first one."""
from pathlib import Path
import runpy
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/pin-patched-image"
PIN = runpy.run_path(str(SCRIPT))["pin"]
BASE = "ghcr.io/upstream/app:1.0@sha256:" + "a" * 64
OLD = "ghcr.io/me/homelab:app-sha-1111@sha256:" + "b" * 64
NEW = "ghcr.io/me/homelab:app-sha-2222@sha256:" + "c" * 64
OTHER = "ghcr.io/me/homelab:other-sha-1111@sha256:" + "d" * 64


class PinPatchedImageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        (self.root / "images/app").mkdir(parents=True)
        (self.root / "images/app/Containerfile").write_text(
            f"FROM docker.io/library/node:1@sha256:{'e' * 64} AS npm\nRUN true\nFROM {BASE}\nUSER root\n")
        (self.root / "quadlets").mkdir()
        (self.root / "quadlets/other.container").write_text(f"[Container]\nImage={OTHER}\n")

    def tearDown(self):
        self.directory.cleanup()

    def quadlet(self, text):
        path = self.root / "quadlets/app.container"
        path.write_text(text)
        return path

    def test_replaces_existing_patched_pin(self):
        path = self.quadlet(f"[Container]\nImage={OLD}\n")
        PIN("app", NEW, self.root)
        self.assertEqual(path.read_text(), f"[Container]\nImage={NEW}\n")
        self.assertIn(OTHER, (self.root / "quadlets/other.container").read_text())

    def test_first_patched_image_replaces_upstream_pin_and_renovate_comment(self):
        path = self.quadlet(f"[Container]\n# renovate: datasource=docker depName=ghcr.io/upstream/app\nImage={BASE}\nUser=root\n")
        PIN("app", NEW, self.root)
        self.assertEqual(path.read_text(), f"[Container]\nImage={NEW}\nUser=root\n")

    def test_fails_when_nothing_matches(self):
        self.quadlet("[Container]\nImage=ghcr.io/upstream/app:0.9@sha256:" + "f" * 64 + "\n")
        with self.assertRaises(SystemExit):
            PIN("app", NEW, self.root)


if __name__ == "__main__":
    unittest.main()
