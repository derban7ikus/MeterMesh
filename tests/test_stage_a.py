"""Focused gates for the remaining Stage-A profile lifecycle work."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_usage
import dashboard_api
import multihost_fixture
import schema11
import unibase


def _usage(input_tokens: int) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": 0,
        "output_tokens": 1,
        "reasoning_output_tokens": 0,
        "total_tokens": input_tokens + 1,
    }


def _rollout(session_id: str, input_tokens: int) -> list[dict]:
    return [
        {
            "timestamp": "2026-08-13T12:00:00Z",
            "type": "session_meta",
            "payload": {"type": "session_meta", "id": session_id, "model": "gpt-test"},
        },
        {
            "timestamp": "2026-08-13T12:01:00Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": _usage(input_tokens)},
                "rate_limits": {"used": input_tokens},
            },
        },
    ]


def _write_rollout(path: Path, session_id: str, input_tokens: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in _rollout(session_id, input_tokens)), encoding="utf-8")


def _write_state(path: Path, rows: list[tuple[str, str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("drop table if exists threads")
        conn.execute("create table threads (id text primary key, rollout_path text, model text)")
        conn.executemany("insert into threads values (?, ?, ?)", rows)


class PendingExternalCodexTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.codex_root = self.root / ".codex"
        self.state_path = self.codex_root / "state_5.sqlite"
        self.database = unibase.Unibase(self.root / "metermesh" / "unibase.sqlite3")
        self.source = unibase.DiscoveredSource(
            "codex-live", "codex", "live", self.codex_root, "live", "Live Codex",
            True, 1000, None, None, "not_indexed",
        )
        self.database.register_source(self.source)

    def import_source(self):
        return codex_usage.import_codex_source(
            self.database,
            self.database.sources("codex")[0],
            state_path=self.state_path,
        )

    def test_unproven_new_external_file_is_pending_without_index_rows(self):
        default_path = self.codex_root / "sessions" / "default" / "rollout-default.jsonl"
        external_path = self.root / ".codex-work" / "sessions" / "work" / "rollout-work.jsonl"
        _write_rollout(default_path, "default", 5)
        _write_rollout(external_path, "work", 7)
        _write_state(self.state_path, [
            ("default", str(default_path), "gpt-default"),
            ("work", str(external_path), "gpt-work"),
            # One unusable row makes the inventory incomplete. The valid new
            # external row must not fall back into the default profile.
            ("broken", "relative/rollout-broken.jsonl", "gpt-broken"),
        ])

        result = self.import_source()

        self.assertEqual(result["pending_external_files"], 1)
        self.assertEqual(len(self.database.active_event_rows("codex")), 1)
        self.assertEqual(
            self.database.source_file_keys("codex-live"),
            {"file:" + unibase.stable_id("codex", "source-file", "sessions/default/rollout-default.jsonl")},
        )
        self.assertEqual(self.database.codex_subtree_bindings(), {})
        source = self.database.sources("codex")[0]
        self.assertTrue(source["stale"])
        self.assertEqual(source["discovery_status"], "error")
        self.assertIn("pending", source["error"])
        self.assertNotIn(str(self.root), source["error"])

    def test_pending_external_file_does_not_change_committed_external_projection(self):
        default_path = self.codex_root / "sessions" / "default" / "rollout-default.jsonl"
        existing_external = self.root / ".codex-work" / "sessions" / "work" / "rollout-existing.jsonl"
        new_external = self.root / ".codex-next" / "sessions" / "next" / "rollout-new.jsonl"
        _write_rollout(default_path, "default", 5)
        _write_rollout(existing_external, "existing", 7)
        _write_rollout(new_external, "new", 11)
        _write_state(self.state_path, [
            ("default", str(default_path), "gpt-default"),
            ("existing", str(existing_external), "gpt-existing"),
        ])
        self.import_source()
        before = self.database.active_event_rows("codex")
        before_files = self.database.source_file_keys("codex-live")

        _write_state(self.state_path, [
            ("default", str(default_path), "gpt-default"),
            ("existing", str(existing_external), "gpt-existing"),
            ("new", str(new_external), "gpt-new"),
            ("broken", "not/absolute/rollout-broken.jsonl", "gpt-broken"),
        ])
        result = self.import_source()

        # The new rollout is pending, while the already-proven external
        # subtree remains admissible. Pending is per external rollout; it must
        # not stop deterministic default-profile imports or known history.
        self.assertEqual(result["pending_external_files"], 1)
        self.assertEqual(self.database.active_event_rows("codex"), before)
        self.assertEqual(self.database.source_file_keys("codex-live"), before_files)
        self.assertNotIn(".codex-next", " ".join(self.database.source_file_keys("codex-live")))

    def test_incomplete_inventory_keeps_default_profile_imports_usable(self):
        default_path = self.codex_root / "sessions" / "default" / "rollout-default.jsonl"
        existing_external = self.root / ".codex-work" / "sessions" / "work" / "rollout-existing.jsonl"
        _write_rollout(default_path, "default", 5)
        _write_rollout(existing_external, "existing", 7)
        _write_state(self.state_path, [
            ("default", str(default_path), "gpt-default"),
            ("existing", str(existing_external), "gpt-existing"),
        ])
        self.import_source()
        before = self.database.active_event_rows("codex")

        # The deterministic default file changed, but the live inventory is
        # now incomplete. Its `file:` identity is still unambiguous, so local
        # usage remains usable while the invalid external row is pending.
        _write_rollout(default_path, "default", 17)
        _write_state(self.state_path, [
            ("default", str(default_path), "gpt-default"),
            ("existing", str(existing_external), "gpt-existing"),
            ("broken", "not/absolute/rollout-broken.jsonl", "gpt-broken"),
        ])
        result = self.import_source()

        self.assertEqual(result["scanned_files"], 1)
        self.assertEqual(result["pending_external_files"], 0)
        self.assertNotEqual(self.database.active_event_rows("codex"), before)
        self.assertEqual(
            {row["input_tokens"] for row in self.database.active_event_rows("codex")},
            {17, 7},
        )
        self.assertTrue(self.database.sources("codex")[0]["stale"])


class ProvenBindingRetentionTests(unittest.TestCase):
    def test_missing_state_survives_restart_and_full_reindex(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        fixture = multihost_fixture.build_fixture(Path(temp_dir.name))
        database = unibase.Unibase(fixture.unibase_path)
        collision_key = multihost_fixture.collision_event_key()
        with database.connect(readonly=True) as conn:
            collision_rows = conn.execute(
                "select profile_key, event_key from active_events"
                " where provider = 'codex' and event_key = ? order by profile_key",
                (collision_key,),
            ).fetchall()
            retained_blobs = {
                (row["content_hash"], int(row["size"]))
                for row in conn.execute(
                    "select content_hash, size from source_files where source_id in "
                    "(select source_id from sources where provider = 'codex') "
                    "and relative_path like 'external:%'"
                ).fetchall()
                if row["content_hash"]
            }
        before = {
            "active": len(database.active_event_rows("codex")),
            "collision": [tuple(row) for row in collision_rows],
            "revision": database.binding_revision(),
        }
        fixture.state_path.unlink()

        # Reopen/restart: discovery is unavailable, but committed proven
        # bindings and the active projection remain unchanged.
        reopened = unibase.Unibase(fixture.unibase_path)
        live = next(source for source in reopened.sources("codex") if source["kind"] == "live")
        dashboard_api.import_registered_source(reopened, live, codex_state_db=fixture.state_path)
        self.assertEqual(len(reopened.active_event_rows("codex")), before["active"])
        self.assertEqual(reopened.binding_revision(), before["revision"])

        # Full reindex uses the retained occurrence-backed external history;
        # missing state is not treated as an empty profile.
        operation_id = reopened.create_operation("reset")
        dashboard_api.reset_worker(
            fixture.unibase_path,
            operation_id,
            codex_state_db=fixture.state_path,
        )
        operation = reopened.operation_status(operation_id)["operation"]
        self.assertEqual(operation["state"], "succeeded")
        after = unibase.Unibase(fixture.unibase_path)
        self.assertEqual(len(after.active_event_rows("codex")), before["active"])
        with after.connect(readonly=True) as conn:
            collision = [
                tuple(row)
                for row in conn.execute(
                    "select profile_key, event_key from active_events"
                    " where provider = 'codex' and event_key = ? order by profile_key",
                    (collision_key,),
                ).fetchall()
            ]
        self.assertEqual(collision, before["collision"])
        self.assertEqual(after.binding_revision(), before["revision"])
        self.assertTrue(all(
            row["binding_status"] == unibase.BINDING_PROVEN
            for row in after.codex_subtree_bindings().values()
        ))
        with after.connect(readonly=True) as conn:
            self.assertTrue(retained_blobs)
            self.assertEqual(
                len(retained_blobs),
                int(conn.execute(
                    "select count(*) from content_blobs where (sha256, size) in "
                    "(" + ",".join("(?, ?)" for _ in retained_blobs) + ")",
                    [value for pair in sorted(retained_blobs) for value in pair],
                ).fetchone()[0]),
            )


class StagingEpochTests(unittest.TestCase):
    def _run_stale_publication(self, field: str):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        path = root / "metermesh" / "unibase.sqlite3"
        database = unibase.Unibase(path)
        database.register_source(unibase.DiscoveredSource(
            "claude-live", "claude", "live", root / ".claude", "live", "Live Claude",
            True, 1000, None, None, "not_indexed",
        ))
        operation_id = database.create_operation("reset")

        def mutate_main(*_args, **_kwargs):
            with sqlite3.connect(path) as conn:
                if field == "source_epoch":
                    conn.execute("update sources set error = 'concurrent source update' where source_id = 'claude-live'")
                else:
                    conn.execute(f"update app_settings set {field} = {field} + 1")

        with patch.object(dashboard_api, "import_registered_source", side_effect=mutate_main):
            dashboard_api.reset_worker(path, operation_id)

        status = unibase.Unibase(path).operation_status(operation_id)["operation"]
        self.assertEqual(status["state"], "failed")
        self.assertIn("stale", status["error"])
        if field == "source_epoch":
            self.assertEqual(unibase.Unibase(path).sources("claude")[0]["error"], "concurrent source update")
        else:
            self.assertEqual(unibase.Unibase(path).settings()[field], 2 if field == "revision" else 1)

    def test_settings_revision_invalidates_staging_publication(self):
        self._run_stale_publication("revision")

    def test_binding_revision_invalidates_staging_publication(self):
        self._run_stale_publication("binding_revision")

    def test_source_registry_invalidates_staging_publication(self):
        self._run_stale_publication("source_epoch")


class StageAMatrixTests(unittest.TestCase):
    """Exercise the schema-11 fixture through the complete local lifecycle."""

    def test_migration_refresh_resync_full_reindex_and_reopen(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        try:
            paths, _ = schema11.build_schema_11_fixture(Path(temp_dir.name))
        except schema11.PinnedCodeUnavailable as exc:  # pragma: no cover - environment
            raise unittest.SkipTest(f"Schema 11 code is unavailable: {exc}") from exc
        fixture = multihost_fixture.fixture_from_paths(paths)
        database = unibase.Unibase(fixture.unibase_path)
        database.migrate()
        collision_key = multihost_fixture.collision_event_key()

        with database.connect(readonly=True) as conn:
            self.assertEqual(
                conn.execute(
                    "select count(*) from canonical_events"
                    " where provider = 'codex' and event_key = ?",
                    (collision_key,),
                ).fetchone()[0],
                1,
            )

        # Normal refresh supplies the complete inventory and applies the
        # transactional profile correction.
        dashboard_api.refresh_enabled_sources(
            fixture.unibase_path,
            opencode_live_db=fixture.opencode_root / "opencode.db",
            codex_root=fixture.codex_root,
            codex_state_db=fixture.state_path,
            claude_root=fixture.claude_root,
        )

        def assert_proven_after_lifecycle_step():
            current = unibase.Unibase(fixture.unibase_path)
            with current.connect(readonly=True) as conn:
                self.assertEqual(
                    conn.execute(
                        "select count(*) from canonical_events"
                        " where provider = 'codex' and event_key = ?",
                        (collision_key,),
                    ).fetchone()[0],
                    2,
                )
            self.assertTrue(all(
                row["binding_status"] == unibase.BINDING_PROVEN
                for row in current.codex_subtree_bindings().values()
            ))

        assert_proven_after_lifecycle_step()
        for kind, worker in (
            ("resync", dashboard_api.resync_worker),
            ("reset", dashboard_api.reset_worker),
        ):
            operation_id = database.create_operation(kind)
            worker(
                fixture.unibase_path,
                operation_id,
                fixture.opencode_root / "opencode.db",
                fixture.state_path,
            )
            self.assertEqual(
                database.operation_status(operation_id)["operation"]["state"],
                "succeeded",
            )
            assert_proven_after_lifecycle_step()

        # A fresh Unibase object represents the restart/reopen boundary.
        reopened = unibase.Unibase(fixture.unibase_path)
        with reopened.connect(readonly=True) as conn:
            self.assertEqual(
                conn.execute(
                    "select count(*) from active_events"
                    " where provider = 'codex' and event_key = ?",
                    (collision_key,),
                ).fetchone()[0],
                2,
            )


if __name__ == "__main__":
    unittest.main()
