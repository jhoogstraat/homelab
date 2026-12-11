"""One scan policy for every Quadlet image: block only what a change makes worse."""
from contextlib import redirect_stdout
import datetime
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/scan-images"
OLD = "ghcr.io/example/app:1@sha256:" + "a" * 64
NEW = "ghcr.io/example/app:2@sha256:" + "b" * 64
CVE1 = {"VulnerabilityID": "CVE-1", "Severity": "CRITICAL"}
CVE2 = {"VulnerabilityID": "CVE-2", "Severity": "CRITICAL", "FixedVersion": "2"}


class ImageSecurityPolicyTests(unittest.TestCase):
    def scan(self, image, baseline=None, findings=None, error=False, args=(), accepted=None):
        """Run the scanner on one Quadlet; baseline is the published pin (None: new app).
        findings maps an image to the vulnerabilities Trivy reports for it; accepted replaces ACCEPTED."""
        findings = findings or {}
        script = SCRIPT.read_text()
        if accepted is not None:
            empty = "ACCEPTED: dict[tuple[str, str], datetime.date] = {}"
            self.assertIn(empty, script)
            script = script.replace(empty, f"ACCEPTED = {accepted!r}")

        def run(args, **kwargs):
            if args[0] == "git" and "show" in args:
                out, code = (f"[Container]\nImage={baseline}\n", 0) if baseline else ("", 128)
            elif args[0] == "git":
                out, code = "", 0
            else:
                report = {"Results": [{"Vulnerabilities": findings.get(args[-1])}]}
                out, code = json.dumps(report), int(error)
            return subprocess.CompletedProcess(args, code, out, "scanner failed")

        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            try:
                os.chdir(directory)
                Path("quadlets/nested").mkdir(parents=True)
                Path("quadlets/nested/app.container").write_text(f"[Container]\nImage={image}\n")
                Path("scan-images").write_text(script)
                with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "", "SCAN_BASELINE": "abc"}), \
                     patch("subprocess.run", side_effect=run), redirect_stdout(StringIO()), \
                     patch("sys.argv", ["scan-images", *args]):
                    try:
                        runpy.run_path("scan-images", run_name="__main__")
                        blocked = False
                    except SystemExit:
                        blocked = True
                return blocked, json.loads(Path("image-security.json").read_text())
            finally:
                os.chdir(previous)

    def test_deployed_image_is_skipped_without_fail_on_fixable(self):
        blocked, records = self.scan(OLD, baseline=OLD, findings={OLD: [CVE1, CVE2]}, error=True)
        self.assertFalse(blocked)
        self.assertEqual(records[0]["blocking"], [])
        self.assertTrue(records[0]["skipped"])

    def test_repin_blocks_only_new_criticals(self):
        blocked, records = self.scan(NEW, baseline=OLD, findings={OLD: [CVE1], NEW: [CVE1, CVE2]})
        self.assertTrue(blocked)
        self.assertEqual(records[0]["blocking"], ["CVE-2"])
        self.assertFalse(self.scan(NEW, baseline=OLD, findings={OLD: [CVE1, CVE2], NEW: [CVE1]})[0])

    def test_new_app_blocks_on_any_critical(self):
        self.assertTrue(self.scan(NEW, findings={NEW: [CVE1]})[0])
        high = {"VulnerabilityID": "CVE-3", "Severity": "HIGH", "FixedVersion": "2"}
        self.assertFalse(self.scan(NEW, findings={NEW: [high]})[0])

    def test_weekly_run_fails_on_fixable_deployed_criticals(self):
        weekly = ("--fail-on-fixable",)
        self.assertTrue(self.scan(OLD, baseline=OLD, findings={OLD: [CVE2]}, args=weekly)[0])
        self.assertFalse(self.scan(OLD, baseline=OLD, findings={OLD: [CVE1]}, args=weekly)[0])

    def test_accepted_fixable_critical_passes_until_it_expires(self):
        image = "ghcr.io/example/homelab:app-sha-" + "c" * 40 + "@sha256:" + "d" * 64
        cve = {"VulnerabilityID": "CVE-3", "Severity": "CRITICAL", "FixedVersion": "3"}
        accepted = {("ghcr.io/example/homelab:app", "CVE-3"): datetime.date(2026, 12, 31)}
        nightly = ("--fail-on-fixable",)
        earlier = type("date", (datetime.date,), {"today": classmethod(lambda cls: datetime.date(2026, 12, 1))})
        with patch("datetime.date", earlier):
            blocked, records = self.scan(image, baseline=image, findings={image: [cve]}, args=nightly, accepted=accepted)
            self.assertFalse(blocked)
            self.assertEqual((records[0]["fixable"], records[0]["accepted"]), ([], ["CVE-3"]))
            self.assertTrue(self.scan(image, findings={image: [cve]}, accepted=accepted)[0])  # new findings still block
        later = type("date", (datetime.date,), {"today": classmethod(lambda cls: datetime.date(2027, 1, 1))})
        with patch("datetime.date", later):
            self.assertTrue(self.scan(image, baseline=image, findings={image: [cve]}, args=nightly, accepted=accepted)[0])

    def test_scan_errors_and_unpinned_images_block(self):
        self.assertTrue(self.scan(NEW, baseline=OLD, error=True)[0])
        self.assertTrue(self.scan(OLD, baseline=OLD, error=True, args=("--fail-on-fixable",))[0])
        self.assertTrue(self.scan("ghcr.io/example/app:latest")[0])


if __name__ == "__main__":
    unittest.main()
