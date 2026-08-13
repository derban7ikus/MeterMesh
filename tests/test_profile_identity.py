"""Identity is widened by adding dimensions, not by changing behaviour.

`docs/multihost-handoff.md` §4: `event_key`, `stream_key` and existing
source-file-key bytes are never re-hashed. So a fresh schema 12 import of the
fixture has to produce exactly what the schema 11 import produced -- the
profile column is carried, and nothing else moves.

The same-profile assertions here are §12 test 6. They pass today because every
Codex row shares the default sentinel; they exist so that A5 and A6 cannot
split one profile in two without a test saying so.
"""

import tempfile
import unittest
from pathlib import Path

import multihost_fixture as fixture_module
import schema11
import unibase


class FreshImportParityTests(unittest.TestCase):
    """Importing at schema 12 must land exactly where schema 11 landed."""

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

    def test_a_fresh_schema_12_import_matches_the_schema_11_import(self):
        found = fixture_module.differences(self.before, self.after)

        self.assertEqual(found, [], found[:10])

    def test_the_index_is_at_schema_12(self):
        self.assertEqual(self.query("pragma user_version")[0][0], 12)

    def test_every_written_row_carries_a_host_and_a_profile(self):
        for table in ("event_variants", "canonical_events", "active_events"):
            with self.subTest(table=table):
                self.assertEqual(
                    self.query(f"select distinct provider, host_key, profile_key from {table} order by 1"),
                    [
                        ("claude", "local", unibase.CLAUDE_PROFILE_KEY),
                        ("codex", "local", unibase.CODEX_DEFAULT_PROFILE_KEY),
                        ("opencode", "local", unibase.OPENCODE_PROFILE_KEY),
                    ],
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
