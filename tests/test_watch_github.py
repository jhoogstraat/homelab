import datetime
import importlib.machinery
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch-github"
loader = importlib.machinery.SourceFileLoader("watch_github", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
watch = importlib.util.module_from_spec(spec)
loader.exec_module(watch)

NOW = datetime.datetime(2026, 12, 12, 12, 0, tzinfo=datetime.timezone.utc)


def ago(**delta):
    return (NOW - datetime.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(workflow="Build bootc Image", conclusion="failure", attempt=1, updated=None, run_id=1):
    return {"databaseId": run_id, "attempt": attempt, "conclusion": conclusion, "status": "completed",
            "event": "schedule", "updatedAt": updated or ago(hours=1), "url": f"https://runs/{run_id}",
            "workflowName": workflow}


class WatchGithubTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(watch, "now", lambda: NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.commands, self.sent = [], []
        self.telegram_ok = True
        for name, fake in (("rerun", lambda r: self.commands.append(("rerun", r["databaseId"]))),
                           ("telegram", self.telegram)):
            patcher = patch.object(watch, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def telegram(self, text):
        self.sent.append(text)
        return self.telegram_ok

    def pipelines(self, runs_by_workflow, criticals=()):
        def gh(*args):
            return runs_by_workflow.get(args[args.index("--workflow") + 1], [])
        with patch.object(watch, "gh", gh):
            return watch.check_pipelines(list(criticals))

    def test_first_failure_is_rerun_not_reported(self):
        self.assertEqual(self.pipelines({"Build bootc Image": [run()]}), {})
        self.assertEqual(self.commands, [("rerun", 1)])

    def test_fresh_failure_waits_before_the_rerun(self):
        self.assertEqual(self.pipelines({"Build bootc Image": [run(updated=ago(minutes=5))]}), {})
        self.assertEqual(self.commands, [])

    def test_failed_rerun_is_reported(self):
        findings = self.pipelines({"Renovate": [run("Renovate", attempt=2)]})
        self.assertIn("pipeline:Renovate", findings)
        self.assertIn("https://runs/1", findings["pipeline:Renovate"][1])

    def test_newer_success_and_cancelled_runs(self):
        runs = [run(conclusion="cancelled", run_id=3), run(conclusion="success", run_id=2), run(attempt=2)]
        self.assertEqual(self.pipelines({"Build bootc Image": runs}), {})

    def test_red_scan_with_open_findings_is_left_to_the_finding_check(self):
        runs = {"Image security": [run("Image security", attempt=2)]}
        self.assertEqual(self.pipelines(runs, criticals=[{"number": 5}]), {})
        self.assertEqual(self.commands, [])
        self.assertIn("pipeline:Image security", self.pipelines(runs))

    def test_critical_finding_alerts_after_two_days(self):
        issues = [{"number": 7, "title": "Critical fix available: docker.io/a/b:1 CVE-1",
                   "createdAt": ago(days=2, hours=1), "url": "u7"},
                  {"number": 8, "title": "Critical fix available: docker.io/a/b:1 CVE-2",
                   "createdAt": ago(hours=20), "url": "u8"}]
        findings = watch.check_criticals(issues)
        self.assertEqual(list(findings), ["critical:7"])
        self.assertEqual(findings["critical:7"][0], "Security fix stuck: docker.io/a/b:1 CVE-1")

    def test_stuck_renovate_pr_is_rerun_then_reported_with_its_failing_checks(self):
        prs = [{"number": 9, "title": "chore(deps): update traefik to v4", "url": "pr9",
                "createdAt": ago(days=4), "headRefName": "renovate/traefik-4.x",
                "statusCheckRollup": [{"name": "build-and-push", "conclusion": "FAILURE"},
                                      {"name": "scan", "conclusion": "SUCCESS"}]},
               {"number": 10, "title": "new", "url": "pr10", "createdAt": ago(days=1),
                "headRefName": "renovate/new", "statusCheckRollup": []},
               {"number": 11, "title": "mine", "url": "pr11", "createdAt": ago(days=9),
                "headRefName": "feature", "statusCheckRollup": []}]
        def gh(*args):
            if args[:2] == ("pr", "list"):
                return prs
            if args[args.index("--branch") + 1] == "renovate/traefik-4.x":
                return [run("Build bootc Image", run_id=4), run("Build bootc Image", conclusion="success", run_id=3)]
            return []
        with patch.object(watch, "gh", gh):
            findings = watch.check_renovate_prs()
        self.assertEqual(list(findings), ["pr:9"])
        self.assertIn("build-and-push", findings["pr:9"][1])
        self.assertEqual(self.commands, [("rerun", 4)])

    def token(self, expiry=None, status=200):
        class Response:
            headers = {"github-authentication-token-expiration": expiry} if expiry else {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
        def urlopen(request, timeout):
            if status != 200:
                raise watch.urllib.error.HTTPError("u", status, "x", {}, None)
            return Response()
        with patch.dict(watch.os.environ, RENOVATE_TOKEN="t"), \
             patch.object(watch.urllib.request, "urlopen", urlopen):
            return watch.check_token()

    def test_token_expiry_warns_two_weeks_ahead(self):
        self.assertEqual(self.token("2027-02-01 00:00:00 +0100"), {})
        self.assertEqual(self.token("2027-10-24 22:00:00 UTC"), {})
        self.assertIn("expires 19 Dec", self.token("2026-12-19 22:00:00 UTC")["token"][0])
        self.assertIn("expires 20 Dec", self.token("2026-12-20 00:00:00 +0100")["token"][0])
        self.assertIn("expired", self.token(status=401)["token"][0])
        self.assertEqual(self.token(), {})  # no expiry date set

    def reconcile(self, findings, incidents):
        calls = []
        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout="https://issues/42\n")
        with patch.object(watch.subprocess, "run", fake_run):
            watch.reconcile(findings, incidents)
        return calls

    def test_new_incident_opens_an_issue_and_sends_once(self):
        calls = self.reconcile({"token": ("RENOVATE_TOKEN expired", "renew")}, {})
        self.assertEqual(calls[0][:4], ["gh", "issue", "create", "--label"])
        self.assertIn("<!-- alert-key: token -->", calls[0][-1])
        self.assertEqual(self.sent, ["🔴 RENOVATE_TOKEN expired\n\nrenew"])
        issue = {"number": 42, "title": "RENOVATE_TOKEN expired", "labels": [{"name": "alert"}]}
        self.assertEqual(self.reconcile({"token": ("RENOVATE_TOKEN expired", "renew")}, {"token": issue}), [])
        self.assertEqual(len(self.sent), 1)

    def test_undelivered_alert_is_marked_and_retried(self):
        self.telegram_ok = False
        calls = self.reconcile({"token": ("t", "x")}, {})
        self.assertEqual(calls[-1], ["gh", "issue", "edit", "https://issues/42", "--add-label", "alert-unsent"])
        self.telegram_ok = True
        issue = {"number": 42, "title": "t", "labels": [{"name": "alert"}, {"name": "alert-unsent"}]}
        calls = self.reconcile({"token": ("t", "x")}, {"token": issue})
        self.assertEqual(calls, [["gh", "issue", "edit", "42", "--remove-label", "alert-unsent"]])

    def test_resolved_incident_closes_and_sends_all_clear(self):
        issue = {"number": 42, "title": "CI: Renovate keeps failing on main", "labels": [{"name": "alert"}]}
        calls = self.reconcile({}, {"pipeline:Renovate": issue})
        self.assertEqual(calls[0][:4], ["gh", "issue", "close", "42"])
        self.assertEqual(self.sent, ["✅ Resolved: CI: Renovate keeps failing on main"])

    def test_check_that_cannot_run_keeps_its_incidents_open(self):
        issue = {"number": 42, "title": "t", "body": "x\n<!-- alert-key: token -->", "labels": [{"name": "alert"}],
                 "createdAt": ago(days=1), "url": "u"}
        def gh(*args):
            return [issue] if args[:2] == ("issue", "list") else []
        def broken():
            raise RuntimeError("api down")
        reconciled = []
        with patch.object(watch, "gh", gh), patch.object(watch, "check_token", broken), \
             patch.object(watch, "check_renovate_prs", lambda: {}), \
             patch.object(watch, "reconcile", lambda f, i: reconciled.append(i)), \
             patch.object(watch.subprocess, "run", lambda *a, **k: None), \
             self.assertRaises(SystemExit):
            watch.main()
        self.assertEqual(reconciled, [{}])


if __name__ == "__main__":
    unittest.main()
