"""Backup safety checks using temporary files; no Docker, network or NAS access."""

import argparse
import datetime
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("backup", Path(__file__).with_name("backup.py"))
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)
ROOT = Path(__file__).parents[1]


class BackupTests(unittest.TestCase):
    def config(self, root):
        return argparse.Namespace(container="test-caddy", data_volume="test-data",
                                  config_volume="test-config", source="nas.example.net:/backups",
                                  destination=root / "nas", staging=root / "staging",
                                  repo=root / "repo", tls_host="service.example.test")

    def test_local_config_infers_repo_and_installed_snapshot_preserves_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "backup.config.json"
            source.write_text((ROOT / "backup.config.json.example").read_text())
            config = backup.load_config(source)
            self.assertEqual(config.repo, root)
            installed = root / "installed.json"
            backup.write_config(installed, config)
            self.assertEqual(backup.load_config(installed), config)
            self.assertEqual(installed.stat().st_mode & 0o777, 0o600)

    def test_rejects_invalid_config(self):
        original = json.loads((ROOT / "backup.config.json.example").read_text())
        for settings in ({}, dict(original, unexpected="bad"), dict(original, staging="relative"),
                         dict(original, destination="/"), dict(original, tls_host="https://bad/"),
                         dict(original, config_volume=original["data_volume"]),
                         dict(original, destination=original["staging"]),
                         dict(original, staging="/var/lib/caddy-backup", destination="/var/lib")):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "backup.config.json"
                path.write_text(json.dumps(settings))
                with self.assertRaises(ValueError):
                    backup.load_config(path)

    def test_git_status_cannot_refresh_root_owned_index(self):
        with patch.object(backup, "run", return_value="") as run:
            backup.git(Path("/repo"), "status", "--porcelain")
        self.assertEqual(run.call_args.args[:3], ("git", "--no-optional-locks", "-c"))

    def test_check_mode_does_not_capture_or_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(Path(temp))
            with patch.object(backup.sys, "argv", ["backup", "--check"]), \
                    patch.object(backup.os, "geteuid", return_value=0), \
                    patch.object(backup, "load_config", return_value=config), \
                    patch.object(backup, "preflight", return_value=({}, {}, Path("/ca"))), \
                    patch.object(backup, "check_proxy"), patch.object(backup, "backup") as capture:
                old = os.umask(0o077)
                try:
                    backup.main()
                finally:
                    os.umask(old)
                capture.assert_not_called()

    def test_nfs_verification_rejects_local_autofs_wrong_share_and_subdirectory(self):
        for source, kind, target in (("/dev/sda", "ext4", "/mnt/backups"),
                                     ("systemd-1", "autofs", "/mnt/backups"),
                                     ("nas:/wrong", "nfs4", "/mnt/backups"),
                                     ("nas:/right", "nfs4", "/mnt")):
            listing = {"filesystems": [{"source": source, "fstype": kind, "target": target}]}
            with self.subTest(kind=kind, source=source), \
                    patch.object(backup, "run", side_effect=["", json.dumps(listing)]):
                with self.assertRaises(RuntimeError):
                    backup.check_mount(Path("/mnt/backups"), "nas:/right")

    def test_nfs_verification_accepts_exact_share(self):
        listing = {"filesystems": [{"source": "nas:/right", "fstype": "nfs4", "target": "/mnt/backups"}]}
        with patch.object(backup, "run", side_effect=["", json.dumps(listing)]):
            backup.check_mount(Path("/mnt/backups"), "nas:/right")

    def test_mount_contract_requires_both_volumes_and_rejects_extra_secret_mount(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = self.config(root)
            config.repo.mkdir()
            data, generated = root / "data", root / "config"
            data.mkdir()
            generated.mkdir()
            mounts = [
                {"Type": "volume", "Name": "test-data", "Source": str(data), "Destination": "/data"},
                {"Type": "volume", "Name": "test-config", "Source": str(generated), "Destination": "/config"},
                {"Type": "bind", "Source": str(config.repo / "Caddyfile"), "Destination": "/etc/caddy/Caddyfile"},
            ]
            self.assertEqual(backup.volume_paths(config, {"Mounts": mounts}), {"/data": data, "/config": generated})
            for invalid in (mounts[:-1], mounts[1:], mounts + [
                    {"Type": "bind", "Source": "/secrets", "Destination": "/run/secrets"}]):
                with self.assertRaises(RuntimeError):
                    backup.volume_paths(config, {"Mounts": invalid})

    def test_capture_always_restarts_on_stop_timeout_archive_failure_or_kill(self):
        for failure in ("stop", "tar", "killed"):
            calls = []

            def fake_run(*args, **kwargs):
                calls.append(args)
                if failure == "stop" and args[:2] == ("docker", "stop"):
                    raise subprocess.TimeoutExpired(args, 60)
                if failure == "tar" and args[0] == "tar":
                    raise RuntimeError("archive failed")
                return ""

            with self.subTest(failure=failure), patch.object(backup, "run", side_effect=fake_run), \
                    patch.object(backup, "inspect", return_value={"State": {
                        "Running": False, "ExitCode": 137 if failure == "killed" else 0}}):
                with self.assertRaises((RuntimeError, subprocess.TimeoutExpired)):
                    backup.capture(self.config(Path("/test")), {"/data": Path("/data"), "/config": Path("/config")}, Path("/local"))
            self.assertEqual(calls[-1], ("docker", "start", "test-caddy"))

    def test_preflight_needs_no_env_or_secrets_and_rejects_other_writers_or_bad_nfs(self):
        for failure in (None, "other-writer", "nfs"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                config = self.config(root)
                for p in (config.repo, config.destination, config.staging):
                    p.mkdir()
                (config.repo / "Caddyfile").write_text("fixture")
                data, generated = root / "data", root / "config"
                generated.mkdir()
                ca = data / "caddy/pki/authorities/local/root.crt"
                ca.parent.mkdir(parents=True)
                ca.write_text("fixture")

                def fake_run(*args, **kwargs):
                    if args[:2] == ("docker", "ps"):
                        return "test-caddy\nother-container" if failure == "other-writer" else "test-caddy"
                    if args[0] == "findmnt":
                        return json.dumps({"filesystems": [{"fstype": "ext4"}]})
                    if args[0] == "du":
                        return "100 fixture"
                    return ""

                with patch.object(backup.shutil, "which", return_value="/fixture/tool"), \
                        patch.object(backup, "git", return_value="fixture"), \
                        patch.object(backup, "inspect", return_value={"State": {"Running": True}}), \
                        patch.object(backup, "volume_paths", return_value={"/data": data, "/config": generated}), \
                        patch.object(backup, "run", side_effect=fake_run) as run, \
                        patch.object(backup, "check_mount", side_effect=RuntimeError("wrong NFS") if failure == "nfs" else None):
                    if failure:
                        with self.assertRaises(RuntimeError):
                            backup.preflight(config)
                    else:
                        self.assertEqual(backup.preflight(config)[2], ca)
                    self.assertFalse(any(c.args[:2] == ("docker", "stop") for c in run.call_args_list))
                self.assertFalse((config.repo / ".env").exists())
                self.assertFalse((config.repo / ".secrets").exists())

    def test_failed_post_capture_health_check_never_publishes_or_deletes_local_set(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(Path(temp))
            config.staging.mkdir()
            ca = Path(temp) / "root.crt"
            ca.write_text("fixture")
            state = {"Config": {"Image": "example/caddy:test"}, "Image": "sha256:fixture"}
            with patch.object(backup, "git", return_value="fixture"), \
                    patch.object(backup, "run", return_value="[]"), \
                    patch.object(backup, "capture"), \
                    patch.object(backup, "check_proxy", side_effect=RuntimeError("TLS check failed")), \
                    patch.object(backup, "publish") as publish:
                with self.assertRaises(RuntimeError):
                    backup.backup(config, state, {}, ca)
                publish.assert_not_called()
            self.assertEqual(len(list(config.staging.iterdir())), 1)

    def test_health_checks_verify_ca_and_bypass_dns_and_environment_proxy(self):
        state = {"HostConfig": {"PortBindings": {
            "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "80"}],
            "8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "443"}],
        }}}
        with patch.object(backup, "run", side_effect=["ok", "502"]) as run:
            backup.check_proxy(self.config(Path("/test")), state, Path("/ca/root.crt"))
        args = run.call_args.args
        self.assertIn("--cacert", args)
        self.assertIn("--noproxy", args)
        self.assertIn("service.example.test:443:127.0.0.1", args)
        self.assertNotIn("-k", args)
        self.assertNotIn("--insecure", args)

    def test_publish_verifies_then_marks_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            local, destination = Path(temp) / "set", Path(temp) / "nas"
            local.mkdir()
            destination.mkdir()
            (local / "archive").write_bytes(b"fixture")
            with patch.object(backup, "check_mount"):
                final = backup.publish(local, destination, "nas:/backups")
            self.assertEqual((final / "archive").read_bytes(), b"fixture")
            self.assertFalse((destination / ".set.partial").exists())

    def test_checksum_failure_preserves_local_and_never_publishes_completed_set(self):
        with tempfile.TemporaryDirectory() as temp:
            local, destination = Path(temp) / "set", Path(temp) / "nas"
            local.mkdir()
            destination.mkdir()
            (local / "archive").write_bytes(b"fixture")
            with patch.object(backup, "check_mount"), patch.object(backup, "digest", side_effect=["one", "two"]):
                with self.assertRaises(RuntimeError):
                    backup.publish(local, destination, "nas:/backups")
            self.assertTrue(local.exists())
            self.assertFalse((destination / "set").exists())

    def test_full_recovery_set_captures_only_caddyfile_and_both_volumes(self):
        # Exercise real tar/compression/checksums, faking only Docker and NAS discovery.
        if "GNU tar" not in subprocess.check_output(["tar", "--version"], text=True):
            self.skipTest("Archive smoke test requires GNU tar (the deployment platform)")
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(Path(temp))
            for p in (config.repo, config.staging, config.destination):
                p.mkdir()
            (config.repo / "Caddyfile").write_text("service.example.test { tls internal }\n")
            (config.repo / ".env").write_text("NOT_IN_SCOPE=yes\n")
            (config.repo / ".secrets").mkdir()
            (config.repo / ".secrets/extra").write_text("not in scope")
            data, generated = Path(temp) / "data", Path(temp) / "config"
            data.mkdir()
            generated.mkdir()
            ca = data / "root.crt"
            ca.write_text("fixture CA identity")
            key = data / "root.key"
            key.write_text("fixture private key")
            key.chmod(0o600)
            (generated / "autosave.json").write_text("{}")
            state = {"Config": {"Image": "example/caddy:test"}, "Image": "sha256:fixture"}
            real_run = backup.run
            events = []

            def fake_run(*args, **kwargs):
                events.append(args[:2])
                if args[:3] == ("docker", "image", "inspect"):
                    return "[]"
                if args[0] == "docker":
                    return ""
                return real_run(*args, **kwargs)

            old = os.umask(0o077)
            try:
                with patch.object(backup, "run", side_effect=fake_run), \
                        patch.object(backup, "inspect", return_value={"State": {"Running": False, "ExitCode": 0}}), \
                        patch.object(backup, "git", return_value="fixture"), \
                        patch.object(backup, "check_mount"), patch.object(backup, "check_proxy"):
                    backup.backup(config, state, {"/data": data, "/config": generated}, ca)
            finally:
                os.umask(old)
            final, = config.destination.iterdir()
            self.assertEqual({p.name for p in final.iterdir()}, {
                "config.tar.gz", "caddy-data.tar.gz", "caddy-config.tar.gz", "manifest.json", "SHA256SUMS"})
            with tarfile.open(final / "config.tar.gz") as archive:
                self.assertEqual(archive.getnames(), ["Caddyfile"])
            with tarfile.open(final / "caddy-data.tar.gz") as archive:
                self.assertEqual(archive.extractfile("./root.key").read(), b"fixture private key")
                self.assertEqual(archive.getmember("./root.key").mode & 0o777, 0o600)
            manifest = json.loads((final / "manifest.json").read_text())
            self.assertEqual(manifest["internal_root_ca_pem_sha256"], backup.digest(ca))
            for line in (final / "SHA256SUMS").read_text().splitlines():
                expected, name = line.split("  ", 1)
                self.assertEqual(backup.digest(final / name), expected)
            self.assertLess(events.index(("docker", "start")), max(i for i, v in enumerate(events) if v == ("tar", "-tzf")))
            self.assertEqual(list(config.staging.iterdir()), [])



    @staticmethod
    def make_set(root, config, when, suffix="abcdefgh", hostname="caddy-01", source=None):
        stamp = when.strftime("%Y%m%dT%H%M%SZ")
        target = root / f"{stamp}-{suffix}"
        target.mkdir()
        settings = {"data_volume": config.data_volume, "config_volume": config.config_volume,
                    "source": source or config.source}
        (target / "manifest.json").write_text(json.dumps({"schema_version": 1, "hostname": hostname,
                                                        "backup_config": settings, "created_utc": stamp}))
        for name in ("config.tar.gz", "caddy-data.tar.gz", "caddy-config.tar.gz"):
            (target / name).write_text("fixture")
        (target / "SHA256SUMS").write_text("".join(
            f"{'a' * 64}  {name}\n" for name in sorted(backup.CHECKED_FILES)))
        return target

    def test_retention_dry_run_preserves_all_and_lists_oldest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = self.config(root)
            config.destination.mkdir()
            base = datetime.datetime(2026, 1, 1)
            sets = [self.make_set(config.destination, config, base + datetime.timedelta(days=n)) for n in range(33)]
            with patch.object(backup, "check_mount"), patch("builtins.print") as output:
                self.assertEqual(backup.retention(config, dry_run=True), (33, 3))
            self.assertTrue(all(p.exists() for p in sets))
            printed = " ".join(str(call) for call in output.call_args_list)
            self.assertTrue(all(p.name in printed for p in sets[:3]))
            self.assertNotIn(sets[3].name, printed)

    def test_retention_keeps_30_across_hostname_change_and_ignores_others(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = self.config(root)
            config.destination.mkdir()
            base = datetime.datetime(2026, 1, 1)
            sets = [self.make_set(config.destination, config, base + datetime.timedelta(days=n),
                                  hostname="caddy" if n < 5 else "caddy-01") for n in range(33)]
            partial = config.destination / ".20270101T000000Z-abcdefgh.partial"
            partial.mkdir()
            foreign = self.make_set(config.destination, config, base + datetime.timedelta(days=40), source="nas:/other")
            malformed = self.make_set(config.destination, config, base + datetime.timedelta(days=41))
            (malformed / "SHA256SUMS").write_text("broken")
            extra = self.make_set(config.destination, config, base + datetime.timedelta(days=42))
            (extra / "extra").write_text("keep")
            linked = config.destination / "20270101T000000Z-abcdefgh"
            linked.symlink_to(sets[0], target_is_directory=True)
            with patch.object(backup, "check_mount"):
                self.assertEqual(backup.retention(config, published=sets[-1]), (33, 3))
            self.assertTrue(all(not p.exists() for p in sets[:3]))
            self.assertTrue(all(p.exists() for p in sets[3:]))
            self.assertTrue(partial.exists() and foreign.exists() and malformed.exists() and extra.exists())
            self.assertTrue(linked.is_symlink())

    def test_retention_preserves_sets_below_limit_and_refuses_clock_reversal(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(Path(temp))
            config.destination.mkdir()
            old = self.make_set(config.destination, config, datetime.datetime(2020, 1, 1))
            with patch.object(backup, "check_mount"):
                self.assertEqual(backup.retention(config, published=old), (1, 0))
                future = self.make_set(config.destination, config, datetime.datetime(2030, 1, 1))
                with self.assertRaisesRegex(RuntimeError, "newer"):
                    backup.retention(config, published=old)
            self.assertTrue(old.exists() and future.exists())

    def test_retention_dry_run_checks_mount_without_stopping_caddy(self):
        with tempfile.TemporaryDirectory() as temp:
            config = self.config(Path(temp))
            with patch.object(backup.sys, "argv", ["backup", "--retention-dry-run"]), \
                    patch.object(backup.os, "geteuid", return_value=0), \
                    patch.object(backup, "load_config", return_value=config), \
                    patch.object(backup, "retention") as retain, patch.object(backup, "backup") as capture, \
                    patch.object(backup, "preflight") as preflight:
                backup.main()
            retain.assert_called_once_with(config, dry_run=True)
            capture.assert_not_called()
            preflight.assert_not_called()
            with patch.object(backup, "check_mount", side_effect=RuntimeError("wrong mount")):
                with self.assertRaisesRegex(RuntimeError, "wrong mount"):
                    backup.retention(config)

    def test_retention_runs_only_after_successful_publication(self):
        for fail in (True, False):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temp:
                config = self.config(Path(temp))
                config.staging.mkdir()
                ca = Path(temp) / "ca.crt"
                ca.write_text("fixture")
                final = config.destination / "completed"
                state = {"Config": {"Image": "test-image"}, "Image": "test-id"}
                with patch.object(backup, "git", return_value="fixture"), \
                        patch.object(backup, "run", return_value="[]"), \
                        patch.object(backup, "capture"), patch.object(backup, "check_proxy"), \
                        patch.object(backup, "publish", return_value=final,
                                     side_effect=RuntimeError("publication failed") if fail else None), \
                        patch.object(backup, "retention") as retain:
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "publication failed"):
                            backup.backup(config, state, {}, ca)
                        retain.assert_not_called()
                    else:
                        backup.backup(config, state, {}, ca)
                        retain.assert_called_once_with(config, published=final)


if __name__ == "__main__":
    unittest.main()
