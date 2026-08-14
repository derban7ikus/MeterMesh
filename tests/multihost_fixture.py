"""Provider fixture and accounting harness for the multi-host work.

`docs/multihost-handoff.md` §12 lists what the pre-migration fixture must
contain. §5 lists what the schema 11 -> 12 migration must keep exactly equal.
This module builds that fixture from real provider files and imports it with
the product code, not by hand-writing a database.

It is loaded on both sides of the migration: `tests/schema11.py` runs this same
file against the schema 11 modules to build the `before` state, and the tests
run it against the working tree. Everything here must therefore keep working at
both schema versions -- `snapshot()` above all, which is the comparison itself
and may never mention a column that schema 11 does not have.

The fixture reproduces the pre-existing local defect of §2 on purpose: the
default Codex profile and the additional Codex-Work profile share one
deduplication scope today. `COLLISION_USAGE` names the payload that proves it.

state_5.sqlite holds host-absolute rollout paths, so the fixture is built at
test time under a caller-supplied root. Nothing here is committed as a binary.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import codex_usage
import dashboard_api
import unibase


# One token_count payload written into both profiles. Identical usage tuple and
# identical rate_limits, so make_dedup_key() returns one event_key for both.
COLLISION_USAGE = {
    "input_tokens": 900,
    "cached_input_tokens": 300,
    "output_tokens": 40,
    "reasoning_output_tokens": 10,
    "total_tokens": 950,
}
COLLISION_RATE_LIMITS = {"primary": {"used_percent": 41}}

# Both profiles carry a rollout at the same path relative to their sessions
# root, holding the same session id. Relative name and session id therefore
# identify nothing on their own.
SHARED_RELATIVE_ROLLOUT = "shared/rollout-shared.jsonl"
SHARED_SESSION_ID = "11111111-1111-4111-8111-111111111111"


def collision_event_key() -> str:
    """The one `event_key` both profiles produce today. §2's defect, in one value."""
    return codex_usage.make_dedup_key(COLLISION_USAGE, COLLISION_RATE_LIMITS)


def shared_stream_key() -> str:
    """The one `stream_key` both profiles produce today."""
    return unibase.stable_id("codex", "stream", SHARED_SESSION_ID)


def _usage(input_tokens, cached=0, output=0, reasoning=0):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output + reasoning,
    }


# One payload written three times inside the default profile: twice into its
# live sessions and once into its archived_sessions. One profile spans both
# directories, so this must stay one canonical event however the subtrees
# underneath are bound (§5, §12 test 6).
SAME_PROFILE_USAGE = _usage(120, 20, 8, 2)
SAME_PROFILE_RATE_LIMITS = {"primary": {"used_percent": 11}}


def same_profile_event_key() -> str:
    """The `event_key` the default profile repeats across both its directories."""
    return codex_usage.make_dedup_key(SAME_PROFILE_USAGE, SAME_PROFILE_RATE_LIMITS)


def _session_meta(session_id, model):
    return {
        "timestamp": "2026-07-16T11:59:00Z",
        "type": "session_meta",
        "payload": {"type": "session_meta", "id": session_id, "model": model},
    }


