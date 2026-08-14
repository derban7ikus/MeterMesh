"""A6: prove Codex profile bindings and correct indexed cross-profile rows."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_usage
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
        self.before_correction = fixture_module.snapshot(self.fixture.unibase_path)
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
        self.after_correction = fixture_module.snapshot(self.fixture.unibase_path)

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

    def test_collision_gate_allows_only_the_demonstrated_correction(self):
        """§15.3/§16: the collision changes shape; unrelated state does not."""
        before = self.before_correction
        after = self.after_correction
        differences = fixture_module.differences(before, after)

        allowed_prefixes = (
            "identity.counts.canonical_events",
            "identity.counts.active_events",
            "identity.canonical_events",
            "identity.occurrences_per_canonical",
            "identity.sessions_per_provider",
            "usage.all.",
            "usage.codex.",
            "requests.all.",
            "requests.codex.",
        )
        unexpected = [
            entry for entry in differences
            if not entry.startswith(allowed_prefixes)
        ]
        self.assertEqual(unexpected, [], unexpected[:10])

        self.assertEqual(before["identity"]["counts"]["event_variants"], after["identity"]["counts"]["event_variants"])
        self.assertEqual(before["identity"]["counts"]["event_occurrences"], after["identity"]["counts"]["event_occurrences"])
        self.assertEqual(before["identity"]["counts"]["sources"], after["identity"]["counts"]["sources"])
        self.assertEqual(before["identity"]["counts"]["source_files"], after["identity"]["counts"]["source_files"])
        self.assertEqual(before["identity"]["counts"]["content_blobs"], after["identity"]["counts"]["content_blobs"])
        self.assertEqual(before["identity"]["counts"]["logical_streams"], after["identity"]["counts"]["logical_streams"])
        self.assertEqual(before["identity"]["counts"]["conflicts"], after["identity"]["counts"]["conflicts"])
        self.assertEqual(before["identity"]["counts"]["stream_conflicts"], after["identity"]["counts"]["stream_conflicts"])
        self.assertEqual(before["identity"]["sources"], after["identity"]["sources"])
        self.assertEqual(before["identity"]["source_files"], after["identity"]["source_files"])
        self.assertEqual(before["identity"]["logical_streams"], after["identity"]["logical_streams"])
        self.assertEqual(before["identity"]["sessions_per_provider"], [
            ("claude", 1), ("codex", 3), ("opencode", 1),
        ])
        self.assertEqual(after["identity"]["sessions_per_provider"], [
            ("claude", 1), ("codex", 4), ("opencode", 1),
        ])
        self.assertEqual(before["usage"]["claude"], after["usage"]["claude"])
        self.assertEqual(before["usage"]["opencode"], after["usage"]["opencode"])
        self.assertEqual(before["requests"]["claude"], after["requests"]["claude"])
        self.assertEqual(before["requests"]["opencode"], after["requests"]["opencode"])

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
        with patch.object(
            self.database,
            "_plan_codex_profile_rebinding",
            side_effect=AssertionError("a proven refresh must not read Codex history"),
        ), patch.object(
            self.database,
            "rebuild_active_events",
            side_effect=AssertionError("a proven refresh must not rebuild the projection"),
        ):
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

    def test_profile_correction_aborts_without_mutating_for_all_gate_failures(self):
        candidate, complete = codex_usage.state_profile_map(
            self.fixture.state_path, self.fixture.codex_root.resolve()
        )
        self.assertTrue(complete)

        empty_path = Path(self.temp_dir.name) / "empty.sqlite3"
        empty_database = unibase.Unibase(empty_path)
        self.assertEqual(
            empty_database.apply_codex_profile_bindings({})["status"],
            "no_relevant_subtrees",
        )

        # Add an occurrence with no source file, then make the registry
        # unresolved so the candidate reaches the occurrence validator.
        with self.database.connect() as conn:
            conn.execute("update codex_subtrees set binding_status = ?", (unibase.BINDING_FALLBACK_UNRESOLVED,))
            variant_id, source_id = conn.execute(
                "select ev.event_variant_id, eo.source_id"
                " from event_variants ev join event_occurrences eo"
                " on eo.event_variant_id = ev.event_variant_id"
                " where ev.provider = 'codex' limit 1"
            ).fetchone()
            conn.execute(
                "insert into event_occurrences(event_variant_id, source_id, source_file_id, scan_generation)"
                " values (?, ?, null, ?)",
                (variant_id, source_id, 99),
            )
        before = fixture_module.snapshot(self.fixture.unibase_path)
        result = self.database.apply_codex_profile_bindings(candidate)
        self.assertEqual(result["status"], "unmapped")
        self.assertEqual(
            fixture_module.differences(before, fixture_module.snapshot(self.fixture.unibase_path)),
            [],
        )

        with self.database.connect() as conn:
            conn.execute(
                "delete from event_occurrences where event_variant_id = ? and source_file_id is null",
                (variant_id,),
            )
        relevant_key = next(
            key for key in candidate if key in self.database.codex_subtree_bindings()
        )
        missing_candidate = dict(candidate)
        missing_candidate.pop(relevant_key)
        before = fixture_module.snapshot(self.fixture.unibase_path)
        result = self.database.apply_codex_profile_bindings(missing_candidate)
        self.assertEqual(result["status"], "unmapped")
        self.assertEqual(
            fixture_module.differences(before, fixture_module.snapshot(self.fixture.unibase_path)),
            [],
        )

        self.assertEqual(self.database.apply_codex_profile_bindings(candidate)["status"], "proven")
        ambiguous_candidate = dict(candidate)
        ambiguous_candidate[relevant_key] = "codex:ambiguous"
        before = fixture_module.snapshot(self.fixture.unibase_path)
        result = self.database.apply_codex_profile_bindings(ambiguous_candidate)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(
            fixture_module.differences(before, fixture_module.snapshot(self.fixture.unibase_path)),
            [],
        )

    def test_candidate_cannot_hide_a_missing_external_subtree(self):
        database = unibase.Unibase(Path(self.temp_dir.name) / "missing-subtree.sqlite3")

        before = fixture_module.snapshot(database.path)
        result = database.apply_codex_profile_bindings(
            {"subtree-a": "profile-a"},
            external_subtrees={"subtree-a", "subtree-b"},
        )

        self.assertEqual(result["status"], "unmapped")
        self.assertEqual(database.codex_subtree_bindings(), {})
        self.assertEqual(
            fixture_module.differences(before, fixture_module.snapshot(database.path)),
            [],
        )

    def test_missing_state_keeps_the_proven_split_and_projection(self):
        before = self.after_correction
        self.fixture.state_path.unlink()
        dashboard_api.import_registered_source(
            self.database,
            dict(self.live),
            codex_state_db=self.fixture.state_path,
        )
        after = fixture_module.snapshot(self.fixture.unibase_path)
        self.assertEqual(
            fixture_module.differences(before, after),
            [],
        )
        self.assertTrue(all(
            row["binding_status"] == unibase.BINDING_PROVEN
            for row in self.database.codex_subtree_bindings().values()
        ))
        self.assertTrue(self.database.sources("codex")[0]["stale"])


if __name__ == "__main__":
    unittest.main()
