"""Focused gates for Stage B host lifecycle and read-plane behavior."""

from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_api
import unibase


TEST_PRICING = {
    "source": "test",
    "url": "",
    "loaded_at": "now",
    "models": dashboard_api.FALLBACK_PRICING,
    "fallback": dashboard_api.FALLBACK_PRICING,
    "error": None,
}


def _source(source_id: str, host_key: str, *, status: str = "not_indexed") -> unibase.DiscoveredSource:
    return unibase.DiscoveredSource(
        source_id,
        "codex",
        "live",
        Path("/source") / source_id,
        source_id,
        source_id,
        True,
        1000,
        None,
        None,
        status,
        host_key=host_key,
    )


def _event(event_key: str, timestamp: str, input_tokens: int, *, stream_key: str | None = None) -> dict:
    occurred_at = int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    return {
        "provider": "codex",
        "profile_key": unibase.CODEX_DEFAULT_PROFILE_KEY,
        "event_key": event_key,
        "stream_key": stream_key or event_key,
        "timestamp_utc": timestamp,
        "occurred_at": occurred_at,
        "model": "gpt-5.5",
        "native_provider_id": "openai",
        "semantics": "exact",
        "classification": "usage_update",
        "input_tokens": input_tokens,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 1,
        "reasoning_tokens": 0,
        "cost_usd": None,
        "cost_kind": "unavailable",
    }


class HostRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "metermesh" / "unibase.sqlite3"
        self.database = unibase.Unibase(self.path)

    def test_local_host_is_seeded_and_remote_keys_are_opaque_and_immutable(self):
        hosts = self.database.hosts()
        self.assertEqual(len(hosts), 1)
        self.assertEqual(hosts[0]["host_key"], unibase.LOCAL_HOST_KEY)
        self.assertEqual(hosts[0]["display_name"], unibase.LOCAL_HOST_DISPLAY_NAME)
        self.assertTrue(hosts[0]["is_local"])

        remote = self.database.create_host("Remote workstation")
        self.assertRegex(remote["host_key"], r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
        self.assertNotEqual(remote["host_key"], unibase.ALL_HOST_KEY)
        self.assertNotIn("/", remote["host_key"])
        self.assertNotIn("\\", remote["host_key"])

        renamed = self.database.rename_host(remote["host_key"], "Travel laptop")
        self.assertEqual(renamed["host_key"], remote["host_key"])
        self.assertEqual(renamed["display_name"], "Travel laptop")
        with self.assertRaises(ValueError):
            self.database.create_host("Invalid", host_key=unibase.ALL_HOST_KEY)
        with self.assertRaises(ValueError):
            self.database.create_host("Invalid", host_key="../remote")

    def test_source_host_is_authoritative_for_event_writes(self):
        remote = self.database.create_host("Remote workstation", host_key="remote-box")
        self.database.register_source(_source("remote-source", remote["host_key"]))

        # Provider adapters may omit host_key; the source registry must still
        # prevent a remote event from falling into the local projection.
        self.database.add_event(
            "remote-source",
            None,
            _event("remote-event", "2026-08-13T12:00:00Z", 17),
            1,
        )
        self.database.rebuild_active_events()

        rows = self.database.active_event_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["host_key"], remote["host_key"])

        payload = dashboard_api.settings_payload(self.path)
        self.assertEqual(
            [(row["host_key"], row["label"]) for row in payload["hosts"]],
            [(unibase.LOCAL_HOST_KEY, unibase.LOCAL_HOST_DISPLAY_NAME), ("remote-box", "Remote workstation")],
        )
        self.assertEqual(payload["sources"]["codex"][0]["host_label"], "Remote workstation")

    def test_colliding_source_ids_are_rekeyed_per_host(self):
        local = _source("same-live-id", unibase.LOCAL_HOST_KEY)
        remote = _source("same-live-id", "remote-box")
        local_id = self.database.register_source(local)
        remote_id = self.database.register_source(remote)

        self.assertEqual(local_id, "same-live-id")
        self.assertNotEqual(remote_id, local_id)
        rows = self.database.sources()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["host_key"] for row in rows}, {"local", "remote-box"})
        self.assertEqual({row["root_path"] for row in rows}, {"/source/same-live-id"})

        self.database.add_event(
            local_id, None, _event("local-event", "2026-08-13T12:00:00Z", 10), 1
        )
        self.database.add_event(
            remote_id, None, _event("remote-event", "2026-08-13T13:00:00Z", 20), 1
        )
        self.database.rebuild_active_events()
        hosts_by_event = {
            row["event_key"]: row["host_key"] for row in self.database.active_event_rows()
        }
        self.assertEqual(hosts_by_event, {"local-event": "local", "remote-event": "remote-box"})

    def test_codex_bindings_and_retention_checks_stay_on_the_source_host(self):
        local_id = self.database.register_source(_source("local-codex", "local"))
        remote_id = self.database.register_source(_source("remote-codex", "remote-box"))
        for source_id in (local_id, remote_id):
            self.database.upsert_source_file(
                source_id,
                "external:shared:rollout",
                "codex_rollout",
                size=1,
                mtime_ns=1,
            )
        self.database.ensure_codex_subtree_fallbacks(local_id, "local")
        self.database.ensure_codex_subtree_fallbacks(remote_id, "remote-box")
        local_result = self.database.apply_codex_profile_bindings(
            {"shared": unibase.CODEX_DEFAULT_PROFILE_KEY},
            host_key="local",
            external_subtrees={"shared"},
        )
        remote_result = self.database.apply_codex_profile_bindings(
            {"shared": "codex:remote"},
            host_key="remote-box",
            external_subtrees={"shared"},
        )

        self.assertEqual(local_result["status"], unibase.CODEX_BINDING_RESULT_PROVEN)
        self.assertEqual(remote_result["status"], unibase.CODEX_BINDING_RESULT_PROVEN)
        self.assertEqual(
            self.database.codex_subtree_bindings("local")["shared"]["profile_key"],
            unibase.CODEX_DEFAULT_PROFILE_KEY,
        )
        self.assertEqual(
            self.database.codex_subtree_bindings("remote-box")["shared"]["profile_key"],
            "codex:remote",
        )
        self.assertTrue(self.database.codex_external_history_is_proven(remote_id, "remote-box"))
        self.assertFalse(self.database.codex_external_history_is_proven(remote_id, "local"))


class HostReadPlaneTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "unibase.sqlite3"
        self.database = unibase.Unibase(self.path)
        self.database.create_host("Remote workstation", host_key="remote-box")
        self.database.register_source(_source("local-source", unibase.LOCAL_HOST_KEY, status="ready"))
        self.database.register_source(_source("remote-source", "remote-box", status="ready"))
        self.database.add_event(
            "local-source", None, _event("local-event", "2026-08-13T12:00:00Z", 10, stream_key="local-session"), 1
        )
        self.database.add_event(
            "remote-source", None, _event("remote-event", "2026-08-13T13:00:00Z", 20, stream_key="remote-session"), 1
        )
        self.database.rebuild_active_events()

    def load_usage(self, host: str):
        with patch.object(dashboard_api, "load_pricing", return_value=TEST_PRICING):
            return dashboard_api.load_unibase_usage(self.path, provider="all", host=host, chart_range="all")

    def load_requests(self, host: str):
        with patch.object(dashboard_api, "load_pricing", return_value=TEST_PRICING):
            return dashboard_api.load_requests(self.path, provider="all", host=host)

    def test_host_filtering_and_all_sum_are_consistent_for_usage_and_requests(self):
        all_usage = self.load_usage("all")
        local_usage = self.load_usage("local")
        remote_usage = self.load_usage("remote-box")
        self.assertEqual(all_usage["host"], "all")
        self.assertEqual(local_usage["host"], "local")
        self.assertEqual(remote_usage["host"], "remote-box")
        for key in ("input_tokens", "output_tokens", "total_tokens", "total_with_cached_tokens"):
            self.assertEqual(
                all_usage["totals"][key],
                local_usage["totals"][key] + remote_usage["totals"][key],
            )
        self.assertEqual(all_usage["totals"]["sessions"], 2)
        self.assertEqual(local_usage["totals"]["sessions"], 1)
        self.assertEqual(remote_usage["totals"]["sessions"], 1)

        all_requests = self.load_requests("all")
        local_requests = self.load_requests("local")
        remote_requests = self.load_requests("remote-box")
        self.assertEqual(len(all_requests["items"]), len(local_requests["items"]) + len(remote_requests["items"]))
        self.assertEqual({item["model"] for item in local_requests["items"]}, {"Codex · gpt-5.5"})
        self.assertEqual({item["model"] for item in remote_requests["items"]}, {"Codex · gpt-5.5"})

    def test_unknown_host_falls_back_to_all_and_usage_cache_separates_hosts(self):
        unknown = self.load_usage("missing-host")
        all_usage = self.load_usage("all")
        self.assertEqual(unknown["host"], "all")
        self.assertEqual(unknown["totals"], all_usage["totals"])

        with dashboard_api.USAGE_RESPONSE_CACHE_LOCK:
            dashboard_api.USAGE_RESPONSE_CACHE.clear()
        handler = dashboard_api.DashboardHandler.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = self.path
        filters = {
            "range": "all",
            "start_day": None,
            "end_day": None,
            "ignore_auto_review": False,
            "chart_range": "all",
            "chart_start_day": None,
            "chart_end_day": None,
            "include_diagnostics": False,
            "provider": "all",
            "timezone": "UTC",
            "workdays_only": False,
        }
        with patch.object(dashboard_api, "load_pricing", return_value=TEST_PRICING), patch.object(
            dashboard_api, "load_unibase_usage", wraps=dashboard_api.load_unibase_usage
        ) as usage_loader:
            local = handler.usage_payload({**filters, "host": "local"})
            local_cached = handler.usage_payload({**filters, "host": "local"})
            remote = handler.usage_payload({**filters, "host": "remote-box"})

        self.assertEqual(usage_loader.call_count, 2)
        self.assertEqual(local["host"], local_cached["host"])
        self.assertEqual(local["totals"]["total_tokens"], 11)
        self.assertEqual(remote["totals"]["total_tokens"], 21)


class ProviderImportScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "unibase.sqlite3"
        self.database = unibase.Unibase(self.path)
        self.database.create_host("Remote workstation", host_key="remote-box")

    def test_remote_provider_imports_do_not_receive_local_override_paths(self):
        codex = self.database.register_source(_source("remote-codex", "remote-box"))
        opencode = unibase.DiscoveredSource(
            "remote-opencode", "opencode", "live", Path("/remote-opencode"), "live", "Remote OpenCode",
            True, 1000, None, None, "not_indexed", host_key="remote-box",
        )
        self.database.register_source(opencode)
        remote_sources = {row["provider"]: row for row in self.database.sources(host_key="remote-box")}

        with patch.object(dashboard_api, "import_codex_source") as import_codex, patch.object(
            dashboard_api, "import_opencode_source"
        ) as import_opencode:
            dashboard_api.import_registered_source(
                self.database,
                remote_sources["codex"],
                opencode_live_db=Path("/local/opencode.db"),
                codex_state_db=Path("/local/state_5.sqlite"),
            )
            dashboard_api.import_registered_source(
                self.database,
                remote_sources["opencode"],
                opencode_live_db=Path("/local/opencode.db"),
                codex_state_db=Path("/local/state_5.sqlite"),
            )

        self.assertIsNone(import_codex.call_args.kwargs["state_path"])
        self.assertIsNone(import_opencode.call_args.kwargs["db_override"])
        self.assertEqual(codex, remote_sources["codex"]["source_id"])


class LegacyHostScopeTests(unittest.TestCase):
    def test_legacy_mode_forces_all_host_and_exposes_it(self):
        handler = dashboard_api.DashboardHandler.__new__(dashboard_api.DashboardHandler)
        handler.unibase_path = None
        handler.db_path = Path("/local/legacy.sqlite")
        handler.claude_projects_path = Path("/local/claude/projects")
        handler.claude_db_path = Path("/local/claude.sqlite")

        filters = handler.filters_from_query("provider=codex&host=remote-box")
        self.assertEqual(filters["host"], unibase.ALL_HOST_KEY)
        with patch.object(dashboard_api, "load_usage", return_value={"provider": "codex"}):
            payload = handler.usage_payload(filters)
        self.assertEqual(payload["host"], unibase.ALL_HOST_KEY)


class HostLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "unibase.sqlite3"
        self.database = unibase.Unibase(self.path)
        self.database.create_host("Remote workstation", host_key="remote-box")

    def test_lifecycle_epoch_rejects_stale_queued_host_work(self):
        self.database.register_source(_source("remote-source", "remote-box"))
        stale_epoch = self.database.lifecycle_epoch()
        current_epoch = self.database.advance_lifecycle_epoch()
        self.assertEqual(current_epoch, stale_epoch + 1)
        with patch.object(dashboard_api, "import_registered_source") as importer:
            result = dashboard_api.import_host_sources(
                self.database,
                "remote-box",
                expected_lifecycle_epoch=stale_epoch,
            )
        self.assertEqual(result["state"], "stale")
        importer.assert_not_called()

    def test_queued_reset_and_resync_invalidate_the_old_refresh_epoch(self):
        for kind in ("reset", "resync"):
            with self.subTest(kind=kind):
                database = unibase.Unibase(self.path.parent / f"{kind}.sqlite3")
                database.create_host("Remote workstation", host_key="remote-box")
                database.register_source(_source(f"{kind}-source", "remote-box"))
                stale_epoch = database.lifecycle_epoch()
                operation_id, queued_epoch = database.create_operation(
                    kind, return_lifecycle_epoch=True
                )
                self.assertEqual(queued_epoch, stale_epoch + 1)
                with patch.object(dashboard_api, "import_registered_source") as importer:
                    result = dashboard_api.import_host_sources(
                        database,
                        "remote-box",
                        expected_lifecycle_epoch=stale_epoch,
                    )
                self.assertEqual(result["state"], "stale")
                self.assertEqual(database.lifecycle_epoch(), queued_epoch)
                self.assertIsNotNone(database.operation_status(operation_id)["operation"])
                importer.assert_not_called()

    def test_all_sources_for_one_host_rollback_together(self):
        self.database.register_source(_source("remote-a", "remote-box"))
        self.database.register_source(_source("remote-b", "remote-box"))

        def import_one(database, source, *args, **kwargs):
            if source["source_id"] == "remote-a":
                database.add_event("remote-a", None, _event("rolled-back", "2026-08-13T12:00:00Z", 99), 1)
            else:
                raise RuntimeError("remote source blocked")

        with patch.object(dashboard_api, "import_registered_source", side_effect=import_one):
            with self.assertRaisesRegex(RuntimeError, "remote source blocked"):
                dashboard_api.import_host_sources(self.database, "remote-box")

        with self.database.connect(readonly=True) as conn:
            self.assertEqual(conn.execute("select count(*) from event_variants").fetchone()[0], 0)
            self.assertEqual(conn.execute("select count(*) from event_occurrences").fetchone()[0], 0)
        self.assertEqual(self.database.sources(host_key="remote-box")[1]["discovery_status"], "error")

    def test_local_host_commits_before_a_blocked_remote_host_import(self):
        self.database.register_source(_source("local-source", "local"))
        self.database.register_source(_source("remote-source", "remote-box"))
        remote_entered = threading.Event()
        release_remote = threading.Event()
        calls: list[str] = []

        def import_source(database, source, *args, **kwargs):
            host_key = str(source["host_key"])
            calls.append(host_key)
            if host_key == "local":
                database.add_event(
                    "local-source",
                    None,
                    _event("committed-before-remote", "2026-08-13T12:00:00Z", 11),
                    1,
                )
            if host_key == "remote-box":
                remote_entered.set()
                release_remote.wait(timeout=3)

        worker = threading.Thread(
            target=dashboard_api.refresh_enabled_sources,
            args=(self.path,),
            kwargs={"codex_root": self.path.parent / "codex", "claude_root": self.path.parent / "claude", "opencode_live_db": self.path.parent / "opencode" / "opencode.db"},
        )
        with patch.object(dashboard_api, "register_default_sources", return_value=self.database.sources()), patch.object(
            dashboard_api, "import_registered_source", side_effect=import_source
        ):
            worker.start()
            try:
                self.assertTrue(remote_entered.wait(timeout=3))
                with sqlite3.connect(f"file:{self.path}?mode=ro", uri=True) as independent:
                    visible = independent.execute(
                        "select host_key, event_key from event_variants"
                    ).fetchall()
                self.assertEqual(visible, [("local", "committed-before-remote")])
                self.assertEqual(calls[:2], ["local", "remote-box"])
            finally:
                release_remote.set()
                worker.join(timeout=3)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
