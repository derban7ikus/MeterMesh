"""The schema 11 -> 12 baseline must move no number.

`docs/multihost-handoff.md` §6 rule 1: the migration writes the baseline only.
Every pre-existing Codex row takes the default-profile sentinel and
`fallback_unresolved`, and the schema 11 projection stays exactly unchanged.
This is §12 test 1, and the safest commit in the whole project.

The `before` side is built and measured by the schema 11 code itself, from git.
See `tests/schema11.py`.
"""

import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import multihost_fixture as fixture_module
import schema11
import unibase


def _raw(path: Path, sql: str) -> list[tuple]:
    """Query a Unibase without going through any schema-aware code."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [tuple(row) for row in conn.execute(sql)]
    finally:
        conn.close()


def _build(root: Path) -> tuple[fixture_module.Fixture, dict]:
    try:
        paths, before = schema11.build_schema_11_fixture(root)
    except schema11.PinnedCodeUnavailable as exc:  # pragma: no cover - environment
        raise unittest.SkipTest(f"Schema 11 code is unavailable: {exc}") from exc
    return fixture_module.fixture_from_paths(paths), fixture_module.json_normalized(before)


class MigrationBaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp_dir.cleanup)
        cls.fixture, cls.before = _build(Path(cls.temp_dir.name))
        path = cls.fixture.unibase_path
        cls.identifiers_before = {
            name: _raw(path, sql)
            for name, sql in (
                ("sources", "select source_id from sources order by 1"),
                ("source_files", "select source_file_id, relative_path from source_files order by 1"),
                ("event_variants", "select event_variant_id, payload_hash from event_variants order by 1"),
                ("canonical_events", "select canonical_event_id, event_key from canonical_events order by 1"),
                ("event_occurrences", "select event_variant_id, source_id, source_file_id from event_occurrences order by 1, 2, 3"),
                ("active_events", "select canonical_event_id, event_variant_id from active_events order by 1"),
            )
        }
        cls.version_before = _raw(path, "pragma user_version")[0][0]
        unibase.Unibase(path).migrate()
        cls.after = fixture_module.json_normalized(fixture_module.snapshot(path))

    def test_the_fixture_was_built_at_schema_11_and_is_now_schema_12(self):
        self.assertEqual(self.version_before, 11)
        self.assertEqual(_raw(self.fixture.unibase_path, "pragma user_version")[0][0], 12)
        self.assertEqual(unibase.SCHEMA_VERSION, 12)

    def test_the_migration_moves_no_number(self):
        # §12 test 1. Both sides are the same harness: the `before` half ran
        # under the schema 11 code, this half under the schema 12 code.
        found = fixture_module.differences(self.before, self.after)

        self.assertEqual(found, [], found[:10])

    def test_every_surrogate_id_is_preserved(self):
        path = self.fixture.unibase_path
        for name, sql in (
            ("sources", "select source_id from sources order by 1"),
            ("source_files", "select source_file_id, relative_path from source_files order by 1"),
            ("event_variants", "select event_variant_id, payload_hash from event_variants order by 1"),
            ("canonical_events", "select canonical_event_id, event_key from canonical_events order by 1"),
            ("event_occurrences", "select event_variant_id, source_id, source_file_id from event_occurrences order by 1, 2, 3"),
            ("active_events", "select canonical_event_id, event_variant_id from active_events order by 1"),
        ):
            with self.subTest(table=name):
                self.assertEqual(_raw(path, sql), self.identifiers_before[name])

    def test_every_row_takes_the_local_host_and_its_default_profile(self):
        path = self.fixture.unibase_path
        for table in ("event_variants", "canonical_events", "active_events"):
            with self.subTest(table=table):
                rows = _raw(path, f"select distinct provider, host_key, profile_key from {table} order by 1")
                self.assertEqual(
                    rows,
                    [
                        ("claude", "local", unibase.CLAUDE_PROFILE_KEY),
                        ("codex", "local", unibase.CODEX_DEFAULT_PROFILE_KEY),
                        ("opencode", "local", unibase.OPENCODE_PROFILE_KEY),
                    ],
                )
        self.assertEqual(
            _raw(path, "select distinct host_key from sources"), [("local",)]
        )

    def test_every_existing_subtree_is_registered_as_an_unresolved_fallback(self):
        path = self.fixture.unibase_path
        registry = _raw(
            path,
            "select subtree_key, host_key, profile_key, binding_status, binding_revision"
            " from codex_subtrees order by subtree_key",
        )
        stored = {
            key.split(":")[1]
            for key, in _raw(path, "select relative_path from source_files where relative_path like 'external:%'")
        }

        # The default profile's archived_sessions, Codex-Work sessions and
        # Codex-Work archived_sessions: three subtrees, one profile each today.
        self.assertEqual(len(registry), 3)
        self.assertEqual({row[0] for row in registry}, stored)
        for _, host_key, profile_key, status, revision in registry:
            self.assertEqual(host_key, "local")
            self.assertEqual(profile_key, unibase.CODEX_DEFAULT_PROFILE_KEY)
            self.assertEqual(status, unibase.BINDING_FALLBACK_UNRESOLVED)
            self.assertEqual(revision, 0)

    def test_the_registry_stores_no_discovered_path(self):
        # §4: paths from state_5.sqlite derive opaque mappings and are never
        # persisted.
        stored = " ".join(
            str(value)
            for row in _raw(self.fixture.unibase_path, "select * from codex_subtrees")
            for value in row
        )

        self.assertNotIn("/", stored)
        self.assertNotIn(".codex", stored)

    def test_the_binding_revision_epoch_starts_at_zero(self):
        self.assertEqual(
            _raw(self.fixture.unibase_path, "select binding_revision from app_settings where id = 1"),
            [(0,)],
        )

    def test_the_migrated_layout_matches_a_fresh_schema_12_database(self):
        # The migration repeats the table bodies of MIGRATION_1. This is what
        # keeps the two copies honest.
        fresh_dir = tempfile.TemporaryDirectory()
        self.addCleanup(fresh_dir.cleanup)
        fresh_path = Path(fresh_dir.name) / "fresh.sqlite3"
        unibase.Unibase(fresh_path)

        for table in (
            "sources", "logical_streams", "event_variants", "canonical_events",
            "active_events", "codex_subtrees",
        ):
            with self.subTest(table=table):
                self.assertEqual(
                    _schema(self.fixture.unibase_path, table), _schema(fresh_path, table)
                )


def _schema(path: Path, table: str) -> dict:
    """The definition of one table, with the incidental naming normalized."""
    rows = _raw(
        path,
        "select type, name, sql from sqlite_master"
        f" where tbl_name = '{table}' and sql is not null order by type, name",
    )
    return {
        "columns": _raw(path, f"pragma table_info({table})"),
        "foreign_keys": _raw(path, f"pragma foreign_key_list({table})"),
        "sql": [
            (
                kind,
                name,
                re.sub(
                    r'^\s*create\s+(table|index)\s+(if\s+not\s+exists\s+)?"?\w+"?\s*',
                    "", sql, flags=re.I,
                ).lower(),
            )
            for kind, name, sql in rows
        ],
    }


class MigrationWithoutProviderFilesTests(unittest.TestCase):
    """No provider file is reparsed solely because of the migration (§12)."""

    def test_the_migration_runs_with_every_provider_file_removed(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        fixture, before = _build(Path(temp_dir.name))
        for root in (
            fixture.codex_root, fixture.codex_work_root, fixture.claude_root, fixture.opencode_root,
        ):
            shutil.rmtree(root, ignore_errors=True)

        unibase.Unibase(fixture.unibase_path).migrate()

        after = fixture_module.json_normalized(fixture_module.snapshot(fixture.unibase_path))
        found = fixture_module.differences(before, after)
        self.assertEqual(found, [], found[:10])


class MigrationRecoveryTests(unittest.TestCase):
    def test_migration_backup_is_verified_and_restores_schema_11(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        fixture, _ = _build(Path(temp_dir.name))
        path = fixture.unibase_path
        queries = {
            "sources": "select source_id from sources order by 1",
            "source_files": "select source_file_id, relative_path from source_files order by 1",
            "event_variants": "select event_variant_id, payload_hash from event_variants order by 1",
            "canonical_events": "select canonical_event_id, event_key from canonical_events order by 1",
            "active_events": "select canonical_event_id, event_variant_id from active_events order by 1",
        }
        identifiers_before = {
            name: _raw(path, sql) for name, sql in queries.items()
        }

        unibase.Unibase(path).migrate()
        backup = unibase.migration_backup_path(path)
        self.assertTrue(backup.is_file())
        self.assertEqual(_raw(backup, "pragma user_version"), [(11,)])
        self.assertEqual(_raw(backup, "pragma integrity_check"), [("ok",)])
        self.assertEqual(_raw(backup, "pragma foreign_key_check"), [])

        # Recovery is a stop-the-app file replacement. Remove SQLite sidecars
        # before copying the standalone backup back into place.
        path.unlink()
        for suffix in ("-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
        shutil.copy2(backup, path)
        self.assertEqual(_raw(path, "pragma user_version"), [(11,)])
        for name, sql in queries.items():
            self.assertEqual(_raw(path, sql), identifiers_before[name])


if __name__ == "__main__":
    unittest.main()
