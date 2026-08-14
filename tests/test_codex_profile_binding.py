"""Deriving a Codex profile from a `state_5.sqlite` inventory (A5).

`docs/multihost-handoff.md` §3 and §5: one profile spans both its `sessions`
and its `archived_sessions` directory, the configured root is the default
profile, and nothing derived from `state_5.sqlite` is ever persisted as a path.
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

import codex_usage
import multihost_fixture as fixture_module
import unibase


class ProfileDerivationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.fixture = fixture_module.build_codex_profiles(self.root)
        self.default_root = self.fixture.codex_root.resolve()

    def derive(self):
        return codex_usage.state_profile_map(self.fixture.state_path, self.default_root)

    def subtree(self, *parts) -> str:
        return codex_usage.subtree_key(self.root.joinpath(*parts).resolve())

    def test_both_directories_of_one_profile_resolve_to_one_profile(self):
        mapping, complete = self.derive()

        self.assertTrue(complete)
        self.assertEqual(
            mapping[self.subtree(".codex-work", "sessions")],
            mapping[self.subtree(".codex-work", "archived_sessions")],
        )
        self.assertEqual(
            mapping[self.subtree(".codex", "sessions")],
            mapping[self.subtree(".codex", "archived_sessions")],
        )

    def test_the_configured_root_is_the_default_profile(self):
        mapping, _ = self.derive()

        self.assertEqual(
            mapping[self.subtree(".codex", "archived_sessions")],
            unibase.CODEX_DEFAULT_PROFILE_KEY,
        )
        self.assertNotEqual(
            mapping[self.subtree(".codex-work", "sessions")],
            unibase.CODEX_DEFAULT_PROFILE_KEY,
        )

    def test_the_two_profiles_are_distinct(self):
        mapping, _ = self.derive()

        self.assertEqual(len(set(mapping.values())), 2)

    def test_no_derived_key_carries_a_path(self):
        mapping, _ = self.derive()

        for key, profile in mapping.items():
            self.assertRegex(key, r"^[0-9a-f]{24}$")
            self.assertTrue(
                profile == unibase.CODEX_DEFAULT_PROFILE_KEY or len(profile) == 24, profile
            )
            self.assertNotIn("/", profile)
            self.assertNotIn("codex-work", profile)

    def test_a_missing_state_database_maps_nothing(self):
        self.fixture.state_path.unlink()

        self.assertEqual(self.derive(), ({}, False))

    def test_an_unreadable_state_database_maps_nothing(self):
        self.fixture.state_path.write_text("not a database", encoding="utf-8")

        self.assertEqual(self.derive(), ({}, False))

    def test_a_rollout_the_inventory_names_but_cannot_be_read_is_incomplete(self):
        (self.fixture.codex_work_root / "sessions" / "shared" / "rollout-shared.jsonl").unlink()

        mapping, complete = self.derive()

        self.assertFalse(complete)
        # The rest still maps: an incomplete inventory is not a wrong one.
        self.assertIn(self.subtree(".codex-work", "archived_sessions"), mapping)

    def test_an_unusable_inventory_row_is_incomplete(self):
        conn = sqlite3.connect(self.fixture.state_path)
        try:
            conn.execute("insert into threads values ('relative', 'rollout-x.jsonl', 'gpt-5-codex')")
            conn.commit()
        finally:
            conn.close()

        _, complete = self.derive()

        self.assertFalse(complete)

    def test_a_second_name_for_one_directory_maps_to_the_same_profile(self):
        # A profile home reached through a symlink is the same profile, not a
        # second one: both keys are derived from the resolved directory.
        alias = self.root / "aliased-home"
        alias.mkdir()
        (alias / "sessions").symlink_to(self.fixture.codex_work_root / "sessions")
        conn = sqlite3.connect(self.fixture.state_path)
        try:
            conn.execute(
                "insert into threads values ('aliased', ?, 'gpt-5-codex')",
                (str(alias / "sessions" / "shared" / "rollout-shared.jsonl"),),
            )
            conn.commit()
        finally:
            conn.close()

        mapping, complete = self.derive()

        self.assertTrue(complete)
        self.assertEqual(len(set(mapping.values())), 2)
        self.assertNotIn(codex_usage.subtree_key(alias / "sessions"), mapping)

    def test_the_registry_reports_what_the_migration_seeded(self):
        database = unibase.Unibase(self.root / "registry.sqlite3")
        with database.connect() as conn:
            conn.execute(
                "insert into codex_subtrees(host_key, subtree_key, profile_key, binding_status,"
                " binding_revision, first_seen_at) values (?, ?, ?, ?, 0, ?)",
                (
                    unibase.LOCAL_HOST_KEY, "subtree-1", unibase.CODEX_DEFAULT_PROFILE_KEY,
                    unibase.BINDING_FALLBACK_UNRESOLVED, unibase.utc_now(),
                ),
            )

        bindings = database.codex_subtree_bindings()

        self.assertEqual(set(bindings), {"subtree-1"})
        self.assertEqual(bindings["subtree-1"]["binding_status"], unibase.BINDING_FALLBACK_UNRESOLVED)
        self.assertEqual(database.binding_revision(), 0)
        self.assertEqual(database.codex_subtree_bindings("other-host"), {})


if __name__ == "__main__":
    unittest.main()
