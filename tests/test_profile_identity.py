"""Identity is widened by adding dimensions while preserving stored keys.

`docs/multihost-handoff.md` §4: `event_key`, `stream_key` and existing
source-file-key bytes are never re-hashed. So a fresh schema 12 import of the
fixture has to produce exactly what the schema 11 import produced -- the
profile column is carried, and nothing else moves.

The complete state inventory now proves the additional Codex profile during a
fresh import. The same-profile assertions here are §12 test 6; they ensure
that `sessions` and `archived_sessions` belonging to one profile still share
one accounting scope after that correction.
"""

import tempfile
import unittest
from pathlib import Path

import codex_usage
import multihost_fixture as fixture_module
import schema11
import unibase


class FreshImportParityTests(unittest.TestCase):
    """A fresh schema 12 import preserves all non-correction invariants."""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp_dir.cleanup)
        root = Path(cls.temp_dir.name)
        try:
            paths, before = schema11.build_schema_11_fixture(root)
        except schema11.PinnedCodeUnavailable as exc:  # pragma: no cover - environment
            raise unittest.SkipTest(f"Schema 11 code is unavailable: {exc}") from exc
        cls.before = fixture_module.json_normalized(before)
        # Same provider files, same subtree keys, a brand new index. Anything
        # that moves is the schema 12 code writing something different, not the
        # migration carrying something over.
        unibase_path = Path(paths["unibase_path"])
        for suffix in ("", "-wal", "-shm"):
            Path(str(unibase_path) + suffix).unlink(missing_ok=True)
        cls.fixture = fixture_module.build_fixture(root)
        cls.after = fixture_module.json_normalized(fixture_module.snapshot(unibase_path))

    def query(self, sql, params=()):
        with self.fixture.database().connect(readonly=True) as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def test_a_fresh_schema_12_import_applies_the_complete_profile_mapping(self):
        found = fixture_module.differences(self.before, self.after)
        allowed_prefixes = (
            "identity.canonical_events",
            "identity.counts.active_events",
            "identity.counts.canonical_events",
            "identity.occurrences_per_canonical",
            "identity.sessions_per_provider",
            "usage.all.",
            "usage.codex.",
            "requests.all.",
            "requests.codex.",
            # The request snapshot carries the global maximum canonical ID;
            # the split adds one Codex row, so this envelope changes even for
            # an otherwise untouched provider.
            "requests.opencode.snapshot",
        )
        unexpected = [entry for entry in found if not entry.startswith(allowed_prefixes)]
        self.assertEqual(unexpected, [], unexpected[:10])
        self.assertEqual(
            self.before["identity"]["counts"]["event_variants"],
            self.after["identity"]["counts"]["event_variants"],
        )
        self.assertEqual(
            self.before["identity"]["counts"]["event_occurrences"],
            self.after["identity"]["counts"]["event_occurrences"],
        )
        self.assertEqual(self.before["identity"]["sessions_per_provider"], [
            ["claude", 1], ["codex", 3], ["opencode", 1],
        ])
        self.assertEqual(self.after["identity"]["sessions_per_provider"], [
            ["claude", 1], ["codex", 4], ["opencode", 1],
        ])

    def test_the_index_is_at_schema_12(self):
        self.assertEqual(self.query("pragma user_version")[0][0], 12)

    def test_every_written_row_carries_a_host_and_a_profile(self):
        candidate, complete = codex_usage.state_profile_map(
            self.fixture.state_path, self.fixture.codex_root.resolve()
        )
        self.assertTrue(complete)
        expected = {
            ("claude", "local", unibase.CLAUDE_PROFILE_KEY),
            ("opencode", "local", unibase.OPENCODE_PROFILE_KEY),
            *(
                ("codex", "local", profile)
                for profile in set(candidate.values())
            ),
        }
        for table in ("event_variants", "canonical_events", "active_events"):
            with self.subTest(table=table):
                self.assertEqual(
                    set(self.query(f"select distinct provider, host_key, profile_key from {table}")),
                    expected,
                )

    def test_one_profile_spanning_sessions_and_archived_sessions_deduplicates(self):
        # §12 test 6. The default profile writes the same payload into its
        # live sessions and its archived_sessions. Both directories are one
        # accounting scope, so this stays one canonical event with one active
        # row, however the subtrees underneath are bound.
        event_key = fixture_module.same_profile_event_key()
        live_files = self.query(
            """
            select distinct sf.relative_path
            from event_variants ev
            join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
            join source_files sf on sf.source_file_id = eo.source_file_id
            join sources s on s.source_id = sf.source_id
            where ev.provider = 'codex' and ev.event_key = ? and s.kind = 'live'
            """,
            (event_key,),
        )
        prefixes = {path.split(":")[0] for path, in live_files}

        # Two live rollouts under sessions/ and one under archived_sessions/.
        self.assertEqual(prefixes, {"file", "external"})
        self.assertEqual(
            self.query(
                "select count(*) from canonical_events where provider = 'codex' and event_key = ?",
                (event_key,),
            ),
            [(1,)],
        )
        self.assertEqual(
            self.query(
                "select count(*) from active_events where provider = 'codex' and event_key = ?",
                (event_key,),
            ),
            [(1,)],
        )


if __name__ == "__main__":
    unittest.main()
