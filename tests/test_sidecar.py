"""PR3 owner enrollment and sidecar command-boundary gates."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from remote_lifecycle import (
    ConnectionConfigError,
    enroll_authorized_key,
    enroll_known_host,
    generate_remote_identity_key,
)


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_key_generation_is_per_host_and_owner_only(self):
        first = generate_remote_identity_key("travel-box", self.root / "keys" / "travel-box" / "id_ed25519")
        second = generate_remote_identity_key("office-box", self.root / "keys" / "office-box" / "id_ed25519")
        self.assertNotEqual(first["public_key"], second["public_key"])
        self.assertEqual(stat.S_IMODE(Path(first["identity_file"]).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(first["public_key_file"]).stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.root / "keys" / "travel-box").stat().st_mode), 0o700)
        repeat = generate_remote_identity_key("travel-box", self.root / "keys" / "travel-box" / "id_ed25519")
        self.assertEqual(first["public_key"], repeat["public_key"])

    def test_authorized_key_enrollment_is_idempotent_and_restricted(self):
        identity = generate_remote_identity_key("travel-box", self.root / "id_ed25519")
        authorized = self.root / "authorized_keys"
        enroll_authorized_key(identity["public_key"], authorized)
        enroll_authorized_key(identity["public_key"], authorized)
        lines = authorized.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("no-agent-forwarding,no-port-forwarding,no-X11-forwarding,no-pty ssh-ed25519 "))
        self.assertEqual(stat.S_IMODE(authorized.stat().st_mode), 0o600)

    def test_known_host_enrollment_requires_explicit_trust_and_rejects_changes(self):
        known_hosts = self.root / "known_hosts"
        scan = subprocess.CompletedProcess(
            ["ssh-keyscan"], 0, "[example.test]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKey\n", ""
        )
        with self.assertRaises(ConnectionConfigError):
            enroll_known_host("example.test", 2222, known_hosts)
        with patch("remote_lifecycle._run_enrollment_command", return_value=scan):
            enroll_known_host("example.test", 2222, known_hosts, accept_new_host_key=True)
        self.assertIn("[example.test]:2222 ssh-ed25519", known_hosts.read_text(encoding="utf-8"))
        changed = subprocess.CompletedProcess(
            ["ssh-keyscan"], 0, "[example.test]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIChangedKey\n", ""
        )
        with patch("remote_lifecycle._run_enrollment_command", return_value=changed):
            with self.assertRaisesRegex(ConnectionConfigError, "changed"):
                enroll_known_host("example.test", 2222, known_hosts, accept_new_host_key=True)


class SidecarCommandTests(unittest.TestCase):
    def test_interactive_and_unrelated_commands_are_rejected(self):
        environment = {
            **os.environ,
            "SSH_ORIGINAL_COMMAND": "id",
            "METERMESH_SIDECAR_HOST_KEY": "travel-box",
            "METERMESH_SIDECAR_WORK_DIR": "/tmp/metermesh",
        }
        result = subprocess.run(
            ["python3", "docker/sidecar/command.py"],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 126)
        self.assertIn("not in the replica protocol", result.stderr)

    def test_export_output_and_cleanup_are_generation_scoped(self):
        environment = {
            **os.environ,
            "METERMESH_SIDECAR_HOST_KEY": "travel-box",
            "METERMESH_SIDECAR_WORK_DIR": "/tmp/metermesh",
            "METERMESH_REMOTE_CODEX_ROOT": "/srv/.codex",
        }
        valid = "/tmp/metermesh/.metermesh-travel-box-0123456789abcdef0123456789abcdef"
        for command in (
            f"python3 -m remote_replica export --host-key travel-box --output {valid} --codex-root /srv/.codex",
            f"rm -rf -- {valid}",
        ):
            result = subprocess.run(
                ["python3", "docker/sidecar/command.py"],
                env={**environment, "SSH_ORIGINAL_COMMAND": command},
                capture_output=True,
                text=True,
                check=False,
            )
            # The boundary accepts the command and then the underlying program
            # may fail because this unit test does not create a source/output.
            self.assertNotEqual(result.returncode, 126, command)
        invalid = subprocess.run(
            ["python3", "docker/sidecar/command.py"],
            env={**environment, "SSH_ORIGINAL_COMMAND": f"rm -rf -- /tmp/metermesh/../outside"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(invalid.returncode, 126)


if __name__ == "__main__":
    unittest.main()
