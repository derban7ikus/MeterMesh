"""The schema 11 fixture must reproduce today's behaviour, defects included.

These tests pin what schema 11 does now, so the schema 11 -> 12 migration can be
measured against it. Several of them assert a **defect** on purpose: the
cross-profile collapse of `docs/multihost-handoff.md` §2. Those are the
assertions the migration is expected to invert, and each says so.
"""

import tempfile
import unittest
from pathlib import Path

import multihost_fixture as fixture_module
import schema11
import unibase


class MultihostFixtureTests(unittest.TestCase):
    """What schema 11 does now. The fixture is built by the schema 11 code."""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp_dir.cleanup)
        try:
            paths, _ = schema11.build_schema_11_fixture(Path(cls.temp_dir.name))
        except schema11.PinnedCodeUnavailable as exc:  # pragma: no cover - environment
            raise unittest.SkipTest(f"Schema 11 code is unavailable: {exc}") from exc
        cls.fixture = fixture_module.fixture_from_paths(paths)

    def query(self, sql, params=()):
        with self.fixture.database().connect(readonly=True) as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def source_files_for_event(self, event_key):
        return self.query(
            """
            select distinct s.kind, sf.relative_path
            from canonical_events ce
            join event_variants ev on ev.provider = ce.provider and ev.event_key = ce.event_key
            join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
            join source_files sf on sf.source_file_id = eo.source_file_id
            join sources s on s.source_id = sf.source_id
            where ce.provider = 'codex' and ce.event_key = ?
            order by s.kind, sf.relative_path
            """,
            (event_key,),
        )

    def test_fixture_is_built_at_schema_11(self):
        self.assertEqual(self.query("pragma user_version")[0][0], 11)

    def test_both_codex_profiles_and_both_subtrees_are_indexed(self):
        paths = [path for _, path in self.query(
            "select s.provider, sf.relative_path from source_files sf"
            " join sources s using(source_id) where s.provider = 'codex'"
        )]
        external = [path for path in paths if path.startswith("external:")]

        # Default archived_sessions, Codex-Work sessions, Codex-Work archived.
        self.assertEqual(len(external), 3)
        subtrees = {path.split(":")[1] for path in external}
        self.assertEqual(len(subtrees), 3)

    def test_default_profile_spans_a_file_key_and_an_external_subtree(self):
        # §6 evidence. The default profile's live sessions carry `file:` keys
        # while its archived_sessions carry an `external:` key with its own
        # subtree. A per-subtree fallback (profile_key = subtree_key) would
        # therefore split one profile in two and stop deduplicating it.
        paths = [path for _, path in self.query(
            "select s.kind, sf.relative_path from source_files sf"
            " join sources s using(source_id)"
            " where s.provider = 'codex' and s.kind = 'live'"
        )]
        self.assertTrue(any(path.startswith("file:") for path in paths))
        self.assertTrue(any(path.startswith("external:") for path in paths))

    def test_cross_profile_payload_collapses_today(self):
        # DEFECT under test. Schema 12 must split this into two canonical
        # events, one per profile. Today it is one, with occurrences from the
        # default profile, the Codex-Work profile and the default backup.
        key = fixture_module.collision_event_key()
        canonical = self.query(
            "select count(*) from canonical_events where provider = 'codex' and event_key = ?",
            (key,),
        )
        files = self.source_files_for_event(key)

        self.assertEqual(canonical[0][0], 1)
        self.assertEqual(len(files), 3)
        self.assertEqual({kind for kind, _ in files}, {"live", "legacy_backup"})
        live_paths = sorted(path for kind, path in files if kind == "live")
        self.assertTrue(live_paths[0].startswith("external:"))  # Codex-Work
        self.assertTrue(live_paths[1].startswith("file:"))  # default profile

    def test_cross_profile_session_id_collapses_today(self):
        # DEFECT under test. One stream_key spans both profiles, so the two
        # profiles report as one session.
        rows = self.query(
            "select timestamp_utc from active_events"
            " where provider = 'codex' and stream_key = ? order by occurred_at",
            (fixture_module.shared_stream_key(),),
        )
        timestamps = [value for value, in rows]

        self.assertIn("2026-07-16T12:01:00Z", timestamps)  # default profile only
        self.assertIn("2026-07-16T13:01:00Z", timestamps)  # Codex-Work only

    def test_same_profile_duplicates_and_backups_still_deduplicate(self):
        # Correct behaviour. It must survive the migration unchanged: one
        # canonical event carrying three occurrences.
        rows = self.query(
            """
            select ce.event_key, count(distinct eo.source_file_id)
            from canonical_events ce
            join event_variants ev on ev.provider = ce.provider and ev.event_key = ce.event_key
            join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
            where ce.provider = 'codex'
            group by ce.event_key having count(distinct eo.source_file_id) > 1
            """
        )
        self.assertEqual(len(rows), 2)  # the same-profile duplicate and the collision

    def test_claude_and_opencode_are_present_and_deduplicated(self):
        active = dict(self.query(
            "select provider, count(*) from active_events group by provider"
        ))
        self.assertEqual(active["claude"], 2)  # the repeated uuid collapses
        self.assertEqual(active["opencode"], 1)
        self.assertEqual(active["codex"], 5)

    def test_registry_stores_no_profile_paths_or_rollout_names(self):
        stored = " ".join(
            path for _, path in self.query(
                "select 1, relative_path from source_files"
            )
        ) + " " + " ".join(
            str(value) for row in self.query("select root_path, relative_name, label from sources")
            for value in row
        )
        self.assertNotIn(".codex-work", stored)
        self.assertNotIn("rollout-", stored)
        self.assertNotIn("shared", stored)


class InvariantHarnessTests(unittest.TestCase):
    """The harness itself, on a fixture the working tree built."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.fixture = fixture_module.build_fixture(Path(self.temp_dir.name))

    def test_snapshot_is_reproducible(self):
        first = fixture_module.snapshot(self.fixture.unibase_path)
        second = fixture_module.snapshot(self.fixture.unibase_path)

        self.assertEqual(fixture_module.differences(first, second), [])

    def test_snapshot_reports_where_accounting_changed(self):
        before = fixture_module.snapshot(self.fixture.unibase_path)
        database = self.fixture.database()
        with database.connect() as conn:
            conn.execute("update active_events set input_tokens = input_tokens + 1")
            conn.commit()

        found = fixture_module.differences(before, fixture_module.snapshot(self.fixture.unibase_path))

        self.assertTrue(found)
        self.assertTrue(any("totals" in entry for entry in found), found[:5])

    def test_snapshot_covers_the_documented_invariants(self):
        captured = fixture_module.snapshot(self.fixture.unibase_path)

        identity = captured["identity"]
        self.assertEqual(set(fixture_module.PROVIDERS), set(captured["usage"]))
        self.assertEqual(set(fixture_module.PROVIDERS), set(captured["requests"]))
        for name in (
            "sources", "source_files", "event_variants", "event_occurrences",
            "canonical_events", "active_events", "conflicts",
        ):
            self.assertIn(name, identity["counts"])
        self.assertTrue(identity["source_files"])
        self.assertTrue(identity["canonical_events"])
        self.assertTrue(identity["sessions_per_provider"])
        self.assertTrue(captured["requests"]["all"]["snapshot"])


if __name__ == "__main__":
    unittest.main()
