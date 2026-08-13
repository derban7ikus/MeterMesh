"""A6: prove Codex profile bindings and correct indexed cross-profile rows."""

import tempfile
import unittest
from pathlib import Path

import dashboard_api
import multihost_fixture as fixture_module
import schema11
import unibase


class CodexProfileCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        try:
            paths, _ = schema11.build_schema_11_fixture(Path(self.temp_dir.name))
        except schema11.PinnedCodeUnavailable as exc:  # pragma: no cover - environment
            raise unittest.SkipTest(f"Schema 11 code is unavailable: {exc}") from exc
        self.fixture = fixture_module.fixture_from_paths(paths)
        self.database = unibase.Unibase(self.fixture.unibase_path)
        self.database.migrate()
        self.live = next(
            source for source in self.database.sources()
            if source["provider"] == "codex" and source["kind"] == "live"
        )
        self.collision_key = fixture_module.collision_event_key()
        with self.database.connect(readonly=True) as conn:
            self.default_canonical_id = conn.execute(
                "select canonical_event_id from canonical_events"
                " where provider = 'codex' and event_key = ?",
                (self.collision_key,),
            ).fetchone()[0]

        dashboard_api.import_registered_source(
            self.database,
            dict(self.live),
            codex_state_db=self.fixture.state_path,
        )

    def query(self, sql, params=()):
        with self.database.connect(readonly=True) as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def test_collision_splits_into_independent_profile_identities(self):
        rows = self.query(
            "select profile_key, canonical_event_id from canonical_events"
            " where provider = 'codex' and event_key = ? order by profile_key",
            (self.collision_key,),
        )
        self.assertEqual(len(rows), 2)
        self.assertIn((unibase.CODEX_DEFAULT_PROFILE_KEY, self.default_canonical_id), rows)
        self.assertEqual(
            self.query(
                "select profile_key, count(*) from active_events"
                " where provider = 'codex' and event_key = ? group by profile_key order by profile_key",
                (self.collision_key,),
            ),
            sorted(
                [(profile, 1) for profile, _ in rows],
                key=lambda value: value[0],
            ),
        )

    def test_same_profile_dedup_and_sessions_survive_the_split(self):
        same_key = fixture_module.same_profile_event_key()
        self.assertEqual(
            self.query(
                "select count(*) from canonical_events where provider = 'codex' and event_key = ?",
                (same_key,),
            ),
            [(1,)],
        )
        self.assertEqual(
            self.query(
                "select count(*) from event_occurrences eo join event_variants ev"
                " on ev.event_variant_id = eo.event_variant_id"
                " where ev.provider = 'codex' and ev.event_key = ?",
                (same_key,),
            ),
            [(4,)],
        )
        with fixture_module.pinned_pricing():
            usage = dashboard_api.load_unibase_usage(
                self.fixture.unibase_path, provider="codex", range_name="all", chart_range="all"
            )
        # The fixture has four represented active streams after the shared
        # session is split (the same-profile duplicate-only rollout does not
        # have its own active canonical winner).
        self.assertEqual(usage["totals"]["sessions"], 4)

    def test_bindings_become_proven_in_one_revision(self):
        bindings = self.database.codex_subtree_bindings()
        self.assertEqual(len(bindings), 3)
        self.assertTrue(all(row["binding_status"] == unibase.BINDING_PROVEN for row in bindings.values()))
        self.assertEqual(self.database.binding_revision(), 1)
        self.assertTrue(all(row["binding_revision"] == 1 for row in bindings.values()))

    def test_a_second_complete_refresh_is_idempotent(self):
        before = self.query(
            "select event_variant_id, profile_key, event_key, payload_hash from event_variants"
            " where provider = 'codex' order by event_variant_id"
        )
        revision = self.database.binding_revision()
        dashboard_api.import_registered_source(
            self.database,
            dict(self.live),
            codex_state_db=self.fixture.state_path,
        )
        self.assertEqual(
            self.query(
                "select event_variant_id, profile_key, event_key, payload_hash from event_variants"
                " where provider = 'codex' order by event_variant_id"
            ),
            before,
        )
        self.assertEqual(self.database.binding_revision(), revision)


if __name__ == "__main__":
    unittest.main()