def _token(timestamp, last, rate_limits=None):
    return {
        "timestamp": timestamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": last, "total_token_usage": last},
            "rate_limits": rate_limits,
        },
    }


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _write_state(path: Path, rollouts: list[tuple[str, Path, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("drop table if exists threads")
        conn.execute("create table threads (id text primary key, rollout_path text, model text)")
        conn.executemany(
            "insert into threads values (?, ?, ?)",
            [(name, str(rollout), model) for name, rollout, model in rollouts],
        )
        conn.commit()
    finally:
        conn.close()


@dataclass(frozen=True)
class Fixture:
    """Where the built fixture lives. Every path is under `root`."""

    root: Path
    unibase_path: Path
    codex_root: Path
    codex_work_root: Path
    codex_backup_root: Path
    claude_root: Path
    opencode_root: Path
    state_path: Path

    def database(self) -> unibase.Unibase:
        return unibase.Unibase(self.unibase_path, migrate=False)


def fixture_from_paths(values: dict) -> Fixture:
    """Rebuild a `Fixture` from the plain paths a subprocess reported."""
    return Fixture(**{name: Path(value) for name, value in values.items()})


def build_codex_profiles(root: Path) -> Fixture:
    """Write the provider files and state_5.sqlite. No Unibase yet."""
    codex_root = root / ".codex"
    work_root = root / ".codex-work"
    backup_root = codex_root / "add_stat" / "backup-default" / ".codex"

    # Default profile, live sessions. The shared rollout holds the colliding
    # payload plus one payload only this profile has.
    default_shared_rows = [
        _session_meta(SHARED_SESSION_ID, "gpt-5-codex"),
        _token("2026-07-16T12:00:00Z", COLLISION_USAGE, COLLISION_RATE_LIMITS),
        _token("2026-07-16T12:01:00Z", SAME_PROFILE_USAGE, SAME_PROFILE_RATE_LIMITS),
    ]
    default_shared = _write_rows(codex_root / "sessions" / SHARED_RELATIVE_ROLLOUT, default_shared_rows)
    # Same telemetry again inside one profile: this must keep deduplicating.
    default_duplicate = _write_rows(codex_root / "sessions" / "other" / "rollout-default-b.jsonl", [
        _session_meta("22222222-2222-4222-8222-222222222222", "gpt-5-codex"),
        _token("2026-07-16T12:05:00Z", SAME_PROFILE_USAGE, SAME_PROFILE_RATE_LIMITS),
    ])
    # Archived sessions of the SAME profile. Reachable only through state_5.
    # Its second payload repeats the one in this profile's live sessions: one
    # profile spans both directories, so this pair must stay deduplicated even
    # after the profiles are split apart (§5, §12 test 6).
    default_archived = _write_rows(codex_root / "archived_sessions" / "rollout-default-archived.jsonl", [
        _session_meta("33333333-3333-4333-8333-333333333333", "gpt-5-codex"),
        _token("2026-07-16T12:10:00Z", _usage(200, 50, 12, 4), {"primary": {"used_percent": 21}}),
        _token("2026-07-16T12:11:00Z", SAME_PROFILE_USAGE, SAME_PROFILE_RATE_LIMITS),
    ])

    # Codex-Work profile. Same relative rollout path, same session id, and the
    # colliding payload, plus one payload only this profile has.
    work_shared = _write_rows(work_root / "sessions" / SHARED_RELATIVE_ROLLOUT, [
        _session_meta(SHARED_SESSION_ID, "gpt-5-codex"),
        _token("2026-07-16T13:00:00Z", COLLISION_USAGE, COLLISION_RATE_LIMITS),
        _token("2026-07-16T13:01:00Z", _usage(310, 60, 15, 5), {"primary": {"used_percent": 31}}),
    ])
    work_archived = _write_rows(work_root / "archived_sessions" / "rollout-work-archived.jsonl", [
        _session_meta("44444444-4444-4444-8444-444444444444", "gpt-5-codex"),
        _token("2026-07-16T13:10:00Z", _usage(420, 70, 18, 6), {"primary": {"used_percent": 41}}),
    ])

    # Live/backup duplication for the default profile only. §8: every backup
    # under the configured root's add_stat belongs to the default profile.
    _write_rows(backup_root / "sessions" / SHARED_RELATIVE_ROLLOUT, default_shared_rows)

    state_path = codex_root / "state_5.sqlite"
    _write_state(state_path, [
        ("default-shared", default_shared, "gpt-5-codex"),
        ("default-duplicate", default_duplicate, "gpt-5-codex"),
        ("default-archived", default_archived, "gpt-5-codex"),
        ("work-shared", work_shared, "gpt-5-codex"),
        ("work-archived", work_archived, "gpt-5-codex"),
    ])

    claude_root = root / ".claude"
    _write_rows(claude_root / "projects" / "project-a" / "session.jsonl", [
        _claude_event("event-1", "claude-session-1", "2026-07-16T12:00:00Z", 40, 10, 20, 6),
        # Repeated uuid: Claude deduplication must survive the profile sentinel.
        _claude_event("event-1", "claude-session-1", "2026-07-16T12:00:00Z", 40, 10, 20, 6),
        _claude_event("event-2", "claude-session-1", "2026-07-16T12:02:00Z", 15, 0, 5, 3),
    ])

    opencode_root = root / "opencode"
    _build_opencode_db(opencode_root / "opencode.db")

    return Fixture(
        root=root,
        unibase_path=root / "metermesh" / "unibase.sqlite3",
        codex_root=codex_root,
        codex_work_root=work_root,
        codex_backup_root=backup_root,
        claude_root=claude_root,
        opencode_root=opencode_root,
        state_path=state_path,
    )


def _claude_event(event_id, session_id, timestamp, input_tokens, cache_creation, cache_read, output_tokens):
    return {
        "type": "assistant",
        "uuid": event_id,
        "sessionId": session_id,
        "timestamp": timestamp,
        "message": {
            "role": "assistant",
            "model": "claude-sonnet-5",
            "content": [{"type": "text", "text": "private text is not indexed"}],
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
        },
    }


def _build_opencode_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            drop table if exists message;
            drop table if exists session;
            create table message(
                id text primary key,
                session_id text not null,
                time_created integer not null,
                time_updated integer not null,
                data text not null
            );
            create table session(
                id text primary key,
                title text,
                path text,
                tokens_input integer,
                tokens_output integer,
                tokens_reasoning integer,
                tokens_cache_read integer,
                tokens_cache_write integer,
                cost real
            );
            """
        )
        message = {
            "role": "assistant",
            "providerID": "openai",
            "modelID": "gpt-5.5",
            "time": {"completed": 1784206800000, "created": 1784206799000},
            "tokens": {"input": 55, "output": 9, "reasoning": 2, "cache": {"read": 12, "write": 4}},
            "cost": 0.25,
            "content": "private response text",
            "path": "/private/project",
        }
        conn.execute(
            "insert into message values (?, ?, ?, ?, ?)",
            ("message-1", "opencode-session-1", 1784206799000, 1784206800000, json.dumps(message)),
        )
        conn.commit()
    finally:
        conn.close()


def build_fixture(root: Path) -> Fixture:
    """Build the provider files and import them with the loaded product code."""
    fixture = build_codex_profiles(root)
    database = unibase.Unibase(fixture.unibase_path)
    with database.connect(readonly=True) as conn:
        version = int(conn.execute("pragma user_version").fetchone()[0])
    if version != unibase.SCHEMA_VERSION:
        raise RuntimeError(f"Fixture built at schema {version}, expected {unibase.SCHEMA_VERSION}")

    unibase.register_default_sources(
        database,
        codex_root=fixture.codex_root,
        claude_root=fixture.claude_root,
        opencode_root=fixture.opencode_root,
    )
    for source in database.sources():
        # Backups register disabled. The fixture needs the default profile's
        # backup indexed so live/backup deduplication is under test.
        if not source["enabled"]:
            database.set_source_enabled(str(source["source_id"]), True)

    for source in database.sources():
        dashboard_api.import_registered_source(
            database,
            dict(source),
            opencode_live_db=fixture.opencode_root / "opencode.db",
            codex_state_db=fixture.state_path,
        )
    database.rebuild_active_events()
    return fixture


@contextlib.contextmanager
def pinned_pricing():
    """Pin pricing so cost is deterministic and no network call is made."""
    pricing = {
        "source": "fixture",
        "url": "",
        "loaded_at": "fixture",
        "models": dashboard_api.FALLBACK_PRICING,
        "fallback": dashboard_api.FALLBACK_PRICING,
        "error": None,
    }
    with patch.object(dashboard_api, "load_pricing", return_value=pricing):
        yield


# ---------------------------------------------------------------------------
# Invariant harness
# ---------------------------------------------------------------------------

PROVIDERS = ("all", "codex", "claude", "opencode")

_VOLATILE_USAGE_KEYS = ("generated_at", "generation", "pricing", "host", "hosts")

_COUNT_QUERIES = {
    "sources": "select count(*) from sources",
    "source_files": "select count(*) from source_files",
    "content_blobs": "select count(*) from content_blobs",
    "logical_streams": "select count(*) from logical_streams",
    "event_variants": "select count(*) from event_variants",
    "event_occurrences": "select count(*) from event_occurrences",
    "canonical_events": "select count(*) from canonical_events",
    "active_events": "select count(*) from active_events",
    "conflicts": "select count(*) from canonical_events where conflict_state = 'conflict'",
    "stream_conflicts": "select count(*) from logical_streams where conflict_state = 'conflict'",
}


def _usage_snapshot(unibase_path: Path, provider: str) -> dict:
    data = dashboard_api.load_unibase_usage(
        unibase_path, "all", chart_range="all", provider=provider
    )
    return {key: value for key, value in data.items() if key not in _VOLATILE_USAGE_KEYS}


def _requests_snapshot(unibase_path: Path, provider: str) -> dict:
    data = dashboard_api.load_requests(
        unibase_path, provider=provider, range_name="all", page_size=100
    )
    # The correction rebuilds the active projection and therefore advances its
    # global generation even for providers whose rows did not change. The
    # invariant is about rows and surrogate-ID sums; normalize that volatile
    # envelope field while retaining the digest and max-event boundary.
    snapshot_parts = str(data["snapshot"]).split(":", 2)
    snapshot = ":".join(["0", *snapshot_parts[1:]]) if len(snapshot_parts) == 3 else data["snapshot"]
    return {
        "snapshot": snapshot,
        "total_top_level_rows": data["total_top_level_rows"],
        "total_pages": data["total_pages"],
        "items": data["items"],
    }


def _identity_snapshot(unibase_path: Path) -> dict:
    database = unibase.Unibase(unibase_path, migrate=False)
    with database.connect(readonly=True) as conn:
        counts = {name: int(conn.execute(sql).fetchone()[0]) for name, sql in _COUNT_QUERIES.items()}
        return {
            "counts": counts,
            "sources": [
                tuple(row) for row in conn.execute(
                    "select source_id, provider, kind, relative_name, enabled, priority"
                    " from sources order by source_id"
                )
            ],
            # Stored key bytes. §5 requires these unchanged across the migration.
            "source_files": [
                tuple(row) for row in conn.execute(
                    "select s.source_id, sf.relative_path, sf.file_kind, sf.size, sf.content_hash"
                    " from source_files sf join sources s on s.source_id = sf.source_id"
                    " order by s.source_id, sf.relative_path"
                )
            ],
            "canonical_events": [
                tuple(row) for row in conn.execute(
                    "select provider, event_key, conflict_state from canonical_events"
                    " order by provider, event_key"
                )
            ],
            "logical_streams": [
                tuple(row) for row in conn.execute(
                    "select provider, stream_key, conflict_state from logical_streams"
                    " order by provider, stream_key"
                )
            ],
            "occurrences_per_canonical": [
                tuple(row) for row in conn.execute(
                    """
                    with canonical_counts as (
                        select provider, event_key, count(*) canonical_count
                        from canonical_events
                        group by provider, event_key
                    ), distinct_occurrences as (
                        select distinct event_variant_id, source_id, source_file_id
                        from event_occurrences
                    ), single_canonical as (
                        select ce.provider, ce.event_key, ce.selected_variant_id, count(*) occurrence_count
                        from canonical_events ce
                        join canonical_counts cc
                          on cc.provider = ce.provider and cc.event_key = ce.event_key
                         and cc.canonical_count = 1
                        join event_variants ev
                          on ev.provider = ce.provider and ev.event_key = ce.event_key
                        join distinct_occurrences occurrence
                          on occurrence.event_variant_id = ev.event_variant_id
                        group by ce.provider, ce.event_key, ce.selected_variant_id
                    ), split_canonical as (
                        select ce.provider, ce.event_key, ce.selected_variant_id, count(*) occurrence_count
                        from canonical_events ce
                        join canonical_counts cc
                          on cc.provider = ce.provider and cc.event_key = ce.event_key
                         and cc.canonical_count > 1
                        join distinct_occurrences occurrence
                          on occurrence.event_variant_id = ce.selected_variant_id
                        group by ce.provider, ce.event_key, ce.selected_variant_id
                    )
                    select provider, event_key, selected_variant_id, occurrence_count
                    from single_canonical
                    union all
                    select provider, event_key, selected_variant_id, occurrence_count
                    from split_canonical
                    order by provider, event_key, selected_variant_id
                    """
                )
            ],
            "sessions_per_provider": [
                tuple(row) for row in conn.execute(
                    """
                    with selected_variant_groups as (
                        select ae.provider, ae.stream_key, ae.event_key,
                               count(distinct ce.selected_variant_id) selected_variant_count
                        from active_events ae
                        join canonical_events ce on ce.canonical_event_id = ae.canonical_event_id
                        group by ae.provider, ae.stream_key, ae.event_key
                    ), stream_groups as (
                        select provider, stream_key,
                               max(case when selected_variant_count > 1
                                        then selected_variant_count - 1 else 0 end) extra_sessions
                        from selected_variant_groups
                        group by provider, stream_key
                    )
                    select provider, count(*) + coalesce(sum(extra_sessions), 0)
                    from stream_groups
                    group by provider order by provider
                    """
                )
            ],
        }


def snapshot(unibase_path: Path) -> dict:
    """Capture everything the migration must preserve, per §5 and §15."""
    with pinned_pricing():
        return {
            "identity": _identity_snapshot(unibase_path),
            "usage": {provider: _usage_snapshot(unibase_path, provider) for provider in PROVIDERS},
            "requests": {provider: _requests_snapshot(unibase_path, provider) for provider in PROVIDERS},
        }


def json_normalized(value):
    """Round-trip through JSON, so a tuple and the list it became compare equal.

    A snapshot taken in another process arrives as JSON. Both sides have to be
    normalized the same way before `differences()` can mean anything.
    """
    return json.loads(json.dumps(value))


def differences(before: dict, after: dict, _path: str = "") -> list[str]:
    """Dotted paths where two snapshots disagree, for a readable failure."""
    if isinstance(before, dict) and isinstance(after, dict):
        found = []
        for key in sorted(set(before) | set(after)):
            child = f"{_path}.{key}" if _path else str(key)
            if key not in before:
                found.append(f"{child}: added")
            elif key not in after:
                found.append(f"{child}: removed")
            else:
                found.extend(differences(before[key], after[key], child))
        return found
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return [f"{_path}: length {len(before)} -> {len(after)}"]
        found = []
        for index, (left, right) in enumerate(zip(before, after)):
            found.extend(differences(left, right, f"{_path}[{index}]"))
        return found
    if before != after:
        return [f"{_path}: {before!r} -> {after!r}"]
    return []
