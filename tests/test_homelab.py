import contextlib
import io
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/homelab"
loader = importlib.machinery.SourceFileLoader("homelab", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
homelab = importlib.util.module_from_spec(spec)
loader.exec_module(homelab)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.state, self.source, self.quadlets, self.run = [root / name for name in
                                                          ("state", "source", "quadlets", "run")]
        self.patch = patch.multiple(homelab, ROOT=self.state, SOURCE=self.source,
                                    QUADLETS=self.quadlets, RUN=self.run)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        environment = patch.dict(os.environ, {})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CREDENTIALS_DIRECTORY", None)
        for directory in (self.source / "environment/traefik", self.source / "defaults/glance",
                          self.source / "defaults/adguard",
                          self.source / "secrets", self.quadlets, self.run,
                          self.state / "apps", self.state / "credentials"):
            directory.mkdir(parents=True)
        (self.quadlets / "glance.container").write_text("[Container]\nImage=example:latest\n")
        (self.source / "defaults/glance/glance.yml").write_text("seed")
        (self.source / "environment/traefik/traefik.yml").write_text("first release")
        self.secret_values = {
            name: {key: "secret" for key in keys} for name, keys in homelab.SECRET_KEYS.items()
        }
        self.secret_values["adguard"].update(ADGUARD_USERNAME="test-user",
                                            ADGUARD_PASSWORD_HASH="$2a$10$" + "a" * 53)
        for name in homelab.SECRET_KEYS:
            (self.source / f"secrets/{name}.enc.env").write_text("ciphertext")
        (self.source / "secret-loader.mjs").write_bytes(
            (SCRIPT.parent.parent / "configs/secret-loader.mjs").read_bytes())
        (self.source / "defaults/adguard/AdGuardHome.yaml").write_text(
            "users:\n  - name: ${ADGUARD_USERNAME}\n    password: ${ADGUARD_PASSWORD_HASH}\n")
        key = self.state / "credentials/age.key"
        key.write_text("test key")
        key.chmod(0o600)
        key.parent.chmod(0o700)
        for name, value in (("backup.env", "RESTIC_REPOSITORY=test"),
                            ("restic-password", "test-only-password"),
                            ("s3-credentials", "[default]\naws_access_key_id = dummy\naws_secret_access_key = dummy\n")):
            path = key.parent / name
            path.write_text(value)
            path.chmod(0o600)
        self.calls = []

    def fake_command(self, *args, **kwargs):
        self.calls.append(args)
        output = b""
        if args[0] == "sops":
            name = Path(args[-1]).name.removesuffix(".enc.env")
            output = json.dumps(self.secret_values[name]).encode()
        elif args[:2] == ("podman", "ps"):
            output = b"" if "{{.ID}}" in args else b"[]"
        elif args[:2] == ("systemctl", "show"):
            output = b"\n\n".join([b"ActiveState=inactive\nResult=success"] * len(args[4:]))
        return subprocess.CompletedProcess(args, 0, stdout=output)

    def active(self, args, **kwargs):
        return subprocess.CompletedProcess(args, 0 if args[-1] == "glance.service" else 3)

    def test_redeploy_preserves_device_config_but_updates_host_config(self):
        with patch.object(homelab, "command", self.fake_command):
            homelab.prepare()
            config = self.state / "apps/glance/config/glance.yml"
            config.write_text("device edits")
            (self.source / "defaults/glance/glance.yml").write_text("new seed")
            (self.source / "environment/traefik/traefik.yml").write_text("new routing")
            homelab.prepare()
        self.assertEqual(config.read_text(), "device edits")
        self.assertEqual((self.state / "environment/traefik/traefik.yml").read_text(), "new routing")
        self.assertEqual((self.run / "secrets/current/glance/adguard-password").read_text(), "secret")
        self.assertEqual((self.run / "secrets/current/glance/adguard-password").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.run / "secrets/current/depanator/telegram-bot-token").read_text(), "secret")
        self.assertFalse((self.run / "secrets/current/adguard-seed.json").exists())
        self.assertEqual(homelab.alert_settings(), {"telegram-bot-token": "secret",
                                                    "telegram-chat-id": "secret",
                                                    "healthcheck-url": "secret"})
        self.assertFalse((self.state / "secrets").exists())

    def test_failed_secret_rotation_keeps_complete_previous_set(self):
        with patch.object(homelab, "command", self.fake_command):
            homelab.prepare()
        previous = (self.run / "secrets/current").readlink()
        (self.source / "secrets/cloudflared.enc.env").write_text("rotated ciphertext")
        with patch.object(homelab, "command", side_effect=subprocess.CalledProcessError(1, "sops")):
            with self.assertRaises(subprocess.CalledProcessError):
                homelab.prepare()
        self.assertEqual((self.run / "secrets/current").readlink(), previous)

    def test_device_quadlets_join_maintenance_without_duplicate_units(self):
        legacy = Path(self.directory.name) / "device-quadlets"
        legacy.mkdir()
        for name in ("depanator", "glance"):
            (legacy / f"{name}.container").write_text("[Container]\n")
        with patch.object(homelab, "DEVICE_QUADLETS", legacy):
            self.assertIn("depanator.service", homelab.units())
            self.assertEqual(homelab.units().count("glance.service"), 1)

    def test_prepare_closes_existing_state_directory_permissions(self):
        (self.state / "apps").chmod(0o755)
        (self.state / "credentials").chmod(0o755)
        with patch.object(homelab, "command", self.fake_command):
            homelab.prepare()
        for path in (self.state / "apps", self.state / "credentials", self.run / "secrets/generations"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    def test_incomplete_restic_snapshot_blocks_pruning(self):
        def partial_upload(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("restic", "backup"):
                raise subprocess.CalledProcessError(3, args)
            return result
        with patch.object(homelab, "command", partial_upload), patch.object(homelab.subprocess, "run", self.active):
            with self.assertRaises(subprocess.CalledProcessError):
                homelab.backup()
        self.assertIn(("systemctl", "start", "glance.service"), self.calls)
        self.assertFalse(any(call[:2] == ("restic", "forget") for call in self.calls))

    def test_prepare_rejects_exposed_age_key_before_decryption(self):
        (self.state / "credentials/age.key").chmod(0o644)
        with patch.object(homelab, "command", self.fake_command):
            with self.assertRaisesRegex(RuntimeError, "root-only credential"):
                homelab.prepare()
        self.assertFalse(any(call[0] == "sops" for call in self.calls))

    def test_service_credentials_do_not_fall_back_when_missing(self):
        directory = self.run / "credentials"
        directory.mkdir(mode=0o700)
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(directory)), patch.object(homelab, "command", self.fake_command):
            with self.assertRaisesRegex(RuntimeError, "credential"):
                homelab.prepare()
        self.assertFalse(any(call[0] == "sops" for call in self.calls))

    def test_symlink_age_identity_is_rejected(self):
        key = self.state / "credentials/age.key"
        key.rename(key.with_suffix(".backup"))
        key.symlink_to(key.with_suffix(".backup"))
        with self.assertRaisesRegex(RuntimeError, "credential"):
            homelab.credential("age.key")

    def test_invalid_secret_entries_do_not_publish_or_expose_values(self):
        for bad in (None, {"TUNNEL_TOKEN": "secret", "UNKNOWN": "private-value"},
                    {"TUNNEL_TOKEN": ""}, {"TUNNEL_TOKEN": 123},
                    {"TUNNEL_TOKEN": "private-value\ud800"}):
            with self.subTest(bad=bad), patch.object(homelab, "command", self.fake_command):
                self.secret_values["cloudflared"] = bad
                with self.assertRaisesRegex(RuntimeError, "Invalid secret entries for cloudflared") as error:
                    homelab.prepare()
                self.assertNotIn("private-value", str(error.exception))
                self.assertFalse((self.run / "secrets/current").exists())

    def test_bad_seed_cannot_switch_existing_secret_generation(self):
        with patch.object(homelab, "command", self.fake_command):
            homelab.prepare()
            previous = (self.run / "secrets/current").readlink()
            (self.source / "secrets/adguard.enc.env").write_text("new")
            self.secret_values["adguard"]["ADGUARD_PASSWORD_HASH"] = "not-bcrypt"
            with self.assertRaisesRegex(RuntimeError, "bcrypt"):
                homelab.prepare()
        self.assertEqual((self.run / "secrets/current").readlink(), previous)

    def test_loader_changes_build_a_fresh_generation_and_heal_missing_files(self):
        with patch.object(homelab, "command", self.fake_command):
            homelab.prepare()
            previous = (self.run / "secrets/current").readlink()
            with (self.source / "secret-loader.mjs").open("a") as output:
                output.write("\n// changed delivery\n")
            homelab.prepare()
            self.assertNotEqual((self.run / "secrets/current").readlink(), previous)
            (self.run / "secrets/current/homepage/env.json").unlink()
            homelab.prepare()
            self.assertTrue((self.run / "secrets/current/homepage/env.json").is_file())

    def test_exposed_backup_inputs_fail_before_restic_or_service_stop(self):
        for name in ("restic-password", "s3-credentials", "backup.env"):
            with self.subTest(name=name), patch.object(homelab, "command", self.fake_command):
                path = self.state / "credentials" / name
                path.chmod(0o644)
                with self.assertRaisesRegex(RuntimeError, "credential"):
                    homelab.backup()
                path.chmod(0o600)
        self.assertEqual(self.calls, [])

    def test_backup_uses_credential_files_instead_of_inherited_secret_values(self):
        with patch.dict(os.environ, RESTIC_PASSWORD="obsolete", AWS_ACCESS_KEY_ID="obsolete",
                        AWS_SECRET_ACCESS_KEY="obsolete", MINIO_SECRET_KEY="obsolete"):
            homelab.backup_credentials()
            self.assertNotIn("RESTIC_PASSWORD", os.environ)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", os.environ)
            self.assertNotIn("MINIO_SECRET_KEY", os.environ)
            self.assertEqual(os.environ["RESTIC_PASSWORD_FILE"], str(self.state / "credentials/restic-password"))
            self.assertEqual(os.environ["AWS_SHARED_CREDENTIALS_FILE"], str(self.state / "credentials/s3-credentials"))

    def test_unreachable_repository_never_stops_applications(self):
        with patch.object(homelab, "command", side_effect=subprocess.CalledProcessError(1, "restic")):
            with self.assertRaises(subprocess.CalledProcessError):
                homelab.backup()
        self.assertFalse(homelab.pause_manifest().exists())

    def test_recovery_inventory_ignores_image_less_pod_infrastructure(self):
        def inventory(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("podman", "ps"):
                result.stdout = json.dumps([
                    {"Names": ["beszel-infra"], "ImageID": "", "Image": "", "IsInfra": True},
                    {"Names": ["beszel-ui"], "ImageID": "sha256:app", "Image": "beszel:latest", "IsInfra": False},
                ]).encode()
            elif args[:3] == ("podman", "image", "inspect"):
                self.assertEqual(args[3], "sha256:app")
                result.stdout = json.dumps([{"Id": "sha256:app", "RepoDigests": ["beszel@sha256:app"]}]).encode()
            return result
        with patch.object(homelab, "command", inventory):
            homelab.capture_recovery(["beszel-pod.service", "beszel-ui.service"])
        records = json.loads((self.state / "recovery/images.json").read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["names"], ["beszel-ui"])
        self.assertEqual(records[0]["digests"], ["beszel@sha256:app"])

    def test_backup_failure_restarts_only_previously_running_apps(self):
        def fail_upload(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("restic", "backup"):
                raise subprocess.CalledProcessError(1, args)
            return result
        with patch.object(homelab, "command", fail_upload), patch.object(homelab.subprocess, "run", self.active):
            with self.assertRaises(subprocess.CalledProcessError):
                homelab.backup()
        self.assertIn(("systemctl", "stop", "glance.service"), self.calls)
        self.assertIn(("systemctl", "start", "glance.service"), self.calls)
        self.assertFalse(any(call[:2] == ("restic", "forget") for call in self.calls))
        self.assertFalse(homelab.pause_manifest().exists())

    def test_backup_happens_between_stop_and_start(self):
        with patch.object(homelab, "command", self.fake_command), patch.object(homelab.subprocess, "run", self.active):
            homelab.backup()
        stop = self.calls.index(("systemctl", "stop", "glance.service"))
        backup = next(i for i, call in enumerate(self.calls) if call[:2] == ("restic", "backup"))
        start = self.calls.index(("systemctl", "start", "glance.service"))
        self.assertLess(stop, backup)
        self.assertLess(backup, start)

    def test_host_update_pulls_staged_images_before_reboot(self):
        root = Path(self.directory.name) / "ostree/deploy/default/deploy/abc.0/usr/share/containers/systemd"
        root.mkdir(parents=True)
        (root / "app.container").write_text("[Container]\nImage=example@sha256:new\n")
        status = {"status": {"staged": {"ostree": {"stateroot": "default", "checksum": "abc", "deploySerial": 0}}}}
        def update(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("bootc", "status"):
                result.stdout = json.dumps(status).encode()
            elif args == ("bootc", "upgrade", "--check"):
                result.stdout = b"Update available for: ghcr.io/example:latest\n"
            return result
        real_path = homelab.Path
        def path(*parts):
            if parts and parts[0] == "/ostree/deploy":
                return real_path(self.directory.name, "ostree/deploy", *parts[1:])
            return real_path(*parts)
        with patch.object(homelab, "command", update), patch.object(homelab.subprocess, "run", self.active), patch.object(homelab, "Path", path):
            homelab.update_host()
        pull = self.calls.index(("podman", "pull", "--quiet", "example@sha256:new"))
        upgrade = self.calls.index(("systemd-run", "--wait", "--pipe", "--collect",
                                    "--service-type=oneshot", "/usr/bin/bootc", "upgrade"))
        self.assertLess(upgrade, pull)
        self.assertEqual(self.calls[-1], ("systemctl", "reboot"))

    def test_host_update_without_staged_image_does_not_reboot(self):
        def update(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("bootc", "status"):
                result.stdout = b'{"status": {"staged": null}}'
            elif args == ("bootc", "upgrade", "--check"):
                result.stdout = b"Update available for: ghcr.io/example:latest\n"
            return result
        with patch.object(homelab, "command", update), patch.object(homelab.subprocess, "run", self.active):
            homelab.update_host()
        self.assertNotIn(("systemctl", "reboot"), self.calls)

    def test_host_update_without_new_image_backs_up_without_upgrading_or_rebooting(self):
        def update(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("bootc", "status"):
                result.stdout = b'{"status": {"staged": null}}'
            elif args == ("bootc", "upgrade", "--check"):
                result.stdout = b"No changes in: ghcr.io/example:latest\n"
            return result
        with patch.object(homelab, "command", update), patch.object(homelab.subprocess, "run", self.active):
            homelab.update_host()
        self.assertTrue(any(call[:2] == ("restic", "backup") for call in self.calls))
        self.assertIn(("podman", "image", "prune", "--all", "--force", "--filter", "until=168h"), self.calls)
        self.assertFalse(any(call[0] == "systemd-run" for call in self.calls))
        self.assertNotIn(("systemctl", "reboot"), self.calls)

    def test_backup_skips_stateless_units_and_clears_stale_locks_first(self):
        (self.quadlets / "cloudflared.container").write_text("[Container]\n")
        (self.quadlets / "socket-proxy.container").write_text("[Container]\n")
        active_all = lambda args, **kwargs: subprocess.CompletedProcess(args, 0)
        with patch.object(homelab, "command", self.fake_command), \
             patch.object(homelab.subprocess, "run", active_all):
            homelab.backup()
        stop_call = next(call for call in self.calls if call[:2] == ("systemctl", "stop"))
        self.assertIn("glance.service", stop_call)
        self.assertNotIn("cloudflared.service", stop_call)
        self.assertNotIn("socket-proxy.service", stop_call)
        self.assertLess(self.calls.index(("restic", "unlock")), self.calls.index(stop_call))

    def test_recovery_after_killed_backup_is_repeatable(self):
        homelab.save_paused_units(["glance.service"])
        with patch.object(homelab, "command", self.fake_command), patch.object(homelab.subprocess, "run", self.active):
            homelab.resume()
            homelab.resume()
        self.assertEqual(self.calls, [("systemctl", "start", "glance.service")])

    def test_pause_intent_survives_loss_of_runtime_directory(self):
        with patch.object(homelab, "command", self.fake_command), patch.object(homelab.subprocess, "run", self.active):
            homelab.pause()
            manifest = self.state / "maintenance/paused-units.json"
            self.assertEqual(json.loads(manifest.read_text()), ["glance.service"])
            self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
            self.assertEqual(manifest.parent.stat().st_mode & 0o777, 0o700)
            shutil.rmtree(self.run)
            homelab.resume()
        self.assertFalse(manifest.exists())
        self.assertIn(("systemctl", "start", "glance.service"), self.calls)

    def test_failed_readiness_keeps_recovery_intent_and_blocks_pruning(self):
        with patch.object(homelab, "command", self.fake_command), patch.object(homelab.subprocess, "run", self.active), patch.object(homelab, "wait_ready", side_effect=RuntimeError("Not ready")):
            with self.assertRaisesRegex(RuntimeError, "Not ready"):
                homelab.backup()
        self.assertTrue((self.state / "maintenance/paused-units.json").exists())
        self.assertFalse(any(call[:2] == ("restic", "forget") for call in self.calls))

    def test_unclean_stop_prevents_upload_and_recovers_services(self):
        (self.quadlets / "homeassistant.container").write_text("[Container]\n")
        def stopped(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("systemctl", "show"):
                result.stdout = b"ActiveState=failed\nResult=exit-code\n"
            return result
        active = lambda args, **kwargs: subprocess.CompletedProcess(args, 0 if args[-1] == "homeassistant.service" else 3)
        with patch.object(homelab, "command", stopped), patch.object(homelab.subprocess, "run", active), patch.object(homelab, "unit_ready", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "cleanly"):
                homelab.backup()
        self.assertFalse(any(call[:2] == ("restic", "backup") for call in self.calls))
        self.assertIn(("systemctl", "start", "homeassistant.service"), self.calls)

    def test_nonzero_exit_of_stopped_writer_preserves_existing_backup_policy(self):
        def stopped(*args, **kwargs):
            result = self.fake_command(*args, **kwargs)
            if args[:2] == ("systemctl", "show"):
                result.stdout = b"ActiveState=failed\nResult=exit-code\n"
            return result
        with patch.object(homelab, "command", stopped), patch.object(homelab.subprocess, "run", self.active):
            homelab.backup()
        self.assertTrue(any(call[:2] == ("restic", "backup") for call in self.calls))

    def test_thread_must_be_attached_not_merely_running(self):
        def state(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=b"detached\nDone\n")
        with patch.object(homelab.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), patch.object(homelab, "command", state):
            self.assertFalse(homelab.unit_ready("otbr.service"))
        with patch.object(homelab, "unit_ready", side_effect=[False, True]), patch.object(homelab.time, "sleep"):
            homelab.wait_ready(["otbr.service"])

    def test_matter_probe_rejects_non_loopback_url_from_ha_storage(self):
        storage = self.state / "apps/homeassistant/config/.storage"
        storage.mkdir(parents=True)
        (storage / "core.config_entries").write_text(json.dumps({
            "data": {"entries": [{"domain": "matter", "data": {"url": "ws://evil.example:5580/ws"}}]}
        }))
        with patch.object(homelab.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(homelab, "command", self.fake_command):
            self.assertTrue(homelab.unit_ready("matter.service"))
        self.assertEqual(self.calls[-1][-1], "ws://127.0.0.1:5580/ws")

    def test_cold_start_can_exceed_two_minutes(self):
        with patch.object(homelab, "unit_ready", side_effect=[False, False, True]), patch.object(homelab.time, "monotonic", side_effect=[0, 125, 250]), patch.object(homelab.time, "sleep"):
            homelab.wait_ready(["homeassistant.service"])

    def test_readiness_timeout_preserves_the_failed_service_name(self):
        with patch.object(homelab, "unit_ready", return_value=False), patch.object(homelab.time, "monotonic", side_effect=[0, 1, 3]), patch.object(homelab.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "homeassistant.service"):
                homelab.wait_ready(["homeassistant.service"], timeout=2)

    @unittest.skipUnless(shutil.which("restic"), "restic required for real backup/restore")
    def test_real_restic_restore_recovers_database_attachment_and_credentials(self):
        data = self.state / "apps/glance/data"
        data.mkdir(parents=True)
        database = data / "app.db"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            connection.execute("create table settings (value text)")
            connection.execute("insert into settings values ('device preference')")
            connection.commit()
        attachment = data / "attachment.bin"
        attachment.write_bytes(bytes(range(256)) * 4)
        (self.state / "recovery").mkdir()
        security_config = self.state / "maintenance/security/haproxy.cfg"
        security_config.parent.mkdir(parents=True)
        security_config.write_text("restricted API")
        repository = str(Path(self.directory.name) / "repository")
        real_run = subprocess.run
        real_command = homelab.command

        def run(*args, **kwargs):
            if args[0][0] == "systemctl":
                self.calls.append(tuple(args[0]))
                return self.active(args[0], **kwargs) if "is-active" in args[0] else subprocess.CompletedProcess(args[0], 0, stdout=b"ActiveState=inactive\nResult=success")
            return real_run(*args, **kwargs)

        with patch.dict(os.environ, RESTIC_REPOSITORY=repository, RESTIC_PASSWORD="test-only-password", RESTIC_CACHE_DIR=str(Path(self.directory.name) / "cache")), patch.object(homelab.subprocess, "run", run), patch.object(homelab, "capture_recovery"), patch.object(homelab, "device_sources", return_value=[str(self.state / "maintenance")]):
            real_command("restic", "init", stdout=subprocess.DEVNULL)
            homelab.backup()
            attachment.unlink()
            database.unlink()
            restored = Path(self.directory.name) / "restored"
            real_command("restic", "restore", "latest", "--target", str(restored), stdout=subprocess.DEVNULL)
            real_command("restic", "check", "--read-data", stdout=subprocess.DEVNULL)
        restored_data = restored / data.relative_to(data.anchor)
        self.assertEqual((restored_data / "attachment.bin").read_bytes(), bytes(range(256)) * 4)
        with contextlib.closing(sqlite3.connect(restored_data / "app.db")) as connection:
            self.assertEqual(connection.execute("pragma integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("select value from settings").fetchone()[0], "device preference")
        restored_key = restored / (self.state / "credentials/age.key").relative_to(self.state.anchor)
        self.assertEqual(restored_key.read_text(), "test key")
        self.assertEqual(restored_key.stat().st_mode & 0o777, 0o600)
        restored_config = restored / security_config.relative_to(security_config.anchor)
        self.assertEqual(restored_config.read_text(), "restricted API")
        manifest = homelab.pause_manifest()
        self.assertFalse((restored / manifest.relative_to(manifest.anchor)).exists())
        self.assertIn(("systemctl", "stop", "glance.service"), self.calls)
        self.assertIn(("systemctl", "start", "glance.service"), self.calls)


class WatchTests(unittest.TestCase):
    """homelab watch: heal first, then one message per incident and one all-clear."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.state, self.run, self.quadlets = root / "state", root / "run", root / "quadlets"
        for path in (self.state, self.run, self.quadlets):
            path.mkdir()
        patcher = patch.multiple(homelab, ROOT=self.state, RUN=self.run, QUADLETS=self.quadlets,
                                 DEVICE_QUADLETS=root / "device")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return True

    def show(self, **units):
        """Fake systemctl show: name=(ActiveState, Result, NRestarts)."""
        for name in units:
            (self.quadlets / f"{name}.container").write_text("[Container]\n")
        def command(*args, **kwargs):
            names = [arg.removesuffix(".service") for arg in args[3:]]
            blocks = [f"ActiveState={units[n][0]}\nSubState=x\nResult={units[n][1]}\nNRestarts={units[n][2]}"
                      for n in names]
            return subprocess.CompletedProcess(args, 0, stdout="\n\n".join(blocks).encode())
        return patch.object(homelab, "command", command)

    def units(self, state, now, **units):
        with self.show(**units), patch.object(homelab, "journal_tail", lambda unit: "log"):
            return homelab.check_units(state, now, set())

    def test_single_restart_and_manual_stop_are_not_faults(self):
        state = {}
        self.assertEqual(self.units(state, 0, papra=("active", "success", 0),
                                    glance=("inactive", "success", 0)), {})
        self.assertEqual(self.units(state, 300, papra=("active", "success", 1),
                                    glance=("inactive", "success", 0)), {})

    def test_crash_loop_and_failed_units_are_reported(self):
        state = {}
        self.units(state, 0, papra=("active", "success", 0), trek=("active", "success", 0))
        findings = self.units(state, 900, papra=("active", "success", 3),
                              trek=("failed", "exit-code", 0))
        self.assertEqual(set(findings), {"unit:papra.service", "unit:trek.service"})
        self.assertEqual(findings["unit:papra.service"][2], homelab.UNIT_GRACE)
        # Restarts older than an hour no longer count.
        self.assertEqual(self.units(state, 4600, papra=("active", "success", 3),
                                    trek=("active", "success", 0)), {})

    def test_restart_counter_reset_by_reboot_is_not_negative(self):
        state = {}
        self.units(state, 0, papra=("active", "success", 5))
        self.assertEqual(self.units(state, 300, papra=("active", "success", 0)), {})

    def test_incident_waits_for_grace_then_alerts_once_and_clears_once(self):
        incidents, finding = {}, {"unit:papra.service": ("papra keeps failing", "details", 900)}
        homelab.reconcile(incidents, finding, 0, self.send)
        homelab.reconcile(incidents, finding, 600, self.send)
        self.assertEqual(self.sent, [])
        homelab.reconcile(incidents, finding, 900, self.send)
        homelab.reconcile(incidents, finding, 1200, self.send)
        self.assertEqual(self.sent, ["🔴 papra keeps failing\n\ndetails"])
        homelab.reconcile(incidents, {}, 1500, self.send)
        homelab.reconcile(incidents, {}, 1800, self.send)
        self.assertEqual(self.sent[1:], ["✅ Resolved: papra keeps failing"])
        self.assertEqual(incidents, {})

    def test_healed_within_grace_sends_nothing(self):
        incidents = {}
        homelab.reconcile(incidents, {"recovery": ("apps stopped", "x", 900)}, 0, self.send)
        homelab.reconcile(incidents, {}, 300, self.send)
        self.assertEqual((self.sent, incidents), ([], {}))

    def test_undelivered_messages_are_retried(self):
        incidents, outcomes = {}, iter([False, True, False, True])
        send = lambda text: (self.sent.append(text), next(outcomes))[1]
        finding = {"power": ("power supply too weak", "x", 0)}
        homelab.reconcile(incidents, finding, 0, send)
        homelab.reconcile(incidents, finding, 300, send)
        homelab.reconcile(incidents, {}, 600, send)
        self.assertIn("power", incidents)
        homelab.reconcile(incidents, {}, 900, send)
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(incidents, {})

    def test_unknown_check_result_keeps_the_incident_open(self):
        incidents = {}
        homelab.reconcile(incidents, {"power": ("p", "x", 0)}, 0, self.send)
        homelab.reconcile(incidents, {"power": None}, 300, self.send)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("power", incidents)

    def at(self, *fields):
        return time.mktime((*fields, 0, 0, -1))

    def test_nightly_failure_alerts_after_the_retry_window(self):
        homelab.write_state("maintenance.json", {"succeeded": self.at(2026, 12, 10, 4, 5, 0),
                                                 "failed": self.at(2026, 12, 11, 5, 10, 0),
                                                 "error": "restic failed"})
        booted = self.at(2026, 12, 1, 0, 0, 0)
        with patch.object(homelab, "boot_time", lambda: booted), \
             patch.object(homelab, "journal_tail", lambda unit: "log"):
            # 05:30: retries may still succeed.
            self.assertEqual(homelab.check_maintenance(self.at(2026, 12, 11, 5, 30, 0)), {})
            findings = homelab.check_maintenance(self.at(2026, 12, 11, 7, 5, 0))
        self.assertIn("restic failed", findings["maintenance"][1])

    def test_nightly_success_or_pi_off_at_four_does_not_alert(self):
        homelab.write_state("maintenance.json", {"succeeded": self.at(2026, 12, 11, 4, 5, 0)})
        with patch.object(homelab, "boot_time", lambda: 0):
            self.assertEqual(homelab.check_maintenance(self.at(2026, 12, 11, 12, 0, 0)), {})
        homelab.write_state("maintenance.json", {"succeeded": self.at(2026, 12, 9, 4, 5, 0)})
        booted = self.at(2026, 12, 11, 9, 0, 0)  # power was back only after the run
        with patch.object(homelab, "boot_time", lambda: booted):
            self.assertEqual(homelab.check_maintenance(self.at(2026, 12, 11, 12, 0, 0)), {})

    def test_first_watch_starts_the_maintenance_clock(self):
        self.assertEqual(homelab.check_maintenance(1000.0), {})
        self.assertEqual(homelab.read_state("maintenance.json"), {"succeeded": 1000.0})

    def test_update_records_success_and_failure(self):
        with patch.object(homelab, "upgrade_host", lambda: homelab.maintenance_succeeded()):
            homelab.update_host()
        self.assertIn("succeeded", homelab.read_state("maintenance.json"))
        def fail():
            raise RuntimeError("Services did not become ready: papra.service")
        with patch.object(homelab, "upgrade_host", fail), self.assertRaises(RuntimeError):
            homelab.update_host()
        record = homelab.read_state("maintenance.json")
        self.assertEqual(record["error"], "Services did not become ready: papra.service")
        self.assertIn("succeeded", record)

    def test_integrity_check_runs_weekly_and_retries_failures_nightly(self):
        calls = []
        def check(*args, **kwargs):
            calls.append(args)
            if outcome == "fail":
                raise subprocess.CalledProcessError(1, args)
        with patch.object(homelab, "command", check):
            outcome = "ok"
            homelab.verify_backups()
            homelab.verify_backups()  # within the week: skipped
            self.assertEqual(len(calls), 1)
            homelab.write_state("integrity.json", {"checked": 0, "failures": 0})
            outcome = "fail"
            homelab.verify_backups()
            self.assertEqual(homelab.check_integrity(), {})
            homelab.verify_backups()  # a failure retries the next night
            self.assertIn("integrity", homelab.check_integrity())
            outcome = "ok"
            homelab.verify_backups()
            self.assertEqual(homelab.check_integrity(), {})
        self.assertEqual(calls[0], ("restic", "check", "--read-data-subset=5%"))

    def test_recovery_resumes_on_its_own_and_reports_only_failures(self):
        homelab.save_paused_units(["papra.service"])
        with patch.object(homelab, "resume", homelab.clear_paused_units):
            self.assertEqual(homelab.check_recovery(), {})
        self.assertIsNone(homelab.paused_units())
        homelab.save_paused_units(["papra.service"])
        def broken():
            raise RuntimeError("Services did not become ready: papra.service")
        with patch.object(homelab, "resume", broken):
            findings = homelab.check_recovery()
        self.assertIn("papra", findings["recovery"][1])

    def test_full_storage_is_pruned_before_alerting(self):
        usage = iter([95, 80])
        class Stat:
            def __init__(self):
                self.f_flag, self.f_blocks = 0, 100
                self.f_bavail = 100 - next(usage)
        pruned = []
        run = lambda args, **kwargs: pruned.append(args)
        with patch.object(homelab.os, "statvfs", lambda path: Stat()), \
             patch.object(homelab.subprocess, "run", run):
            self.assertEqual(homelab.check_storage({}), {})
        self.assertEqual(pruned, [["podman", "image", "prune", "--all", "--force"]])

    def test_watch_leaves_maintenance_alone_but_still_pings(self):
        pings = []
        with patch.object(homelab, "alert_settings", lambda: {"healthcheck-url": "u"}), \
             patch.object(homelab, "ping_healthcheck", pings.append), \
             patch.object(homelab, "check_units", lambda *a: self.fail("checked during maintenance")), \
             homelab.maintenance():
            homelab.watch()
        self.assertEqual(pings, [{"healthcheck-url": "u"}])

    def test_telegram_failures_never_print_the_token(self):
        def refuse(url, **kwargs):
            raise homelab.urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        settings = {"telegram-bot-token": "123:SECRET", "telegram-chat-id": "1", "healthcheck-url": "x"}
        stderr = io.StringIO()
        with patch.object(homelab.urllib.request, "urlopen", refuse), contextlib.redirect_stderr(stderr):
            self.assertFalse(homelab.send_telegram(settings, "hi"))
        self.assertNotIn("SECRET", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
