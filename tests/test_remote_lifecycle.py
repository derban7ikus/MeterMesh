"""Part 2 remote lifecycle, manifest, transport-boundary, and snapshot gates."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from opencode_usage import snapshot_opencode_database
from remote_lifecycle import (
    ConnectionConfigError,
    ConnectionConfigStore,
    ManifestValidationError,
    RemoteLifecycle,
    RemoteStateStore,
    ReplicaPublisher,
    ReplicaStore,
    SshRsyncTransport,
    TransportError,
    public_connection_status,
    validate_manifest,
)
from remote_replica import export_generation
from remote_worker import import_remote_generation
from unibase import Unibase


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(host_key: str, generation_id: str, root_key: str = "root-a") -> dict:
    return {
        "host_key": host_key,
        "generation_id": generation_id,
        "protocol_version": 1,
        "completed_at": "2026-08-14T12:00:00Z",
        "providers": {
            "codex": {
                "roots": [
                    {
                        "root_key": root_key,
                        "rollouts": [
                            {
                                "path": "sessions/2026/08/rollout-one.jsonl",
                                "size": 0,
                                "sha256": "0" * 64,
                                "model": "gpt-5.5",
                            }
                        ],
                    }
                ]
            }
        },
    }


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = ReplicaStore(Path(self.temp_dir.name) / "replicas")
        self.publisher = ReplicaPublisher(self.store)

    def _candidate(self, generation: str = "generation-one") -> tuple[Path, dict]:
        candidate = self.store.prepare_candidate("remote-box", generation)
        path = candidate / "codex" / "roots" / "root-a" / "sessions" / "2026" / "08" / "rollout-one.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"rollout")
        manifest = _manifest("remote-box", generation)
        manifest["providers"]["codex"]["roots"][0]["rollouts"][0].update(
            size=path.stat().st_size,
            sha256=_sha256(path),
        )
        return candidate, manifest

    def test_publish_validates_files_and_updates_current_atomically(self):
        candidate, manifest = self._candidate()
        published = self.publisher.publish("remote-box", candidate, manifest)
        self.assertEqual(published.generation_id, "generation-one")
        self.assertEqual(self.store.current_generation("remote-box"), "generation-one")
        loaded = self.publisher.load_current("remote-box")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded[1]["host_key"], "remote-box")

    def test_extra_or_tampered_files_never_publish(self):
        candidate, manifest = self._candidate()
        (candidate / "undeclared.txt").write_text("no", encoding="utf-8")
        with self.assertRaises(ManifestValidationError):
            self.publisher.publish("remote-box", candidate, manifest)
        self.assertIsNone(self.store.current_generation("remote-box"))

        candidate, manifest = self._candidate("generation-two")
        candidate_file = candidate / "codex" / "roots" / "root-a" / "sessions" / "2026" / "08" / "rollout-one.jsonl"
        candidate_file.write_bytes(b"tampered")
        with self.assertRaises(ManifestValidationError):
            self.publisher.publish("remote-box", candidate, manifest)
        self.assertIsNone(self.store.current_generation("remote-box"))

    def test_manifest_rejects_path_traversal_and_symlinks(self):
        candidate, manifest = self._candidate()
        rollout = manifest["providers"]["codex"]["roots"][0]["rollouts"][0]
        rollout["path"] = "sessions/../secrets.jsonl"
        with self.assertRaises(ManifestValidationError):
            self.publisher.publish("remote-box", candidate, manifest)
        if hasattr(os, "symlink"):
            candidate, manifest = self._candidate("generation-three")
            link = candidate / "codex" / "roots" / "root-a" / "sessions" / "2026" / "08" / "rollout-link.jsonl"
            link.symlink_to("rollout-one.jsonl")
            with self.assertRaises(ManifestValidationError):
                self.publisher.publish("remote-box", candidate, manifest)


class OwnerConfigAndStateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.config_path = Path(self.temp_dir.name) / "remote-connections.json"
        self.store = ConnectionConfigStore(self.config_path)

    def test_connection_config_is_owner_only_and_public_status_has_no_address(self):
        self.store.set("remote-box", {"address": "workstation.example", "user": "meter", "port": 22})
        self.assertEqual(self.store.get("remote-box")["address"], "workstation.example")
        self.assertEqual(self.config_path.stat().st_mode & 0o077, 0)
        public = public_connection_status(self.store, "remote-box")
        self.assertEqual(public, {"configured": True, "transport": "ssh-rsync"})
        self.config_path.chmod(0o644)
        with self.assertRaises(ConnectionConfigError):
            self.store.get("remote-box")

    def test_credentials_are_not_accepted_in_connection_config(self):
        with self.assertRaises(ConnectionConfigError):
            self.store.set("remote-box", {"address": "host", "user": "meter", "password": "secret"})


class TransportAndExporterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_source_export_includes_state_registered_additional_profile(self):
        default_root = self.root / "codex"
        work_root = self.root / "codex-work"
        default_file = default_root / "sessions" / "2026" / "rollout-default.jsonl"
        work_file = work_root / "sessions" / "2026" / "rollout-work.jsonl"
        default_file.parent.mkdir(parents=True)
        work_file.parent.mkdir(parents=True)
        default_file.write_text("{}\n", encoding="utf-8")
        work_file.write_text("{}\n", encoding="utf-8")
        state_db = self.root / "state_5.sqlite"
        with sqlite3.connect(state_db) as connection:
            connection.execute("create table threads(rollout_path text, model text)")
            connection.executemany(
                "insert into threads values (?, ?)",
                [(str(default_file), "gpt-default"), (str(work_file), "gpt-work")],
            )
        output = self.root / "generation"
        manifest = export_generation(
            host_key="remote-box",
            output=output,
            codex_root=default_root,
            state_db=state_db,
        )
        entries = validate_manifest(manifest, output, expected_host_key="remote-box", require_manifest_file=True)
        self.assertEqual(len(entries), 2)
        self.assertEqual(
            sorted(item["model"] for root in manifest["providers"]["codex"]["roots"] for item in root["rollouts"]),
            ["gpt-default", "gpt-work"],
        )
        self.assertTrue(all(path.is_file() for path in (output / key for key in entries)))
        self.assertNotIn(str(state_db), (output / "manifest.json").read_text(encoding="utf-8"))

    def test_ssh_transport_failure_does_not_expose_command(self):
        commands = []

        def runner(command, **_kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 23, "password=secret", "host details")

        transport = SshRsyncTransport(runner=runner)
        with self.assertRaisesRegex(TransportError, "exit code 23"):
            transport.sync(
                "remote-box",
                {"address": "workstation.example", "user": "meter", "port": 22},
                self.root / "candidate",
            )
        self.assertTrue(commands)
        self.assertTrue(all("password=secret" not in " ".join(command) for command in commands))


class RefreshLifecycleTests(unittest.TestCase):
    class FakeTransport:
        def __init__(self):
            self.calls = 0

        def sync(self, host_key, config, candidate, previous_generation=None):
            self.calls += 1
            generation = f"generation-{self.calls}"
            path = candidate / "codex" / "roots" / "root-a" / "sessions" / "2026" / "08" / "rollout-one.jsonl"
            path.parent.mkdir(parents=True)
            path.write_bytes(f"{self.calls}".encode())
            manifest = _manifest(host_key, generation)
            manifest["providers"]["codex"]["roots"][0]["rollouts"][0].update(
                size=path.stat().st_size,
                sha256=_sha256(path),
            )
            (candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.transport = self.FakeTransport()
        self.lifecycle = RemoteLifecycle(
            root / "unibase.sqlite3",
            replica_root=root / "replicas",
            connection_store=ConnectionConfigStore(root / "connections.json"),
            state_store=RemoteStateStore(root / "state.json"),
            transport=self.transport,
            importer=lambda host, generation, manifest: {"indexed": manifest["generation_id"]},
        )
        self.lifecycle.configure_host("remote-box", {"address": "host", "user": "meter"})

    def test_successful_refresh_keeps_previous_generation_and_state(self):
        first = self.lifecycle.refresh_host("remote-box")
        self.assertEqual(first["status"], "ready")
        second = self.lifecycle.refresh_host("remote-box")
        self.assertEqual(second["status"], "ready")
        self.assertEqual(second["last_successful_generation"], "generation-2")
        self.assertEqual(self.lifecycle.store.current_generation("remote-box"), "generation-2")
        self.assertTrue(self.lifecycle.store.generation_path("remote-box", "generation-1").is_dir())

    def test_import_failure_repoints_current_to_previous(self):
        self.lifecycle.refresh_host("remote-box")
        self.lifecycle.importer = lambda host, generation, manifest: (_ for _ in ()).throw(RuntimeError("blocked"))
        failed = self.lifecycle.refresh_host("remote-box")
        self.assertEqual(failed["status"], "error")
        self.assertEqual(self.lifecycle.store.current_generation("remote-box"), "generation-1")
        self.assertIn("blocked", failed["error"])

    def test_disconnect_retains_replica_but_forget_removes_host_data(self):
        self.lifecycle.refresh_host("remote-box")
        disconnected = self.lifecycle.disconnect("remote-box")
        self.assertEqual(disconnected["status"], "disconnected")
        self.assertTrue(self.lifecycle.store.host_root("remote-box").is_dir())
        self.assertEqual(self.lifecycle.refresh_host("remote-box")["status"], "disconnected")
        self.lifecycle.forget("remote-box")
        self.assertFalse(self.lifecycle.store.host_root("remote-box").exists())
        self.assertEqual([row["host_key"] for row in self.lifecycle.database.hosts()], ["local"])
        self.assertNotIn("remote-box", self.lifecycle.connections.hosts())


class SnapshotAndImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_opencode_snapshot_is_standalone_and_has_no_wal_sidecars(self):
        source = self.root / "opencode.db"
        with sqlite3.connect(source) as connection:
            connection.execute("create table message(id text primary key, data text)")
            connection.execute("insert into message values ('m1', '{}')")
        target = self.root / "snapshot" / "opencode.db"
        snapshot_opencode_database(source, target)
        self.assertTrue(target.is_file())
        self.assertFalse(target.with_name("opencode.db-wal").exists())
        with sqlite3.connect(target) as connection:
            self.assertEqual(connection.execute("select count(*) from message").fetchone()[0], 1)

    def test_remote_codex_generation_import_is_host_scoped(self):
        database_path = self.root / "unibase.sqlite3"
        generation = self.root / "generation"
        rollout = generation / "codex" / "roots" / "root-a" / "sessions" / "2026" / "08" / "rollout-one.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "session-1", "model": "gpt-5.5"}})
            + "\n"
            + json.dumps({
                "type": "event_msg",
                "timestamp": "2026-08-14T12:00:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 10, "cached_input_tokens": 2, "output_tokens": 3, "reasoning_output_tokens": 0}},
                    "rate_limits": {},
                },
            })
            + "\n",
            encoding="utf-8",
        )
        manifest = _manifest("remote-box", "generation-one")
        manifest["providers"]["codex"]["roots"][0]["rollouts"][0].update(
            size=rollout.stat().st_size,
            sha256=_sha256(rollout),
        )
        (generation / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        result = import_remote_generation(database_path, "remote-box", generation, manifest)
        self.assertEqual(result["sources"], 1)
        database = Unibase(database_path, migrate=False)
        rows = database.active_event_rows("codex")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["host_key"], "remote-box")
        database.forget_host("remote-box")
        self.assertEqual(database.active_event_rows("all"), [])


if __name__ == "__main__":
    unittest.main()
