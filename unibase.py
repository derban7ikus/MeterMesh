"""MeterMesh app-owned usage index, source registry, and query projection."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import hashlib
import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, NamedTuple


SCHEMA_VERSION = 12
DEFAULT_UNIBASE_DB = Path.home() / ".metermesh" / "unibase.sqlite3"
PROVIDERS = ("codex", "claude", "opencode")
MIGRATION_BACKUP_SUFFIX = ".pre-migration-11.bak"

# Identity dimensions of schema 12 (docs/multihost-handoff.md §3, §4).
#
# `host_key` names the machine an event was observed on. It holds LOCAL_HOST_KEY
# for everything this process indexes itself; Stage B gives it other values.
#
# `profile_key` names the accounting and deduplication scope. For Codex it spans
# both the `sessions` and the `archived_sessions` directory of one profile. For
# Claude and OpenCode it is a provider-specific deterministic sentinel: those
# providers have one profile, and a nullable column would silently stop
# deduplicating them, because SQLite treats every NULL in a UNIQUE index as
# distinct.
LOCAL_HOST_KEY = "local"
ALL_HOST_KEY = "all"
LOCAL_HOST_DISPLAY_NAME = "This device"
CODEX_DEFAULT_PROFILE_KEY = "codex:default"
CLAUDE_PROFILE_KEY = "claude:default"
OPENCODE_PROFILE_KEY = "opencode:default"
DEFAULT_PROFILE_KEYS = {
    "codex": CODEX_DEFAULT_PROFILE_KEY,
    "claude": CLAUDE_PROFILE_KEY,
    "opencode": OPENCODE_PROFILE_KEY,
}

# A Codex subtree binding is either a compatibility fallback carried over from
# schema 11 or a mapping proven from a complete state_5.sqlite inventory. A
# sentinel alone cannot tell the two apart, and the §6 lifecycle rules depend on
# the difference.
BINDING_FALLBACK_UNRESOLVED = "fallback_unresolved"
BINDING_PROVEN = "proven"

# Results returned by the transactional Codex profile-binding operation. Keep
# these separate from the persisted binding-status values above: callers use
# them to decide whether a candidate can be admitted, while the database
# values describe the lifecycle of a registered subtree.
CODEX_BINDING_RESULT_NO_RELEVANT_SUBTREES = "no_relevant_subtrees"
CODEX_BINDING_RESULT_UNMAPPED = "unmapped"
CODEX_BINDING_RESULT_AMBIGUOUS = "ambiguous"
CODEX_BINDING_RESULT_ALREADY_PROVEN = "already_proven"
CODEX_BINDING_RESULT_PROVEN = BINDING_PROVEN

# `external:` is nine characters and SQLite's substr() positions are
# one-based, so the opaque subtree begins at position ten. Keep the expression
# in one place; callers substitute an appropriately qualified path column.
CODEX_SUBTREE_KEY_SQL = "substr({path}, 10, instr(substr({path}, 10), ':') - 1)"
CODEX_SUBTREE_KEY_VALID_SQL = "instr(substr({path}, 10), ':') > 1"

SOURCE_PRIORITIES = {"live": 1000, "normalized_backup": 500, "legacy_backup": 400}
SNAPSHOT_FORMAT = "metermesh-provider-snapshot"
MAX_SAFE_ERROR_LENGTH = 240
DEFAULT_NON_WORKING_WEEKDAYS = [5, 6]
HOST_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")


def fnv1a32_utf8(value: str) -> int:
    result = 2166136261
    for byte in value.encode("utf-8"):
        result = ((result ^ byte) * 16777619) & 0xFFFFFFFF
    return result


def normalize_non_working_weekdays(value: object) -> list[int]:
    if not isinstance(value, list) or any(type(day) is not int for day in value):
        raise ValueError("Invalid non-working weekdays")
    days = sorted(value)
    if len(days) != len(set(days)) or any(day < 0 or day > 6 for day in days) or len(days) == 7:
        raise ValueError("Invalid non-working weekdays")
    return days


def load_non_working_weekdays(value: object) -> list[int]:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return normalize_non_working_weekdays(parsed)
    except (json.JSONDecodeError, TypeError, ValueError):
        return list(DEFAULT_NON_WORKING_WEEKDAYS)


def _assign_model_color_slot_conn(conn: sqlite3.Connection, model: str) -> int:
    row = conn.execute("select color_slot from known_models where model = ?", (model,)).fetchone()
    if row is None:
        raise ValueError("Unknown model")
    if row[0] is not None:
        return int(row[0])
    slot = int(conn.execute(
        "select coalesce(max(color_slot), -1) + 1 from known_models"
    ).fetchone()[0])
    conn.execute("update known_models set color_slot = ? where model = ?", (slot, model))
    return slot


def _assign_missing_model_color_slots_conn(conn: sqlite3.Connection) -> None:
    models = [
        str(row[0])
        for row in conn.execute("select model from known_models where color_slot is null").fetchall()
    ]
    for model in sorted(models, key=lambda value: (fnv1a32_utf8(value), value)):
        _assign_model_color_slot_conn(conn, model)


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


class BorrowedConnection:
    """Keep nested repository helpers inside one outer source transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, sql: str, parameters=()):
        if sql.strip().lower().startswith("begin"):
            return self._connection.execute("select 1")
        return self._connection.execute(sql, parameters)

    def executemany(self, sql: str, parameters):
        return self._connection.executemany(sql, parameters)

    def executescript(self, sql: str):
        return self._connection.executescript(sql)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def resolve_unibase_path(cli_value: Path | str | None = None, environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    value = cli_value or env.get("METERMESH_UNIBASE_DB") or DEFAULT_UNIBASE_DB
    return Path(value).expanduser()


def default_opencode_data_dir(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    xdg_data_home = env.get("XDG_DATA_HOME")
    return (Path(xdg_data_home).expanduser() if xdg_data_home else Path.home() / ".local" / "share") / "opencode"


def sanitize_error(error: BaseException | str | None) -> str | None:
    if error is None:
        return None
    text = str(error).replace("\r", " ").replace("\n", " ")
    for prefix in (str(Path.home()), os.getcwd()):
        if prefix:
            text = text.replace(prefix, "~")
    text = re.sub(r"(?<![\w.-])(?:[A-Za-z]:[\\/]|/)[^,;\n]+", "<path>", text)
    return text[:MAX_SAFE_ERROR_LENGTH]


def stable_id(*parts: object) -> str:
    digest = hashlib.sha256("\x1f".join(str(part) for part in parts).encode("utf-8")).hexdigest()
    return digest[:24]


def migration_backup_path(path: Path | str) -> Path:
    """Return the durable pre-11-to-12 recovery copy for one Unibase."""
    database_path = Path(path).expanduser()
    return database_path.with_name(database_path.name + MIGRATION_BACKUP_SUFFIX)


def safe_display_label(value: object, fallback: str) -> str:
    text = str(value or fallback).replace("\r", " ").replace("\n", " ").strip()
    if "/" in text or "\\" in text:
        text = text.replace("\\", "/").rstrip("/").split("/")[-1]
    return (text or fallback)[:120]


def validate_host_key(value: object) -> str:
    """Validate an opaque host key without allowing paths or query fragments."""
    host_key = str(value or "").strip()
    if host_key == ALL_HOST_KEY or not HOST_KEY_PATTERN.fullmatch(host_key):
        raise ValueError("Invalid host key")
    return host_key


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=30, check_same_thread=False, factory=ClosingConnection
        )
        conn.execute("pragma query_only = on")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False, factory=ClosingConnection)
        conn.execute("pragma journal_mode = wal")
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys = on")
    conn.execute("pragma busy_timeout = 30000")
    return conn


def _create_verified_migration_backup(conn: sqlite3.Connection, database_path: Path) -> Path:
    """Create and verify the recovery copy before rebuilding schema 11 tables.

    The temporary file is renamed only after SQLite's integrity and foreign-key
    checks pass, so a failed backup can never be mistaken for a recovery point.
    """
    backup_path = migration_backup_path(database_path)
    temporary_path = backup_path.with_name(f".{backup_path.name}.tmp")
    temporary_path.unlink(missing_ok=True)
    try:
        destination = sqlite3.connect(temporary_path, timeout=30, check_same_thread=False)
        try:
            conn.backup(destination)
            destination.commit()
        finally:
            destination.close()

        with _connect(temporary_path, readonly=True) as verification:
            integrity = verification.execute("pragma integrity_check").fetchone()
            if integrity is None or str(integrity[0]).lower() != "ok":
                raise RuntimeError("SQLite integrity check failed")
            foreign_key_violations = verification.execute("pragma foreign_key_check").fetchall()
            if foreign_key_violations:
                raise RuntimeError(
                    f"SQLite foreign-key check failed with {len(foreign_key_violations)} violation(s)"
                )
            if int(verification.execute("pragma user_version").fetchone()[0]) != 11:
                raise RuntimeError("Migration backup has the wrong schema version")

        with temporary_path.open("rb") as backup_file:
            os.fsync(backup_file.fileno())
        os.replace(temporary_path, backup_path)
        try:
            directory_fd = os.open(backup_path.parent, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        return backup_path
    except Exception as exc:
        temporary_path.unlink(missing_ok=True)
        raise RuntimeError("Could not create and verify the pre-migration Unibase backup") from exc


MIGRATION_1 = """
create table app_settings (
    id integer primary key check (id = 1),
    revision integer not null default 1,
    merge_models_across_providers integer not null default 1,
    ignore_codex_auto_review integer not null default 0,
    experimental_codex_deduplication integer not null default 0,
    ignore_failed_requests integer not null default 0,
    legacy_preference_migrated integer not null default 0,
    non_working_weekdays text not null default '[5,6]',
    generation integer not null default 0,
    binding_revision integer not null default 0,
    lifecycle_epoch integer not null default 0,
    state text not null default 'ready',
    created_at text not null,
    updated_at text not null
);

create table disabled_models (
    model text primary key,
    created_at text not null
);

create table known_models (
    model text primary key,
    first_seen_at text not null,
    last_seen_at text not null,
    color_slot integer
);

create table hosts (
    host_key text primary key,
    display_name text not null,
    is_local integer not null default 0 check (is_local in (0, 1)),
    created_at text not null,
    updated_at text not null,
    check ((host_key = 'local') = (is_local = 1))
);

create unique index one_local_host on hosts(is_local) where is_local = 1;

create table sources (
    source_id text primary key,
    host_key text not null,
    provider text not null check (provider in ('codex', 'claude', 'opencode')),
    kind text not null check (kind in ('live', 'normalized_backup', 'legacy_backup')),
    root_path text not null,
    relative_name text not null,
    label text not null,
    enabled integer not null,
    priority integer not null,
    snapshot_id text,
    snapshot_date text,
    discovery_status text not null default 'not_indexed',
    stale integer not null default 0,
    last_successful_generation integer,
    file_count integer not null default 0,
    event_count integer not null default 0,
    last_successful_scan text,
    error text,
    inventory_signature text,
    stable_inventory_count integer not null default 0,
    created_at text not null,
    updated_at text not null,
    unique(host_key, provider, kind, relative_name)
);

-- One physical `sessions` or `archived_sessions` directory maps to one Codex
-- profile. `subtree_key` is the opaque namespace already stored inside
-- `external:<subtree_key>:<file_key>` source-file keys. No discovered path is
-- ever persisted here (§4).
create table codex_subtrees (
    host_key text not null,
    subtree_key text not null,
    profile_key text not null,
    binding_status text not null check (binding_status in ('fallback_unresolved', 'proven')),
    binding_revision integer not null default 0,
    first_seen_at text not null,
    primary key(host_key, subtree_key)
);

create table source_files (
    source_file_id integer primary key,
    source_id text not null references sources(source_id) on delete cascade,
    relative_path text not null,
    file_kind text not null,
    size integer not null default 0,
    mtime_ns integer not null default 0,
    file_generation integer not null default 1,
    complete_offset integer not null default 0,
    content_hash text,
    scan_generation integer not null default 0,
    parser_version integer not null default 1,
    schema_fingerprint text,
    change_cursor text,
    unique(source_id, relative_path)
);

create table content_blobs (
    blob_id integer primary key,
    sha256 text not null,
    size integer not null,
    parsed_provider text,
    parser_version integer,
    created_at text not null,
    unique(sha256, size)
);

create table logical_streams (
    stream_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    stream_key text not null,
    model text,
    native_provider_id text,
    conflict_state text not null default 'clean',
    unique(host_key, profile_key, provider, stream_key)
);

create table record_variants (
    record_variant_id integer primary key,
    stream_id integer not null references logical_streams(stream_id) on delete cascade,
    record_key text not null,
    record_type text not null,
    timestamp_utc text,
    sequence_no integer,
    metadata_json text not null,
    normalized_hash text not null,
    unique(stream_id, record_key, normalized_hash)
);

create table record_occurrences (
    record_variant_id integer not null references record_variants(record_variant_id) on delete cascade,
    source_file_id integer not null references source_files(source_file_id) on delete cascade,
    byte_offset integer,
    scan_generation integer not null,
    primary key(record_variant_id, source_file_id, byte_offset)
);

create table event_variants (
    event_variant_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    stream_key text not null,
    timestamp_utc text not null,
    occurred_at integer not null,
    model text not null,
    native_provider_id text,
    semantics text not null,
    classification text not null,
    input_tokens integer not null default 0,
    cache_read_tokens integer not null default 0,
    cache_write_tokens integer not null default 0,
    output_tokens integer not null default 0,
    reasoning_tokens integer not null default 0,
    cost_usd real,
    cost_kind text not null default 'unavailable',
    failed integer not null default 0,
    payload_hash text not null,
    created_at text not null,
    unique(host_key, profile_key, provider, event_key, payload_hash)
);

create table event_occurrences (
    event_variant_id integer not null references event_variants(event_variant_id) on delete cascade,
    source_id text not null references sources(source_id) on delete cascade,
    source_file_id integer references source_files(source_file_id) on delete cascade,
    scan_generation integer not null,
    primary key(event_variant_id, source_id, source_file_id)
);

create table canonical_events (
    canonical_event_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    conflict_state text not null default 'clean',
    selected_variant_id integer references event_variants(event_variant_id),
    unique(host_key, profile_key, provider, event_key)
);

create index canonical_events_conflicts_provider
on canonical_events(provider) where conflict_state = 'conflict';

create table active_events (
    canonical_event_id integer primary key references canonical_events(canonical_event_id) on delete cascade,
    event_variant_id integer not null references event_variants(event_variant_id),
    generation integer not null,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    stream_key text not null,
    timestamp_utc text not null,
    occurred_at integer not null,
    model text not null,
    native_provider_id text,
    semantics text not null,
    classification text not null,
    input_tokens integer not null,
    cache_read_tokens integer not null,
    cache_write_tokens integer not null,
    output_tokens integer not null,
    reasoning_tokens integer not null,
    cost_usd real,
    cost_kind text not null,
    failed integer not null default 0
);

create index active_events_provider_time on active_events(provider, occurred_at desc, canonical_event_id desc);
create index active_events_provider_model_time on active_events(provider, model, occurred_at);
create index active_events_stream on active_events(provider, stream_key);
create index active_events_time on active_events(occurred_at desc, canonical_event_id desc);

create table diagnostic_events (
    diagnostic_id integer primary key,
    provider text not null,
    source_id text,
    kind text not null,
    count integer not null default 1,
    details text,
    generation integer not null,
    created_at text not null
);

create table operations (
    operation_id text primary key,
    kind text not null,
    state text not null,
    progress_current integer not null default 0,
    progress_total integer not null default 0,
    generation integer,
    error text,
    created_at text not null,
    updated_at text not null
);

create unique index one_active_operation
on operations((1)) where state in ('queued', 'running');
"""


# --- schema 11 -> 12 ---------------------------------------------------------
#
# Widening identity is a table rebuild, not a column add: a `unique(...)` table
# constraint builds an implicit index that SQLite cannot drop. Each identity
# table is therefore recreated with its schema 12 definition, refilled with
# explicit surrogate IDs so every existing ID is preserved exactly, then
# renamed into place. `event_occurrences` and `source_files` gain nothing; they
# inherit host and profile through their parents (§4).
#
# The bodies below must stay identical to the ones in MIGRATION_1, so that a
# migrated database and a freshly created one have the same layout.
# `test_migration_11_to_12.py` asserts exactly that.

_MIGRATION_12_TABLES = (
    (
        "sources",
        """
create table sources_new (
    source_id text primary key,
    host_key text not null,
    provider text not null check (provider in ('codex', 'claude', 'opencode')),
    kind text not null check (kind in ('live', 'normalized_backup', 'legacy_backup')),
    root_path text not null,
    relative_name text not null,
    label text not null,
    enabled integer not null,
    priority integer not null,
    snapshot_id text,
    snapshot_date text,
    discovery_status text not null default 'not_indexed',
    stale integer not null default 0,
    last_successful_generation integer,
    file_count integer not null default 0,
    event_count integer not null default 0,
    last_successful_scan text,
    error text,
    inventory_signature text,
    stable_inventory_count integer not null default 0,
    created_at text not null,
    updated_at text not null,
    unique(host_key, provider, kind, relative_name)
)
        """,
        """
insert into sources_new(
    source_id, host_key, provider, kind, root_path, relative_name, label, enabled, priority,
    snapshot_id, snapshot_date, discovery_status, stale, last_successful_generation, file_count,
    event_count, last_successful_scan, error, inventory_signature, stable_inventory_count,
    created_at, updated_at
)
select source_id, :host, provider, kind, root_path, relative_name, label, enabled, priority,
       snapshot_id, snapshot_date, discovery_status, stale, last_successful_generation, file_count,
       event_count, last_successful_scan, error, inventory_signature, stable_inventory_count,
       created_at, updated_at
from sources
        """,
        (),
    ),
    (
        "logical_streams",
        """
create table logical_streams_new (
    stream_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    stream_key text not null,
    model text,
    native_provider_id text,
    conflict_state text not null default 'clean',
    unique(host_key, profile_key, provider, stream_key)
)
        """,
        """
insert into logical_streams_new(
    stream_id, host_key, profile_key, provider, stream_key, model, native_provider_id, conflict_state
)
select stream_id, :host, {profile}, provider, stream_key, model, native_provider_id, conflict_state
from logical_streams
        """,
        (),
    ),
    (
        "event_variants",
        """
create table event_variants_new (
    event_variant_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    stream_key text not null,
    timestamp_utc text not null,
    occurred_at integer not null,
    model text not null,
    native_provider_id text,
    semantics text not null,
    classification text not null,
    input_tokens integer not null default 0,
    cache_read_tokens integer not null default 0,
    cache_write_tokens integer not null default 0,
    output_tokens integer not null default 0,
    reasoning_tokens integer not null default 0,
    cost_usd real,
    cost_kind text not null default 'unavailable',
    failed integer not null default 0,
    payload_hash text not null,
    created_at text not null,
    unique(host_key, profile_key, provider, event_key, payload_hash)
)
        """,
        """
insert into event_variants_new(
    event_variant_id, host_key, profile_key, provider, event_key, stream_key, timestamp_utc,
    occurred_at, model, native_provider_id, semantics, classification, input_tokens,
    cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_kind,
    failed, payload_hash, created_at
)
select event_variant_id, :host, {profile}, provider, event_key, stream_key, timestamp_utc,
       occurred_at, model, native_provider_id, semantics, classification, input_tokens,
       cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_kind,
       failed, payload_hash, created_at
from event_variants
        """,
        (),
    ),
    (
        "canonical_events",
        """
create table canonical_events_new (
    canonical_event_id integer primary key,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    conflict_state text not null default 'clean',
    selected_variant_id integer references event_variants(event_variant_id),
    unique(host_key, profile_key, provider, event_key)
)
        """,
        """
insert into canonical_events_new(
    canonical_event_id, host_key, profile_key, provider, event_key, conflict_state, selected_variant_id
)
select canonical_event_id, :host, {profile}, provider, event_key, conflict_state, selected_variant_id
from canonical_events
        """,
        (
            "create index canonical_events_conflicts_provider"
            " on canonical_events(provider) where conflict_state = 'conflict'",
        ),
    ),
    (
        "active_events",
        """
create table active_events_new (
    canonical_event_id integer primary key references canonical_events(canonical_event_id) on delete cascade,
    event_variant_id integer not null references event_variants(event_variant_id),
    generation integer not null,
    host_key text not null,
    profile_key text not null,
    provider text not null,
    event_key text not null,
    stream_key text not null,
    timestamp_utc text not null,
    occurred_at integer not null,
    model text not null,
    native_provider_id text,
    semantics text not null,
    classification text not null,
    input_tokens integer not null,
    cache_read_tokens integer not null,
    cache_write_tokens integer not null,
    output_tokens integer not null,
    reasoning_tokens integer not null,
    cost_usd real,
    cost_kind text not null,
    failed integer not null default 0
)
        """,
        """
insert into active_events_new(
    canonical_event_id, event_variant_id, generation, host_key, profile_key, provider, event_key,
    stream_key, timestamp_utc, occurred_at, model, native_provider_id, semantics, classification,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd,
    cost_kind, failed
)
select canonical_event_id, event_variant_id, generation, :host, {profile}, provider, event_key,
       stream_key, timestamp_utc, occurred_at, model, native_provider_id, semantics, classification,
       input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd,
       cost_kind, failed
from active_events
        """,
        (
            "create index active_events_provider_time"
            " on active_events(provider, occurred_at desc, canonical_event_id desc)",
            "create index active_events_provider_model_time on active_events(provider, model, occurred_at)",
            "create index active_events_stream on active_events(provider, stream_key)",
            "create index active_events_time on active_events(occurred_at desc, canonical_event_id desc)",
        ),
    ),
)

_MIGRATION_12_CODEX_SUBTREES = """
create table if not exists codex_subtrees (
    host_key text not null,
    subtree_key text not null,
    profile_key text not null,
    binding_status text not null check (binding_status in ('fallback_unresolved', 'proven')),
    binding_revision integer not null default 0,
    first_seen_at text not null,
    primary key(host_key, subtree_key)
)
"""

_MIGRATION_12_HOSTS = """
create table if not exists hosts (
    host_key text primary key,
    display_name text not null,
    is_local integer not null default 0 check (is_local in (0, 1)),
    created_at text not null,
    updated_at text not null,
    check ((host_key = 'local') = (is_local = 1))
);
create unique index if not exists one_local_host on hosts(is_local) where is_local = 1;
"""


def _ensure_host_registry_conn(conn: sqlite3.Connection) -> None:
    """Ensure the Stage B registry exists and always has the local host."""
    conn.execute(
        """
        create table if not exists hosts (
            host_key text primary key,
            display_name text not null,
            is_local integer not null default 0 check (is_local in (0, 1)),
            created_at text not null,
            updated_at text not null,
            check ((host_key = 'local') = (is_local = 1))
        )
        """
    )
    conn.execute("create unique index if not exists one_local_host on hosts(is_local) where is_local = 1")
    now = utc_now()
    conn.execute(
        """
        insert into hosts(host_key, display_name, is_local, created_at, updated_at)
        values (?, ?, 1, ?, ?)
        on conflict(host_key) do nothing
        """,
        (LOCAL_HOST_KEY, LOCAL_HOST_DISPLAY_NAME, now, now),
    )

# Every pre-existing `external:<subtree_key>:<file_key>` source-file key names a
# subtree that already exists. The baseline binds all of them to the default
# profile as an unresolved fallback, which is what keeps the schema 11
# projection exactly unchanged (§6 rule 1).
_MIGRATION_12_SEED_SUBTREES = f"""
insert or ignore into codex_subtrees(
    host_key, subtree_key, profile_key, binding_status, binding_revision, first_seen_at
)
select distinct :host,
       {CODEX_SUBTREE_KEY_SQL.format(path="sf.relative_path")},
       :profile, :status, 0, :now
from source_files sf
join sources s on s.source_id = sf.source_id
where s.provider = 'codex' and sf.relative_path like 'external:%'
  and {CODEX_SUBTREE_KEY_VALID_SQL.format(path="sf.relative_path")}
"""


def default_profile_case(column: str = "provider") -> str:
    """SQL that maps a provider column to its default profile sentinel."""
    branches = " ".join(
        f"when '{provider}' then '{profile_key}'"
        for provider, profile_key in DEFAULT_PROFILE_KEYS.items()
    )
    return f"case {column} {branches} else {column} || ':default' end"


def _migrate_11_to_12(conn: sqlite3.Connection) -> None:
    """Write the schema 12 baseline. It must move no number (§6 rule 1).

    Every pre-existing row takes the local host and its provider's default
    profile sentinel, so the schema 11 projection stays exactly as it was. The
    proven split and merge of §5 is a later correction, not part of this step.
    """
    profile = default_profile_case()
    parameters = {"host": LOCAL_HOST_KEY}
    # `pragma foreign_keys` is a no-op inside a transaction, and connections
    # open with it on, so it has to be turned off before the rebuild begins.
    conn.execute("pragma foreign_keys = off")
    try:
        conn.execute("begin immediate")
        for table, create_sql, copy_sql, indexes in _MIGRATION_12_TABLES:
            conn.execute(create_sql.strip())
            conn.execute(copy_sql.strip().format(profile=profile), parameters)
            conn.execute(f"drop table {table}")
            conn.execute(f"alter table {table}_new rename to {table}")
            for index_sql in indexes:
                conn.execute(index_sql)
        columns = {row[1] for row in conn.execute("pragma table_info(app_settings)")}
        if "binding_revision" not in columns:
            conn.execute("alter table app_settings add column binding_revision integer not null default 0")
        if "lifecycle_epoch" not in columns:
            conn.execute("alter table app_settings add column lifecycle_epoch integer not null default 0")
        _ensure_host_registry_conn(conn)
        conn.execute(_MIGRATION_12_CODEX_SUBTREES.strip())
        conn.execute(
            _MIGRATION_12_SEED_SUBTREES.strip(),
            {
                "host": LOCAL_HOST_KEY,
                "profile": CODEX_DEFAULT_PROFILE_KEY,
                "status": BINDING_FALLBACK_UNRESOLVED,
                "now": utc_now(),
            },
        )
        violations = conn.execute("pragma foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Schema 12 migration left {len(violations)} foreign key violations")
        conn.execute("pragma user_version = 12")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("pragma foreign_keys = on")


class OperationLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    @contextlib.contextmanager
    def acquire(self, key: str) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(key, threading.RLock())
        with lock:
            yield


OPERATION_LOCKS = OperationLocks()


def maintenance_lock_key(path: Path | str) -> str:
    """Return the process-wide maintenance lock for one canonical database.

    Every writer that can change a staged database's settings, registry, source
    registry, or projection must use this same key.  A path-less lock lets a
    Full reindex compare epochs and then lose a write in the gap before the
    wholesale SQLite backup.
    """
    return f"maintenance:{Path(path).expanduser().resolve()}"


@dataclass(frozen=True)
class DiscoveredSource:
    source_id: str
    provider: str
    kind: str
    root_path: Path
    relative_name: str
    label: str
    enabled: bool
    priority: int
    snapshot_id: str | None
    snapshot_date: str | None
    status: str
    inventory_signature: str | None = None
    host_key: str = LOCAL_HOST_KEY


# The identity columns, in the order `event_identity()` reports them. Written
# out once so no query can key on part of the tuple by accident.
EVENT_IDENTITY_COLUMNS = ("host_key", "profile_key", "provider", "event_key")
_EVENT_IDENTITY_MATCH = " and ".join(f"{column} = ?" for column in EVENT_IDENTITY_COLUMNS)


class EventIdentity(NamedTuple):
    """The named, tuple-compatible identity carried through writer paths."""

    host_key: str
    profile_key: str
    provider: str
    event_key: str


class EventScope(NamedTuple):
    """The provider scope shared by source-key reconciliation queries."""

    host_key: str
    profile_key: str
    provider: str


def event_identity(event: dict) -> EventIdentity:
    """The identity every event write and every dirty key is keyed on (§4).

    `profile_key` is required. A Codex event that quietly took the default
    profile because a caller forgot to name one would merge two profiles again,
    which is the defect this schema exists to remove. `host_key` defaults to the
    local host until the host registry of Stage B gives it other values.
    """
    return EventIdentity(
        str(event.get("host_key") or LOCAL_HOST_KEY),
        str(event["profile_key"]),
        str(event["provider"]),
        str(event["event_key"]),
    )


class Unibase:
    def __init__(self, path: Path | str, *, migrate: bool = True) -> None:
        self.path = Path(path).expanduser()
        self._local = threading.local()
        if migrate:
            self.migrate()

    def connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        transaction = getattr(self._local, "transaction", None)
        if transaction is not None:
            return BorrowedConnection(transaction)
        return _connect(self.path, readonly=readonly)

    @contextlib.contextmanager
    def source_transaction(self) -> Iterator[None]:
        if getattr(self._local, "transaction", None) is not None:
            yield
            return
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)):
            connection = _connect(self.path)
            connection.execute("begin immediate")
            self._local.transaction = connection
            try:
                yield
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                del self._local.transaction
                connection.close()

    def migrate(self) -> None:
        with OPERATION_LOCKS.acquire(f"db:{self.path}"):
            with _connect(self.path) as conn:
                version = int(conn.execute("pragma user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise RuntimeError(f"Unibase schema {version} is newer than supported schema {SCHEMA_VERSION}")
                if version == 0:
                    try:
                        conn.executescript("begin immediate;\n" + MIGRATION_1)
                        now = utc_now()
                        conn.execute(
                            "insert into app_settings(id, created_at, updated_at) values (1, ?, ?)",
                            (now, now),
                        )
                        conn.execute(
                            "insert into hosts(host_key, display_name, is_local, created_at, updated_at)"
                            " values (?, ?, 1, ?, ?)",
                            (LOCAL_HOST_KEY, LOCAL_HOST_DISPLAY_NAME, now, now),
                        )
                        conn.execute(f"pragma user_version = {SCHEMA_VERSION}")
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                elif version == 1:
                    conn.executescript(
                        """
                        begin immediate;
                        update operations
                        set state = 'failed', error = 'Superseded during schema migration'
                        where state in ('queued', 'running')
                          and operation_id not in (
                              select operation_id from operations
                              where state in ('queued', 'running')
                              order by created_at desc limit 1
                          );
                        create unique index if not exists one_active_operation
                        on operations((1)) where state in ('queued', 'running');
                        pragma user_version = 2;
                        commit;
                        """
                    )
                    version = 2
                if version == 2:
                    conn.execute("begin immediate")
                    rows = conn.execute(
                        """
                        select sf.source_file_id, sf.relative_path, s.provider
                        from source_files sf
                        join sources s on s.source_id = sf.source_id
                        """
                    ).fetchall()
                    for row in rows:
                        relative_path = str(row["relative_path"])
                        if relative_path.startswith("file:"):
                            safe_path = relative_path
                        elif re.fullmatch(r"[0-9a-f]{24}", relative_path):
                            safe_path = f"file:{relative_path}"
                        else:
                            safe_path = f'file:{stable_id(row["provider"], "source-file", relative_path)}'
                        conn.execute(
                            "update source_files set relative_path = ? where source_file_id = ?",
                            (safe_path, row["source_file_id"]),
                        )
                    conn.execute("pragma user_version = 3")
                    conn.commit()
                    version = 3
                if version == 3:
                    conn.execute("begin immediate")
                    rows = conn.execute(
                        """
                        select sf.source_file_id, sf.change_cursor
                        from source_files sf
                        join sources s on s.source_id = sf.source_id
                        where s.provider = 'opencode' and sf.change_cursor is not null
                        """
                    ).fetchall()
                    for row in rows:
                        try:
                            timestamp, cursor_id = json.loads(row["change_cursor"])
                        except (TypeError, ValueError, json.JSONDecodeError):
                            continue
                        cursor_text = str(cursor_id or "")
                        if cursor_text and not cursor_text.startswith("cursor:"):
                            cursor_text = f'cursor:{stable_id("opencode", "cursor", cursor_text)}'
                        conn.execute(
                            "update source_files set change_cursor = ? where source_file_id = ?",
                            (json.dumps((timestamp, cursor_text)), row["source_file_id"]),
                        )
                    conn.execute("pragma user_version = 4")
                    conn.commit()
                    version = 4
                if version == 4:
                    conn.executescript(
                        """
                        begin immediate;
                        create index if not exists active_events_time
                        on active_events(occurred_at desc, canonical_event_id desc);
                        create index if not exists canonical_events_conflicts_provider
                        on canonical_events(provider) where conflict_state = 'conflict';
                        pragma user_version = 5;
                        commit;
                        """
                    )
                    version = 5
                if version == 5:
                    conn.execute("begin immediate")
                    migrations = (
                        ("app_settings", "ignore_failed_requests", "integer not null default 0"),
                        ("event_variants", "failed", "integer not null default 0"),
                        ("active_events", "failed", "integer not null default 0"),
                    )
                    for table, column, declaration in migrations:
                        columns = {row[1] for row in conn.execute(f"pragma table_info({table})")}
                        if column not in columns:
                            conn.execute(f"alter table {table} add column {column} {declaration}")
                    conn.execute("pragma user_version = 6")
                    conn.commit()
                    version = 6
                if version == 6:
                    conn.execute("begin immediate")
                    columns = {row[1] for row in conn.execute("pragma table_info(app_settings)")}
                    if "experimental_codex_deduplication" not in columns:
                        conn.execute(
                            "alter table app_settings add column experimental_codex_deduplication integer not null default 0"
                        )
                    conn.execute(
                        "create table if not exists disabled_models (model text primary key, created_at text not null)"
                    )
                    conn.execute("pragma user_version = 7")
                    conn.commit()
                    version = 7
                if version == 7:
                    conn.execute("begin immediate")
                    columns = {row[1] for row in conn.execute("pragma table_info(app_settings)")}
                    if "merge_models_across_providers" not in columns:
                        conn.execute(
                            "alter table app_settings add column merge_models_across_providers integer not null default 1"
                        )
                    conn.execute(
                        """
                        create table if not exists known_models (
                            model text primary key,
                            first_seen_at text not null,
                            last_seen_at text not null
                        )
                        """
                    )
                    now = utc_now()
                    conn.execute(
                        """
                        insert or ignore into known_models(model, first_seen_at, last_seen_at)
                        select model, ?, ? from active_events
                        where trim(model) != '' and lower(trim(model)) != '(unknown)'
                        union
                        select model, ?, ? from disabled_models
                        where trim(model) != '' and lower(trim(model)) != '(unknown)'
                        """,
                        (now, now, now, now),
                    )
                    conn.execute("delete from disabled_models where lower(trim(model)) = '(unknown)'")
                    conn.execute("pragma user_version = 8")
                    conn.commit()
                    version = 8
                if version == 8:
                    conn.execute("begin immediate")
                    settings_columns = {row[1] for row in conn.execute("pragma table_info(app_settings)")}
                    if "non_working_weekdays" not in settings_columns:
                        conn.execute(
                            "alter table app_settings add column non_working_weekdays text not null default '[5,6]'"
                        )
                    model_columns = {row[1] for row in conn.execute("pragma table_info(known_models)")}
                    if "color_slot" not in model_columns:
                        conn.execute("alter table known_models add column color_slot integer")
                    _assign_missing_model_color_slots_conn(conn)
                    conn.execute("pragma user_version = 9")
                    conn.commit()
                    version = 9
                if version == 9:
                    conn.execute("begin immediate")
                    models = conn.execute(
                        "select model from known_models order by first_seen_at, model"
                    ).fetchall()
                    conn.executemany(
                        "update known_models set color_slot = ? where model = ?",
                        [(slot, str(row[0])) for slot, row in enumerate(models)],
                    )
                    conn.execute("pragma user_version = 10")
                    conn.commit()
                    version = 10
                if version == 10:
                    conn.execute("begin immediate")
                    conn.execute(
                        "update app_settings set merge_models_across_providers = 1, revision = revision + 1, updated_at = ? where id = 1",
                        (utc_now(),),
                    )
                    conn.execute("update known_models set color_slot = null")
                    conn.execute("pragma user_version = 11")
                    conn.commit()
                    version = 11
                if version == 11:
                    _create_verified_migration_backup(conn, self.path)
                    _migrate_11_to_12(conn)
                if version == SCHEMA_VERSION:
                    conn.execute("begin immediate")
                    settings_columns = {row[1] for row in conn.execute("pragma table_info(app_settings)")}
                    if "lifecycle_epoch" not in settings_columns:
                        conn.execute(
                            "alter table app_settings add column lifecycle_epoch integer not null default 0"
                        )
                    _ensure_host_registry_conn(conn)
                    conn.commit()

    def settings(self) -> dict:
        with self.connect(readonly=True) as conn:
            row = conn.execute("select * from app_settings where id = 1").fetchone()
        return dict(row)

    def lifecycle_epoch(self) -> int:
        return int(self.settings().get("lifecycle_epoch", 0))

    def advance_lifecycle_epoch(self) -> int:
        """Invalidate queued host work at an explicit lifecycle boundary."""
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            conn.execute(
                "update app_settings set lifecycle_epoch = lifecycle_epoch + 1, updated_at = ? where id = 1",
                (utc_now(),),
            )
            row = conn.execute("select lifecycle_epoch from app_settings where id = 1").fetchone()
        return int(row[0])

    def hosts(self) -> list[dict]:
        """Return sanitized host registry rows and lightweight index state."""
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                """
                select h.*,
                       (select count(*) from sources s where s.host_key = h.host_key) source_count,
                       (select count(*) from sources s where s.host_key = h.host_key and s.enabled = 1) enabled_source_count,
                       (select count(*) from sources s where s.host_key = h.host_key and s.stale = 1) stale_source_count,
                       (select max(s.last_successful_scan) from sources s where s.host_key = h.host_key) last_successful_scan,
                       (select count(*) from active_events a where a.host_key = h.host_key) active_event_count
                from hosts h
                order by h.is_local desc, lower(h.display_name), h.host_key
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def ensure_host(self, host_key: str, display_name: str | None = None) -> dict:
        """Register one host without changing its immutable key."""
        host_key = validate_host_key(host_key)
        fallback = LOCAL_HOST_DISPLAY_NAME if host_key == LOCAL_HOST_KEY else f"Host {host_key[:8]}"
        label = safe_display_label(display_name, fallback)
        is_local = int(host_key == LOCAL_HOST_KEY)
        now = utc_now()
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            conn.execute(
                """
                insert into hosts(host_key, display_name, is_local, created_at, updated_at)
                values (?, ?, ?, ?, ?)
                on conflict(host_key) do nothing
                """,
                (host_key, label, is_local, now, now),
            )
            row = conn.execute("select * from hosts where host_key = ?", (host_key,)).fetchone()
        return dict(row)

    def create_host(self, display_name: str, host_key: str | None = None) -> dict:
        """Create a host with an opaque generated key, or register a supplied one."""
        candidate = validate_host_key(host_key) if host_key is not None else stable_id(
            "metermesh", "host", os.urandom(32).hex()
        )
        return self.ensure_host(candidate, display_name)

    def rename_host(self, host_key: str, display_name: str) -> dict:
        host_key = validate_host_key(host_key)
        label = safe_display_label(display_name, LOCAL_HOST_DISPLAY_NAME if host_key == LOCAL_HOST_KEY else f"Host {host_key[:8]}")
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            if conn.execute("select 1 from hosts where host_key = ?", (host_key,)).fetchone() is None:
                raise ValueError("Unknown host")
            conn.execute(
                "update hosts set display_name = ?, updated_at = ? where host_key = ?",
                (label, utc_now(), host_key),
            )
            row = conn.execute("select * from hosts where host_key = ?", (host_key,)).fetchone()
        return dict(row)

    def forget_host(self, host_key: str) -> None:
        """Delete one remote host, its retained index, and its registry rows.

        Disconnect deliberately leaves the host's sources and active projection
        in place. Forget is the explicit destructive boundary: the host's
        source provenance and materialized events are removed atomically, while
        data belonging to other hosts is retained.
        """
        host_key = validate_host_key(host_key)
        if host_key == LOCAL_HOST_KEY:
            raise ValueError("The local host cannot be forgotten")
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            if self.active_operation():
                raise OperationConflict("A Unibase operation is already running")
            conn.execute("begin immediate")
            if conn.execute("select 1 from hosts where host_key = ?", (host_key,)).fetchone() is None:
                raise ValueError("Unknown host")
            now = utc_now()
            conn.execute(
                "update app_settings set lifecycle_epoch = lifecycle_epoch + 1, updated_at = ? where id = 1",
                (now,),
            )
            # Source deletion cascades source_files, event_occurrences and
            # record_occurrences. Clear projection/canonical rows first so the
            # selected-variant foreign key cannot point at a deleted variant.
            conn.execute("delete from active_events where host_key = ?", (host_key,))
            conn.execute(
                "delete from diagnostic_events where source_id in (select source_id from sources where host_key = ?)",
                (host_key,),
            )
            conn.execute("delete from sources where host_key = ?", (host_key,))
            conn.execute("delete from codex_subtrees where host_key = ?", (host_key,))
            conn.execute("delete from canonical_events where host_key = ?", (host_key,))
            conn.execute("delete from event_variants where host_key = ?", (host_key,))
            conn.execute("delete from logical_streams where host_key = ?", (host_key,))
            conn.execute(
                "delete from record_occurrences where source_file_id not in (select source_file_id from source_files)"
            )
            conn.execute(
                "delete from record_variants where not exists (select 1 from record_occurrences where record_occurrences.record_variant_id = record_variants.record_variant_id)"
            )
            conn.execute(
                "delete from logical_streams where not exists (select 1 from record_variants where record_variants.stream_id = logical_streams.stream_id)"
            )
            conn.execute(
                "delete from content_blobs where not exists (select 1 from source_files where source_files.content_hash = content_blobs.sha256 and source_files.size = content_blobs.size)"
            )
            conn.execute("delete from hosts where host_key = ?", (host_key,))
            conn.execute("update app_settings set generation = generation + 1, updated_at = ? where id = 1", (now,))
            conn.commit()

    def update_settings(
        self,
        revision: int,
        ignore_codex_auto_review: bool,
    ) -> dict:
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            conn.execute("begin immediate")
            current = conn.execute("select revision from app_settings where id = 1").fetchone()
            if int(current[0]) != revision:
                raise RevisionConflict("Settings changed since this draft was opened")
            conn.execute(
                "update app_settings set revision = revision + 1, ignore_codex_auto_review = ?, ignore_failed_requests = 0, legacy_preference_migrated = 1, updated_at = ? where id = 1",
                (int(ignore_codex_auto_review), utc_now()),
            )
        return self.settings()

    def seed_legacy_preference(self, value: bool) -> dict:
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute("select legacy_preference_migrated from app_settings where id = 1").fetchone()
            if not row[0]:
                conn.execute(
                    "update app_settings set ignore_codex_auto_review = ?, legacy_preference_migrated = 1, updated_at = ? where id = 1",
                    (int(value), utc_now()),
                )
        return self.settings()

    def active_operation(self) -> dict | None:
        with self.connect(readonly=True) as conn:
            row = conn.execute(
                "select * from operations where state in ('queued', 'running') order by created_at desc limit 1"
            ).fetchone()
        return dict(row) if row else None

    def apply_settings(
        self,
        revision: int,
        merge_models_across_providers: bool,
        sources: list[dict],
        models: list[dict],
        non_working_weekdays: list[int] | None = None,
    ) -> dict:
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)):
            if self.active_operation():
                raise OperationConflict("A Unibase operation is already running")
            with self.connect() as conn:
                conn.execute("begin immediate")
                current = conn.execute("select * from app_settings where id = 1").fetchone()
                if int(current["revision"]) != revision:
                    raise RevisionConflict("Settings changed since this draft was opened")
                current_weekdays = load_non_working_weekdays(current["non_working_weekdays"])
                requested_weekdays = (
                    current_weekdays
                    if non_working_weekdays is None
                    else normalize_non_working_weekdays(non_working_weekdays)
                )
                registry = {
                    row["source_id"]: row["kind"]
                    for row in conn.execute("select source_id, kind from sources").fetchall()
                }
                current_sources = {
                    row["source_id"]: bool(row["enabled"])
                    for row in conn.execute("select source_id, enabled from sources").fetchall()
                }
                provided = {str(item.get("source_id")) for item in sources}
                if provided != set(registry) or len(provided) != len(sources):
                    raise ValueError("Source list does not match the current registry")
                for item in sources:
                    if not isinstance(item.get("enabled"), bool):
                        raise ValueError("Source enabled value must be boolean")
                    source_id = str(item["source_id"])
                    if registry[source_id] == "live" and not item["enabled"]:
                        raise ValueError("Original sources cannot be disabled")
                    conn.execute(
                        "update sources set enabled = ?, updated_at = ? where source_id = ? and kind != 'live'",
                        (int(item["enabled"]), utc_now(), source_id),
                    )
                model_names = [str(item.get("model") or "") for item in models]
                if (
                    len(set(model_names)) != len(model_names)
                    or any(not name or len(name) > 500 for name in model_names)
                    or not all(isinstance(item.get("enabled"), bool) for item in models)
                ):
                    raise ValueError("Invalid model settings")
                current_disabled = {
                    str(row[0]) for row in conn.execute("select model from disabled_models").fetchall()
                }
                requested_disabled = {
                    name for name, item in zip(model_names, models) if not item["enabled"]
                }
                requested_sources = {str(item["source_id"]): bool(item["enabled"]) for item in sources}
                maintenance_required = (
                    bool(current["merge_models_across_providers"]) != merge_models_across_providers
                    or current_sources != requested_sources
                    or current_disabled != requested_disabled
                )
                conn.execute("delete from disabled_models")
                conn.executemany(
                    "insert into disabled_models(model, created_at) values (?, ?)",
                    [(name, utc_now()) for name, item in zip(model_names, models) if not item["enabled"]],
                )
                conn.execute(
                    "update app_settings set revision = revision + 1, merge_models_across_providers = ?, non_working_weekdays = ?, ignore_codex_auto_review = 0, experimental_codex_deduplication = 1, ignore_failed_requests = 0, legacy_preference_migrated = 1, updated_at = ? where id = 1",
                    (int(merge_models_across_providers), json.dumps(requested_weekdays, separators=(",", ":")), utc_now()),
                )
            if maintenance_required:
                self.rebuild_active_events()
            result = self.settings()
            result["_maintenance_required"] = maintenance_required
            return result

    def register_source(self, source: DiscoveredSource) -> str:
        host_key = validate_host_key(source.host_key)
        source_id = str(source.source_id)
        now = utc_now()
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), self.connect() as conn:
            conn.execute(
                """
                insert into hosts(host_key, display_name, is_local, created_at, updated_at)
                values (?, ?, ?, ?, ?)
                on conflict(host_key) do nothing
                """,
                (
                    host_key,
                    LOCAL_HOST_DISPLAY_NAME if host_key == LOCAL_HOST_KEY else f"Host {host_key[:8]}",
                    int(host_key == LOCAL_HOST_KEY),
                    now,
                    now,
                ),
            )
            # The natural identity is host-scoped and must win over a globally
            # colliding source_id. This keeps a remote discovery from moving a
            # local row to the remote root (or vice versa).
            previous = conn.execute(
                """
                select source_id, root_path, discovery_status, inventory_signature, stable_inventory_count, enabled
                from sources
                where host_key = ? and provider = ? and kind = ? and relative_name = ?
                limit 1
                """,
                (
                    host_key, source.provider, source.kind, source.relative_name,
                ),
            ).fetchone()
            if previous:
                effective_source_id = str(previous["source_id"])
            elif conn.execute("select 1 from sources where source_id = ?", (source_id,)).fetchone():
                # Source IDs historically came from a global hash. Preserve the
                # incoming ID when unused, but deterministically rekey a
                # collision so both host-owned rows remain addressable.
                attempt = 0
                effective_source_id = stable_id("source", host_key, source_id)
                while conn.execute(
                    "select 1 from sources where source_id = ?", (effective_source_id,)
                ).fetchone():
                    attempt += 1
                    effective_source_id = stable_id("source", host_key, source_id, attempt)
            else:
                effective_source_id = source_id
            stable_count = 0
            status = source.status
            if (
                previous
                and source.kind == "live"
                and source.status == "not_indexed"
                and previous["root_path"] == str(source.root_path)
            ):
                status = previous["discovery_status"]
            if source.kind == "legacy_backup" and source.inventory_signature:
                stable_count = 1
                if previous and previous["inventory_signature"] == source.inventory_signature:
                    stable_count = int(previous["stable_inventory_count"]) + 1
                status = "ready" if stable_count >= 2 and source.status == "ready" else source.status
                if source.status == "ready" and stable_count < 2:
                    status = "incomplete"
            enabled = int(previous["enabled"]) if previous else int(source.enabled)
            conn.execute(
                """
                insert into sources(
                    source_id, host_key, provider, kind, root_path, relative_name, label, enabled, priority,
                    snapshot_id, snapshot_date, discovery_status, inventory_signature,
                    stable_inventory_count, created_at, updated_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(source_id) do update set
                    root_path = excluded.root_path,
                    relative_name = excluded.relative_name,
                    label = excluded.label,
                    priority = excluded.priority,
                    snapshot_id = excluded.snapshot_id,
                    snapshot_date = excluded.snapshot_date,
                    discovery_status = excluded.discovery_status,
                    inventory_signature = excluded.inventory_signature,
                    stable_inventory_count = excluded.stable_inventory_count,
                    updated_at = excluded.updated_at
                """,
                (
                    effective_source_id,
                    host_key,
                    source.provider,
                    source.kind,
                    str(source.root_path),
                    source.relative_name,
                    source.label,
                    enabled,
                    source.priority,
                    source.snapshot_id,
                    source.snapshot_date,
                    status,
                    source.inventory_signature,
                    stable_count,
                    now,
                    now,
                ),
            )
        return effective_source_id

    def codex_subtree_bindings(self, host_key: str = LOCAL_HOST_KEY) -> dict[str, dict]:
        """What each known subtree is accounted to, keyed by `subtree_key`.

        This registry, not the live `state_5.sqlite` inventory, decides which
        profile a rollout is imported under. Only the proven correction of §5
        may change it, which is what stops an ordinary refresh from splitting a
        profile halfway (§6 rule 4).
        """
        host_key = validate_host_key(host_key)
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                "select * from codex_subtrees where host_key = ?", (host_key,)
            ).fetchall()
        return {str(row["subtree_key"]): dict(row) for row in rows}

    def binding_revision(self) -> int:
        """The monotonic epoch of proven bindings (§6 rule 3, §10)."""
        with self.connect(readonly=True) as conn:
            return int(conn.execute("select binding_revision from app_settings where id = 1").fetchone()[0])

    @staticmethod
    def _codex_profile_for_source_file(relative_path: str, candidate: dict[str, str]) -> tuple[str | None, str | None]:
        """Return the candidate profile and subtree named by one Codex key."""
        if relative_path.startswith("file:"):
            return CODEX_DEFAULT_PROFILE_KEY, None
        if not relative_path.startswith("external:"):
            return None, None
        parts = relative_path.split(":")
        if len(parts) != 3 or not parts[1] or not parts[2]:
            return None, None
        subtree = parts[1]
        return candidate.get(subtree), subtree

    def ensure_codex_subtree_fallbacks(
        self, source_id: str, host_key: str = LOCAL_HOST_KEY
    ) -> None:
        """Register newly observed external keys as unresolved fallbacks."""
        host_key = validate_host_key(host_key)
        subtree_key_sql = CODEX_SUBTREE_KEY_SQL.format(path="relative_path")
        subtree_key_valid_sql = CODEX_SUBTREE_KEY_VALID_SQL.format(path="relative_path")
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                select distinct {subtree_key_sql} subtree_key
                from source_files
                where source_id = ? and relative_path like 'external:%'
                  and {subtree_key_valid_sql}
                """,
                (source_id,),
            ).fetchall()
            now = utc_now()
            conn.executemany(
                """
                insert or ignore into codex_subtrees(
                    host_key, subtree_key, profile_key, binding_status, binding_revision, first_seen_at
                ) values (?, ?, ?, ?, 0, ?)
                """,
                [
                    (host_key, str(row["subtree_key"]), CODEX_DEFAULT_PROFILE_KEY,
                     BINDING_FALLBACK_UNRESOLVED, now)
                    for row in rows if row["subtree_key"]
                ],
            )

    def _codex_correction_context(
        self,
        conn: sqlite3.Connection,
        candidate: dict[str, str],
        host_key: str,
        external_subtrees: set[str] | None = None,
    ) -> tuple[dict[str, dict], dict[int, tuple[str, str, str]], set[str], dict | None]:
        """Load the correction scope and reject stale or incomplete candidates."""
        registry = {
            str(row["subtree_key"]): dict(row)
            for row in conn.execute(
                "select * from codex_subtrees where host_key = ?", (host_key,)
            ).fetchall()
        }
        source_files = {
            int(row["source_file_id"]): (
                str(row["relative_path"]), str(row["provider"]), str(row["host_key"])
            )
            for row in conn.execute(
                """
                select sf.source_file_id, sf.relative_path, s.provider, s.host_key
                from source_files sf join sources s on s.source_id = sf.source_id
                where s.provider = 'codex' and s.host_key = ?
                """,
                (host_key,),
            ).fetchall()
        }
        relevant_subtrees = {
            relative.split(":")[1]
            for relative, _, _ in source_files.values()
            if relative.startswith("external:") and len(relative.split(":")) == 3
        }
        # A complete inventory can prove a subtree before its first source-file
        # row is written.  This is the admission point for a newly discovered
        # external rollout: it may enter the source registry only after the
        # complete candidate names its opaque subtree.  Keep this set explicit
        # so default-profile `file:` rows never create registry entries for the
        # ordinary configured sessions directory.
        relevant_subtrees.update(external_subtrees or set())
        if not relevant_subtrees:
            return registry, source_files, relevant_subtrees, {
                "status": CODEX_BINDING_RESULT_NO_RELEVANT_SUBTREES, "changed": False,
            }
        for subtree in sorted(relevant_subtrees):
            target = candidate.get(subtree)
            if target is None:
                return registry, source_files, relevant_subtrees, {
                    "status": CODEX_BINDING_RESULT_UNMAPPED, "changed": False, "subtree_key": subtree,
                }
            stored = registry.get(subtree)
            if stored and stored["binding_status"] == BINDING_PROVEN and stored["profile_key"] != target:
                return registry, source_files, relevant_subtrees, {
                    "status": CODEX_BINDING_RESULT_AMBIGUOUS, "changed": False, "subtree_key": subtree,
                }
        # This is the hot path for every ordinary refresh. Do not read all
        # Codex variants or rebuild the projection when the registry already
        # proves the candidate mapping.
        if all(
            registry.get(subtree)
            and registry[subtree]["binding_status"] == BINDING_PROVEN
            and registry[subtree]["profile_key"] == candidate[subtree]
            for subtree in relevant_subtrees
        ):
            return registry, source_files, relevant_subtrees, {"status": CODEX_BINDING_RESULT_ALREADY_PROVEN}
        return registry, source_files, relevant_subtrees, None

    def _plan_codex_profile_rebinding(
        self,
        conn: sqlite3.Connection,
        candidate: dict[str, str],
        source_files: dict[int, tuple[str, str, str]],
        host_key: str,
    ) -> dict[str, object]:
        """Validate occurrences and group them by target variant identity."""
        variant_rows = [
            dict(row) for row in conn.execute(
                "select * from event_variants where host_key = ? and provider = 'codex'",
                (host_key,),
            ).fetchall()
        ]
        variants = {int(row["event_variant_id"]): row for row in variant_rows}
        occurrence_rows = [
            dict(row) for row in conn.execute(
                """
                select eo.event_variant_id, eo.source_id, eo.source_file_id, eo.scan_generation
                from event_occurrences eo
                join event_variants ev on ev.event_variant_id = eo.event_variant_id
                where ev.host_key = ? and ev.provider = 'codex'
                """,
                (host_key,),
            ).fetchall()
        ]
        occurrences_by_variant: dict[int, list[dict]] = {}
        dirty: set[EventIdentity] = set()
        for occurrence in occurrence_rows:
            variant_id = int(occurrence["event_variant_id"])
            variant = variants[variant_id]
            source_file_id = occurrence["source_file_id"]
            if source_file_id is None or int(source_file_id) not in source_files:
                return {
                    "status": CODEX_BINDING_RESULT_UNMAPPED,
                    "changed": False,
                    "event_variant_id": variant_id,
                }
            relative, provider, occurrence_host = source_files[int(source_file_id)]
            target, _ = self._codex_profile_for_source_file(relative, candidate)
            if provider != "codex" or occurrence_host != host_key or target is None:
                return {
                    "status": CODEX_BINDING_RESULT_UNMAPPED,
                    "changed": False,
                    "event_variant_id": variant_id,
                }
            occurrence["target_profile"] = target
            occurrences_by_variant.setdefault(variant_id, []).append(occurrence)
            dirty.add(EventIdentity(host_key, str(variant["profile_key"]), "codex", str(variant["event_key"])))
            dirty.add(EventIdentity(host_key, target, "codex", str(variant["event_key"])))

        groups: dict[tuple[str, str, str], set[int]] = {}
        for variant_id, occurrences in occurrences_by_variant.items():
            variant = variants[variant_id]
            for occurrence in occurrences:
                groups.setdefault(
                    (
                        str(variant["event_key"]), str(variant["payload_hash"]),
                        str(occurrence["target_profile"]),
                    ), set()
                ).add(variant_id)
        return {
            "status": None,
            "variants": variants,
            "occurrences_by_variant": occurrences_by_variant,
            "groups": groups,
            "dirty": dirty,
        }

    def _rebind_codex_variants(
        self,
        conn: sqlite3.Connection,
        plan: dict[str, object],
        host_key: str,
    ) -> None:
        """Split variants, move occurrences, and remove rows left orphaned."""
        variants = plan["variants"]
        occurrences_by_variant = plan["occurrences_by_variant"]
        groups = plan["groups"]
        conn.execute("delete from active_events where host_key = ? and provider = 'codex'", (host_key,))
        conn.execute(
            "update canonical_events set selected_variant_id = null, conflict_state = 'clean'"
            " where host_key = ? and provider = 'codex'",
            (host_key,),
        )

        # §17.2 survivor rule: keep a row already carrying its target profile;
        # otherwise reserve rows carrying another target before assigning the
        # lowest unclaimed ID to the lexicographically smallest target group.
        claimed: set[int] = set()
        group_variant_ids: dict[tuple[str, str, str], int] = {}
        for group in sorted(groups):
            target = group[2]
            old_ids = sorted(groups[group])
            survivor = next(
                (
                    value for value in old_ids
                    if value not in claimed and variants[value]["profile_key"] == target
                ),
                None,
            )
            if survivor is None:
                target_profiles = {
                    other_group[2]
                    for other_group in groups
                    if other_group[:2] == group[:2]
                }
                has_reserved_survivor = any(
                    value not in claimed and variants[value]["profile_key"] in target_profiles
                    for value in old_ids
                )
                if not has_reserved_survivor:
                    survivor = next((value for value in old_ids if value not in claimed), None)
            if survivor is not None:
                claimed.add(survivor)
                group_variant_ids[group] = survivor
                continue
            template = variants[old_ids[0]]
            conn.execute(
                """
                insert into event_variants(
                    host_key, profile_key, provider, event_key, stream_key, timestamp_utc, occurred_at,
                    model, native_provider_id, semantics, classification, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_kind, failed,
                    payload_hash, created_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    host_key, target, "codex", template["event_key"], template["stream_key"],
                    template["timestamp_utc"], template["occurred_at"], template["model"],
                    template["native_provider_id"], template["semantics"], template["classification"],
                    template["input_tokens"], template["cache_read_tokens"], template["cache_write_tokens"],
                    template["output_tokens"], template["reasoning_tokens"], template["cost_usd"],
                    template["cost_kind"], template["failed"], template["payload_hash"], template["created_at"],
                ),
            )
            group_variant_ids[group] = int(conn.execute("select last_insert_rowid()").fetchone()[0])

        for variant_id, occurrences in occurrences_by_variant.items():
            variant = variants[variant_id]
            for occurrence in occurrences:
                group = (
                    str(variant["event_key"]), str(variant["payload_hash"]),
                    str(occurrence["target_profile"]),
                )
                target_variant_id = group_variant_ids[group]
                if target_variant_id == variant_id:
                    continue
                conn.execute(
                    """
                    insert into event_occurrences(event_variant_id, source_id, source_file_id, scan_generation)
                    values (?, ?, ?, ?)
                    on conflict(event_variant_id, source_id, source_file_id)
                    do update set scan_generation = excluded.scan_generation
                    """,
                    (
                        target_variant_id, occurrence["source_id"], occurrence["source_file_id"],
                        occurrence["scan_generation"],
                    ),
                )
                conn.execute(
                    "delete from event_occurrences where event_variant_id = ? and source_id = ? and source_file_id = ?",
                    (variant_id, occurrence["source_id"], occurrence["source_file_id"]),
                )
        obsolete_variant_ids = set(variants) - set(group_variant_ids.values())
        for variant_id in sorted(obsolete_variant_ids):
            conn.execute("delete from event_occurrences where event_variant_id = ?", (variant_id,))
        for group, variant_id in group_variant_ids.items():
            if variant_id in variants and variants[variant_id]["profile_key"] != group[2]:
                conn.execute(
                    "update event_variants set profile_key = ? where event_variant_id = ?",
                    (group[2], variant_id),
                )
        if obsolete_variant_ids:
            conn.executemany(
                "delete from event_variants where event_variant_id = ?",
                [(value,) for value in sorted(obsolete_variant_ids)],
            )

    def _rebuild_codex_canonical_events(self, conn: sqlite3.Connection, host_key: str) -> None:
        """Rebuild profile-aware canonical identities and collect orphans."""
        canonical_rows = [
            dict(row) for row in conn.execute(
                "select * from canonical_events where host_key = ? and provider = 'codex'",
                (host_key,),
            ).fetchall()
        ]
        desired = [
            tuple(row) for row in conn.execute(
                """
                select distinct ev.event_key, ev.profile_key
                from event_variants ev join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
                where ev.host_key = ? and ev.provider = 'codex'
                """,
                (host_key,),
            ).fetchall()
        ]
        existing_by_event: dict[str, list[dict]] = {}
        for row in canonical_rows:
            existing_by_event.setdefault(str(row["event_key"]), []).append(row)
        used_canonical_ids: set[int] = set()
        desired_profiles_by_event: dict[str, set[str]] = {}
        for event_key, profile_key in desired:
            desired_profiles_by_event.setdefault(str(event_key), set()).add(str(profile_key))
        for event_key, profile_key in sorted(desired):
            rows = existing_by_event.get(str(event_key), [])
            row = next(
                (
                    value for value in rows
                    if int(value["canonical_event_id"]) not in used_canonical_ids
                    and str(value["profile_key"]) == str(profile_key)
                ),
                None,
            )
            if row is None:
                # §17.2 applies to canonical rows too: keep a row already on
                # its target profile; otherwise reserve rows for other target
                # profiles before giving the lowest unclaimed ID to the
                # lexicographically smallest remaining profile.
                has_reserved_survivor = any(
                    int(value["canonical_event_id"]) not in used_canonical_ids
                    and str(value["profile_key"]) in desired_profiles_by_event[str(event_key)]
                    for value in rows
                )
                row = None if has_reserved_survivor else next(
                    (
                        value for value in rows
                        if int(value["canonical_event_id"]) not in used_canonical_ids
                    ),
                    None,
                )
                if row is not None:
                    conn.execute(
                        "update canonical_events set profile_key = ? where canonical_event_id = ?",
                        (profile_key, row["canonical_event_id"]),
                    )
                else:
                    conn.execute(
                        "insert into canonical_events(host_key, profile_key, provider, event_key) values (?, ?, ?, ?)",
                        (host_key, profile_key, "codex", event_key),
                    )
                    row = {
                        "canonical_event_id": conn.execute("select last_insert_rowid()").fetchone()[0]
                    }
            used_canonical_ids.add(int(row["canonical_event_id"]))
        stale_canonical_ids = [
            int(row["canonical_event_id"])
            for row in canonical_rows
            if int(row["canonical_event_id"]) not in used_canonical_ids
        ]
        if stale_canonical_ids:
            conn.executemany(
                "delete from canonical_events where canonical_event_id = ?",
                [(value,) for value in stale_canonical_ids],
            )
        conn.execute(
            "delete from event_variants where host_key = ? and provider = 'codex'"
            " and not exists (select 1 from event_occurrences where event_occurrences.event_variant_id = event_variants.event_variant_id)",
            (host_key,),
        )

    @staticmethod
    def _codex_invariant_witness(conn: sqlite3.Connection) -> dict[str, object]:
        """Capture the immutable correction inputs and non-Codex accounting."""
        return {
            "source_files": [
                tuple(row) for row in conn.execute(
                    "select source_file_id, source_id, relative_path, file_kind, size, mtime_ns, "
                    "complete_offset, content_hash, scan_generation, parser_version, "
                    "schema_fingerprint, change_cursor from source_files order by source_file_id"
                ).fetchall()
            ],
            "occurrence_provenance": [
                tuple(row) for row in conn.execute(
                    "select eo.source_id, eo.source_file_id, eo.scan_generation, ev.host_key, "
                    "ev.provider, ev.event_key, ev.stream_key, ev.timestamp_utc, ev.occurred_at, "
                    "ev.model, ev.native_provider_id, ev.semantics, ev.classification, "
                    "ev.input_tokens, ev.cache_read_tokens, ev.cache_write_tokens, "
                    "ev.output_tokens, ev.reasoning_tokens, ev.cost_usd, ev.cost_kind, "
                    "ev.failed, ev.payload_hash "
                    "from event_occurrences eo join event_variants ev "
                    "on ev.event_variant_id = eo.event_variant_id "
                    "order by eo.source_id, eo.source_file_id, eo.scan_generation, "
                    "ev.provider, ev.event_key, ev.payload_hash"
                ).fetchall()
            ],
            "non_codex": {
                table: [
                    tuple(row) for row in conn.execute(
                        f"select * from {table} where provider != 'codex' order by rowid"
                    ).fetchall()
                ]
                for table in ("event_variants", "canonical_events", "active_events")
            },
        }

    def apply_codex_profile_bindings(
        self,
        candidate: dict[str, str],
        host_key: str = LOCAL_HOST_KEY,
        external_subtrees: set[str] | None = None,
    ) -> dict[str, object]:
        """Prove a complete Codex mapping and correct indexed rows atomically."""
        host_key = validate_host_key(host_key)
        candidate = {str(key): str(value) for key, value in candidate.items() if key and value}
        external_subtrees = {
            str(value) for value in (external_subtrees or set()) if value
        }
        with self.source_transaction():
            conn = self.connect()
            registry, source_files, relevant_subtrees, context_status = self._codex_correction_context(
                conn, candidate, host_key, external_subtrees
            )
            if context_status:
                if context_status["status"] != CODEX_BINDING_RESULT_ALREADY_PROVEN:
                    return context_status
                revision = int(conn.execute(
                    "select binding_revision from app_settings where id = 1"
                ).fetchone()[0])
                return {
                    "status": CODEX_BINDING_RESULT_PROVEN,
                    "changed": False,
                    "binding_revision": revision,
                    "subtrees": len(relevant_subtrees),
                }

            # §5 is a relational correction over already-indexed data.  Keep
            # immutable provenance and accounting witnesses so a programming
            # error that drops or rewrites an occurrence aborts the whole
            # transaction instead of publishing a plausible-looking partial
            # split.
            invariant_before = self._codex_invariant_witness(conn)

            plan = self._plan_codex_profile_rebinding(conn, candidate, source_files, host_key)
            if plan["status"]:
                return {
                    key: value for key, value in plan.items()
                    if key in {"status", "changed", "subtree_key", "event_variant_id"}
                }

            self._rebind_codex_variants(conn, plan, host_key)

            self._rebuild_codex_canonical_events(conn, host_key)

            revision = int(conn.execute("select binding_revision from app_settings where id = 1").fetchone()[0])
            changed_bindings = any(
                not registry.get(subtree)
                or registry[subtree]["profile_key"] != candidate[subtree]
                or registry[subtree]["binding_status"] != BINDING_PROVEN
                for subtree in relevant_subtrees
            )
            new_revision = revision + 1 if changed_bindings else revision
            now = utc_now()
            for subtree in sorted(relevant_subtrees):
                conn.execute(
                    """
                    insert into codex_subtrees(
                        host_key, subtree_key, profile_key, binding_status, binding_revision, first_seen_at
                    ) values (?, ?, ?, ?, ?, ?)
                    on conflict(host_key, subtree_key) do update set
                        profile_key = excluded.profile_key,
                        binding_status = excluded.binding_status,
                        binding_revision = excluded.binding_revision
                    """,
                    (host_key, subtree, candidate[subtree], BINDING_PROVEN, new_revision, now),
                )
            if changed_bindings:
                conn.execute(
                    "update app_settings set binding_revision = ?, updated_at = ? where id = 1",
                    (new_revision, now),
                )
            if plan["dirty"]:
                self.rebuild_active_events(plan["dirty"])
            invariant_after = self._codex_invariant_witness(conn)
            if invariant_before != invariant_after:
                raise RuntimeError("Codex profile correction changed committed provenance or non-Codex accounting")
            violations = conn.execute("pragma foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"Codex profile correction left {len(violations)} foreign key violations")
            return {
                "status": CODEX_BINDING_RESULT_PROVEN,
                "changed": bool(plan["dirty"] or changed_bindings),
                "binding_revision": new_revision,
                "subtrees": len(relevant_subtrees),
            }

    def sources(self, provider: str | None = None, host_key: str | None = None) -> list[dict]:
        with self.connect(readonly=True) as conn:
            sql = "select * from sources"
            clauses = []
            params: list[str] = []
            if provider:
                clauses.append("provider = ?")
                params.append(provider)
            if host_key:
                clauses.append("host_key = ?")
                params.append(validate_host_key(host_key))
            if clauses:
                sql += " where " + " and ".join(clauses)
            sql += " order by provider, priority desc, coalesce(snapshot_date, '') desc, source_id"
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def set_source_enabled(self, source_id: str, enabled: bool) -> None:
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)):
            with self.connect() as conn:
                row = conn.execute("select kind from sources where source_id = ?", (source_id,)).fetchone()
                if row is None:
                    raise ValueError("Unknown source")
                if row["kind"] == "live" and not enabled:
                    raise ValueError("Live sources cannot be disabled")
                conn.execute("update sources set enabled = ?, updated_at = ? where source_id = ?", (int(enabled), utc_now(), source_id))
            self.rebuild_active_events()

    def begin_source_scan(self, source_id: str) -> int:
        with self.connect() as conn:
            generation = int(conn.execute("select generation from app_settings where id = 1").fetchone()[0]) + 1
            conn.execute("update sources set discovery_status = 'not_indexed', error = null where source_id = ?", (source_id,))
        return generation

    def upsert_source_file(
        self,
        source_id: str,
        relative_path: str,
        file_kind: str,
        *,
        size: int,
        mtime_ns: int,
        complete_offset: int = 0,
        content_hash: str | None = None,
        scan_generation: int = 0,
        parser_version: int = 1,
        schema_fingerprint: str | None = None,
        change_cursor: str | None = None,
    ) -> int:
        with self.connect() as conn:
            conn.execute(
                """
                insert into source_files(
                    source_id, relative_path, file_kind, size, mtime_ns, complete_offset,
                    content_hash, scan_generation, parser_version, schema_fingerprint, change_cursor
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(source_id, relative_path) do update set
                    file_kind = excluded.file_kind,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    complete_offset = excluded.complete_offset,
                    content_hash = excluded.content_hash,
                    scan_generation = excluded.scan_generation,
                    parser_version = excluded.parser_version,
                    schema_fingerprint = excluded.schema_fingerprint,
                    change_cursor = excluded.change_cursor
                """,
                (
                    source_id,
                    relative_path,
                    file_kind,
                    size,
                    mtime_ns,
                    complete_offset,
                    content_hash,
                    scan_generation,
                    parser_version,
                    schema_fingerprint,
                    change_cursor,
                ),
            )
            return int(
                conn.execute(
                    "select source_file_id from source_files where source_id = ? and relative_path = ?",
                    (source_id, relative_path),
                ).fetchone()[0]
            )

    def file_checkpoint(self, source_id: str, relative_path: str) -> dict | None:
        with self.connect(readonly=True) as conn:
            row = conn.execute(
                "select * from source_files where source_id = ? and relative_path = ?",
                (source_id, relative_path),
            ).fetchone()
        return dict(row) if row else None

    def source_file_keys(self, source_id: str, *, file_kind: str | None = None) -> set[str]:
        sql = "select relative_path from source_files where source_id = ?"
        params: list[object] = [source_id]
        if file_kind is not None:
            sql += " and file_kind = ?"
            params.append(file_kind)
        with self.connect(readonly=True) as conn:
            return {str(row["relative_path"]) for row in conn.execute(sql, params).fetchall()}

    def clear_source_file_occurrences(self, source_file_id: int) -> None:
        with self.connect() as conn:
            conn.execute("delete from event_occurrences where source_file_id = ?", (source_file_id,))

    def clear_source_event_occurrences(
        self, source_id: str, identity: EventIdentity
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                f"""
                delete from event_occurrences
                where source_id = ? and event_variant_id in (
                    select event_variant_id from event_variants where {_EVENT_IDENTITY_MATCH}
                )
                """,
                (source_id, *identity),
            )

    def reconcile_source_event_keys(
        self, source_id: str, scope: EventScope, active_event_keys: set[str]
    ) -> None:
        host_key, profile_key, provider = scope
        with self.connect() as conn:
            rows = conn.execute(
                """
                select distinct ev.event_key
                from event_occurrences eo
                join event_variants ev on ev.event_variant_id = eo.event_variant_id
                where eo.source_id = ? and ev.host_key = ? and ev.profile_key = ? and ev.provider = ?
                """,
                (source_id, host_key, profile_key, provider),
            ).fetchall()
            for row in rows:
                if row["event_key"] not in active_event_keys:
                    conn.execute(
                        f"""
                        delete from event_occurrences
                        where source_id = ? and event_variant_id in (
                            select event_variant_id from event_variants where {_EVENT_IDENTITY_MATCH}
                        )
                        """,
                        (source_id, host_key, profile_key, provider, row["event_key"]),
                    )

    def add_event(self, source_id: str, source_file_id: int | None, event: dict, scan_generation: int) -> int:
        with self.connect() as conn:
            return self._add_event_conn(conn, source_id, source_file_id, event, scan_generation)

    @staticmethod
    def _source_host_conn(conn: sqlite3.Connection, source_id: str) -> str:
        row = conn.execute("select host_key from sources where source_id = ?", (source_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown source")
        return validate_host_key(row[0])

    @staticmethod
    def _event_for_host(event: dict, host_key: str) -> dict:
        if str(event.get("host_key") or LOCAL_HOST_KEY) == host_key:
            return event
        normalized = dict(event)
        normalized["host_key"] = host_key
        return normalized

    def _add_event_conn(
        self,
        conn: sqlite3.Connection,
        source_id: str,
        source_file_id: int | None,
        event: dict,
        scan_generation: int,
    ) -> int:
        event = self._event_for_host(event, self._source_host_conn(conn, source_id))
        host_key, profile_key, provider, event_key = event_identity(event)
        payload = {
            key: event.get(key)
            for key in (
                "stream_key",
                "timestamp_utc",
                "model",
                "native_provider_id",
                "semantics",
                "classification",
                "input_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "output_tokens",
                "reasoning_tokens",
                "cost_usd",
                "cost_kind",
            )
        }
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        model = str(payload["model"] or "").strip()
        if model and model.lower() != "(unknown)":
            now = utc_now()
            conn.execute(
                """
                insert into known_models(model, first_seen_at, last_seen_at) values (?, ?, ?)
                on conflict(model) do update set last_seen_at = excluded.last_seen_at
                """,
                (model, now, now),
            )
        conn.execute(
                """
                insert into event_variants(
                    host_key, profile_key, provider, event_key, stream_key, timestamp_utc, occurred_at, model,
                    native_provider_id, semantics, classification, input_tokens, cache_read_tokens,
                    cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, cost_kind,
                    payload_hash, created_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(host_key, profile_key, provider, event_key, payload_hash) do nothing
                """,
                (
                    host_key,
                    profile_key,
                    provider,
                    event_key,
                    payload["stream_key"],
                    payload["timestamp_utc"],
                    int(event["occurred_at"]),
                    payload["model"],
                    payload["native_provider_id"],
                    payload["semantics"],
                    payload["classification"],
                    int(payload["input_tokens"] or 0),
                    int(payload["cache_read_tokens"] or 0),
                    int(payload["cache_write_tokens"] or 0),
                    int(payload["output_tokens"] or 0),
                    int(payload["reasoning_tokens"] or 0),
                    payload["cost_usd"],
                    payload["cost_kind"] or "unavailable",
                    payload_hash,
                    utc_now(),
                ),
        )
        variant_id = int(
            conn.execute(
                    f"select event_variant_id from event_variants"
                    f" where {_EVENT_IDENTITY_MATCH} and payload_hash = ?",
                    (host_key, profile_key, provider, event_key, payload_hash),
            ).fetchone()[0]
        )
        conn.execute(
            """
            insert into event_occurrences(event_variant_id, source_id, source_file_id, scan_generation)
            values (?, ?, ?, ?)
            on conflict(event_variant_id, source_id, source_file_id)
            do update set scan_generation = excluded.scan_generation
            """,
            (variant_id, source_id, source_file_id, scan_generation),
        )
        conn.execute(
            "insert into canonical_events(host_key, profile_key, provider, event_key) values (?, ?, ?, ?)"
            " on conflict(host_key, profile_key, provider, event_key) do nothing",
            (host_key, profile_key, provider, event_key),
        )
        return variant_id

    def add_events(
        self,
        source_id: str,
        source_file_id: int | None,
        events: Iterable[dict],
        scan_generation: int,
    ) -> set[EventIdentity]:
        with self.connect() as conn:
            conn.execute("begin immediate")
            host_key = self._source_host_conn(conn, source_id)
            event_list = [self._event_for_host(event, host_key) for event in events]
            for event in event_list:
                self._add_event_conn(conn, source_id, source_file_id, event, scan_generation)
        return {event_identity(event) for event in event_list}

    def replace_source_file_events(
        self,
        source_id: str,
        source_file_id: int,
        events: Iterable[dict],
        scan_generation: int,
    ) -> set[EventIdentity]:
        with self.connect() as conn:
            conn.execute("begin immediate")
            host_key = self._source_host_conn(conn, source_id)
            event_list = [self._event_for_host(event, host_key) for event in events]
            previous = conn.execute(
                """
                select distinct ev.host_key, ev.profile_key, ev.provider, ev.event_key
                from event_occurrences eo
                join event_variants ev on ev.event_variant_id = eo.event_variant_id
                where eo.source_id = ? and eo.source_file_id = ?
                """,
                (source_id, source_file_id),
            ).fetchall()
            conn.execute("delete from event_occurrences where source_id = ? and source_file_id = ?", (source_id, source_file_id))
            for event in event_list:
                self._add_event_conn(conn, source_id, source_file_id, event, scan_generation)
        dirty = {EventIdentity(*(str(value) for value in row)) for row in previous}
        dirty.update(event_identity(event) for event in event_list)
        return dirty

    def replace_source_event_updates(
        self,
        source_id: str,
        source_file_id: int,
        scope: EventScope,
        events: Iterable[dict],
        active_event_keys: set[str],
        scan_generation: int,
    ) -> set[EventIdentity]:
        host_key, profile_key, provider = scope
        with self.connect() as conn:
            conn.execute("begin immediate")
            host_key = self._source_host_conn(conn, source_id)
            event_list = [self._event_for_host(event, host_key) for event in events]
            updated_keys = {str(event["event_key"]) for event in event_list}
            existing = conn.execute(
                """
                select distinct ev.event_key
                from event_occurrences eo
                join event_variants ev on ev.event_variant_id = eo.event_variant_id
                where eo.source_id = ? and ev.host_key = ? and ev.profile_key = ? and ev.provider = ?
                """,
                (source_id, host_key, profile_key, provider),
            ).fetchall()
            keys_to_remove = updated_keys | {row["event_key"] for row in existing if row["event_key"] not in active_event_keys}
            for event_key in keys_to_remove:
                conn.execute(
                    f"""
                    delete from event_occurrences
                    where source_id = ? and event_variant_id in (
                        select event_variant_id from event_variants where {_EVENT_IDENTITY_MATCH}
                    )
                    """,
                    (source_id, host_key, profile_key, provider, event_key),
                )
            for event in event_list:
                self._add_event_conn(conn, source_id, source_file_id, event, scan_generation)
        return {
            EventIdentity(host_key, profile_key, provider, str(event_key))
            for event_key in keys_to_remove | updated_keys
        }

    def register_content_blob(self, sha256: str, size: int, provider: str, parser_version: int) -> tuple[int, bool]:
        with self.connect() as conn:
            row = conn.execute(
                "select blob_id, parsed_provider, parser_version from content_blobs where sha256 = ? and size = ?",
                (sha256, size),
            ).fetchone()
            if row:
                return int(row["blob_id"]), bool(row["parsed_provider"] == provider and row["parser_version"] == parser_version)
            conn.execute(
                "insert into content_blobs(sha256, size, parsed_provider, parser_version, created_at) values (?, ?, ?, ?, ?)",
                (sha256, size, provider, parser_version, utc_now()),
            )
            return int(conn.execute("select last_insert_rowid()").fetchone()[0]), False

    def reconcile_source_files(
        self,
        source_id: str,
        scan_generation: int,
        seen_paths: Iterable[str],
        *,
        rebuild_active: bool = True,
        dirty_event_keys: Iterable[EventIdentity] = (),
        complete: bool = True,
    ) -> bool:
        seen = set(seen_paths)
        removed = False
        dirty = set(dirty_event_keys)
        with self.connect() as conn:
            rows = conn.execute("select source_file_id, relative_path from source_files where source_id = ?", (source_id,)).fetchall()
            for row in rows:
                # An incomplete inventory is not evidence that a committed
                # file disappeared. This enforces §6 rule 3 at the storage
                # boundary, even if a caller forgets to retain its old keys.
                if complete and row["relative_path"] not in seen:
                    removed = True
                    dirty.update(
                        EventIdentity(*(str(value) for value in event))
                        for event in conn.execute(
                            """
                            select distinct ev.host_key, ev.profile_key, ev.provider, ev.event_key
                            from event_occurrences eo
                            join event_variants ev on ev.event_variant_id = eo.event_variant_id
                            where eo.source_id = ? and eo.source_file_id = ?
                            """,
                            (source_id, row["source_file_id"]),
                        ).fetchall()
                    )
                    conn.execute("delete from event_occurrences where source_id = ? and source_file_id = ?", (source_id, row["source_file_id"]))
                    conn.execute("delete from source_files where source_file_id = ?", (row["source_file_id"],))
            if complete:
                conn.execute(
                    "update sources set discovery_status = 'ready', stale = 0, error = null, last_successful_generation = ?, last_successful_scan = ?, file_count = ?, updated_at = ? where source_id = ?",
                    (scan_generation, utc_now(), len(seen), utc_now(), source_id),
                )
            else:
                conn.execute(
                    "update sources set discovery_status = 'ready', stale = 1, error = null, file_count = ?, updated_at = ? where source_id = ?",
                    (len(seen), utc_now(), source_id),
                )
        if dirty:
            self.rebuild_active_events(dirty)
        elif rebuild_active or removed:
            self.rebuild_active_events()
        return rebuild_active or removed

    def mark_source_error(self, source_id: str, error: BaseException | str) -> None:
        with self.connect() as conn:
            conn.execute(
                "update sources set discovery_status = 'error', stale = 1, error = ?, updated_at = ? where source_id = ?",
                (sanitize_error(error), utc_now(), source_id),
            )

    def rebuild_active_events(self, event_keys: Iterable[EventIdentity] | None = None) -> int:
        dirty = None if event_keys is None else set(event_keys)
        if dirty == set():
            return int(self.settings()["generation"])
        identity_columns = ", ".join(EVENT_IDENTITY_COLUMNS)
        dirty_join = " and ".join(f"dirty.{column} = ev.{column}" for column in EVENT_IDENTITY_COLUMNS)
        winner_join = " and ".join(f"canonical.{column} = winner.{column}" for column in EVENT_IDENTITY_COLUMNS)
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)), OPERATION_LOCKS.acquire("active-events"):
            with self.connect() as conn:
                conn.execute("begin immediate")
                generation = int(conn.execute("select generation from app_settings where id = 1").fetchone()[0]) + 1
                conn.execute("drop table if exists temp.dirty_event_keys")
                if dirty is not None:
                    conn.execute(
                        "create temp table dirty_event_keys("
                        + ", ".join(f"{column} text not null" for column in EVENT_IDENTITY_COLUMNS)
                        + f", primary key({identity_columns}))"
                    )
                    conn.executemany(
                        f"insert into dirty_event_keys({identity_columns})"
                        f" values ({', '.join('?' * len(EVENT_IDENTITY_COLUMNS))})",
                        sorted(dirty),
                    )
                conn.execute("drop table if exists temp.active_event_winners")
                conn.execute(
                    f"""
                    create temp table active_event_winners as
                    with ranked_sources as (
                        select ev.*, s.priority, coalesce(s.snapshot_date, '') snapshot_date,
                               s.source_id stable_source_id, eo.scan_generation,
                                row_number() over (
                                    partition by ev.event_variant_id
                                    order by s.priority desc, coalesce(s.snapshot_date, '') desc, s.source_id asc,
                                             eo.scan_generation desc, coalesce(eo.source_file_id, 0) asc
                                ) source_rank
                        from event_variants ev
                        join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
                        join sources s on s.source_id = eo.source_id and s.enabled = 1
                        {f"join dirty_event_keys dirty on {dirty_join}" if dirty is not None else ""}
                    ), ranked_variants as (
                        select ranked_sources.*,
                                row_number() over (
                                    partition by {identity_columns}
                                    order by case when semantics = 'codex_global_dedup' then occurred_at end asc,
                                             case when semantics = 'codex_global_dedup' and lower(trim(model)) = '(unknown)' then 1 else 0 end asc,
                                             priority desc, snapshot_date desc, stable_source_id asc,
                                             scan_generation desc, payload_hash asc
                                ) variant_rank,
                               count(*) over (partition by {identity_columns}) variant_count
                        from ranked_sources
                        where source_rank = 1
                    )
                    select * from ranked_variants where variant_rank = 1
                    """
                )
                if dirty is None:
                    conn.execute("delete from active_events")
                    conn.execute("update canonical_events set selected_variant_id = null, conflict_state = 'clean'")
                else:
                    active_match = " and ".join(
                        f"dirty.{column} = active_events.{column}" for column in EVENT_IDENTITY_COLUMNS
                    )
                    canonical_match = " and ".join(
                        f"dirty.{column} = canonical_events.{column}" for column in EVENT_IDENTITY_COLUMNS
                    )
                    conn.execute(
                        f"""
                        delete from active_events
                        where exists (select 1 from dirty_event_keys dirty where {active_match})
                        """
                    )
                    conn.execute(
                        f"""
                        update canonical_events
                        set selected_variant_id = null, conflict_state = 'clean'
                        where exists (select 1 from dirty_event_keys dirty where {canonical_match})
                        """
                    )
                conn.execute(
                    f"""
                    update canonical_events as canonical
                    set selected_variant_id = winner.event_variant_id,
                        conflict_state = case
                            when winner.semantics = 'codex_global_dedup' then 'clean'
                            when winner.variant_count > 1 then 'conflict'
                            else 'clean'
                        end
                    from active_event_winners as winner
                    where {winner_join}
                    """
                )
                conn.execute(
                    f"""
                    insert into active_events(
                        canonical_event_id, event_variant_id, generation, host_key, profile_key, provider,
                        event_key, stream_key, timestamp_utc, occurred_at, model, native_provider_id,
                        semantics, classification, input_tokens, cache_read_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, cost_usd, cost_kind
                    )
                    select canonical.canonical_event_id, winner.event_variant_id, ?, winner.host_key,
                           winner.profile_key, winner.provider, winner.event_key, winner.stream_key,
                           winner.timestamp_utc, winner.occurred_at, winner.model, winner.native_provider_id,
                            winner.semantics, winner.classification, winner.input_tokens,
                            winner.cache_read_tokens, winner.cache_write_tokens, winner.output_tokens,
                            winner.reasoning_tokens, winner.cost_usd, winner.cost_kind
                    from active_event_winners winner
                    join canonical_events canonical on {winner_join}
                    """,
                    (generation,),
                )
                conn.execute("update app_settings set generation = ?, state = 'ready', updated_at = ? where id = 1", (generation, utc_now()))
                conn.execute(
                    "update sources set event_count = (select count(distinct eo.event_variant_id) from event_occurrences eo where eo.source_id = sources.source_id)"
                )
                conn.execute("drop table temp.active_event_winners")
                conn.execute("drop table if exists temp.dirty_event_keys")
                conn.commit()
                return generation

    def active_event_rows(self, provider: str = "all", start_ts: int | None = None, end_ts: int | None = None) -> list[dict]:
        clauses = []
        params: list[object] = []
        if provider != "all":
            clauses.append("provider = ?")
            params.append(provider)
        if start_ts is not None:
            clauses.append("occurred_at >= ?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("occurred_at < ?")
            params.append(end_ts)
        sql = "select * from active_events"
        if clauses:
            sql += " where " + " and ".join(clauses)
        sql += " order by occurred_at, canonical_event_id"
        with self.connect(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def source_event_keys(self, source_id: str, scope: EventScope) -> set[str]:
        host_key, profile_key, provider = scope
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                """
                select distinct ev.event_key
                from event_occurrences eo
                join event_variants ev on ev.event_variant_id = eo.event_variant_id
                where eo.source_id = ? and ev.host_key = ? and ev.profile_key = ? and ev.provider = ?
                """,
                (source_id, host_key, profile_key, provider),
            ).fetchall()
        return {str(row["event_key"]) for row in rows}

    def codex_external_history_is_proven(self, source_id: str, host_key: str = LOCAL_HOST_KEY) -> bool:
        """Whether retained external Codex rows have committed profile bindings.

        Full reindex may proceed with an unavailable state inventory only when
        it can retain an already-proven external projection.  A fresh or
        fallback-only database must still reject that operation rather than
        presenting an incomplete inventory as an empty source.
        """
        host_key = validate_host_key(host_key)
        subtree_key_sql = CODEX_SUBTREE_KEY_SQL.format(path="sf.relative_path")
        subtree_key_valid_sql = CODEX_SUBTREE_KEY_VALID_SQL.format(path="sf.relative_path")
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                f"""
                select distinct
                    {subtree_key_sql} subtree_key,
                    coalesce(cs.binding_status, '') binding_status
                from source_files sf
                join sources s on s.source_id = sf.source_id
                left join codex_subtrees cs
                  on cs.host_key = s.host_key
                 and cs.subtree_key = {subtree_key_sql}
                where sf.source_id = ?
                  and s.host_key = ?
                  and s.provider = 'codex'
                  and sf.relative_path like 'external:%'
                  and {subtree_key_valid_sql}
                """,
                (source_id, host_key),
            ).fetchall()
        return bool(rows) and all(row["binding_status"] == BINDING_PROVEN for row in rows)

    def reset(
        self,
        *,
        allow_active_operation: bool = False,
        preserve_proven_codex: bool = False,
        advance_lifecycle_epoch: bool = True,
    ) -> None:
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)):
            if not allow_active_operation and self.active_operation():
                raise OperationConflict("A Unibase operation is already running")
            with self.connect() as conn:
                conn.execute("begin immediate")
                if preserve_proven_codex:
                    subtree_key_sql = CODEX_SUBTREE_KEY_SQL.format(path="sf.relative_path")
                    subtree_key_valid_sql = CODEX_SUBTREE_KEY_VALID_SQL.format(path="sf.relative_path")
                    conn.execute("drop table if exists temp.preserved_codex_source_files")
                    conn.execute(
                        f"""
                        create temp table preserved_codex_source_files as
                        select distinct sf.source_file_id
                        from source_files sf
                        join sources s on s.source_id = sf.source_id
                        join codex_subtrees cs
                          on cs.host_key = s.host_key
                         and cs.subtree_key = {subtree_key_sql}
                        where s.provider = 'codex'
                          and sf.relative_path like 'external:%'
                          and {subtree_key_valid_sql}
                          and cs.binding_status = ?
                        """,
                        (BINDING_PROVEN,),
                    )
                    # Active rows and canonical selections are derived data;
                    # clear them first, then retain only occurrence-backed
                    # rows belonging to a proven external file.  The final
                    # full projection rebuild in reset_worker makes the
                    # retained history active again after all sources import.
                    conn.execute("delete from active_events")
                    conn.execute("update canonical_events set selected_variant_id = null, conflict_state = 'clean'")
                    conn.execute("delete from diagnostic_events")
                    conn.execute("delete from record_occurrences")
                    conn.execute("delete from record_variants")
                    conn.execute(
                        "delete from event_occurrences where source_file_id is null"
                        " or source_file_id not in (select source_file_id from temp.preserved_codex_source_files)"
                    )
                    conn.execute(
                        "delete from source_files where source_file_id not in (select source_file_id from temp.preserved_codex_source_files)"
                    )
                    conn.execute(
                        """
                        delete from event_variants
                        where not exists (
                            select 1 from event_occurrences
                            where event_occurrences.event_variant_id = event_variants.event_variant_id
                        )
                        """
                    )
                    conn.execute(
                        """
                        delete from canonical_events
                        where not exists (
                            select 1
                            from event_variants ev
                            join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
                            where ev.host_key = canonical_events.host_key
                              and ev.profile_key = canonical_events.profile_key
                              and ev.provider = canonical_events.provider
                              and ev.event_key = canonical_events.event_key
                        )
                        """
                    )
                    conn.execute("delete from logical_streams")
                    # Keep the content-cache metadata for retained source
                    # checkpoints.  Only blobs no longer referenced by any
                    # retained source file are safe to collect.
                    conn.execute(
                        """
                        delete from content_blobs
                        where not exists (
                            select 1 from source_files sf
                            where sf.content_hash = content_blobs.sha256
                              and sf.size = content_blobs.size
                        )
                        """
                    )
                else:
                    for table in (
                        "active_events", "diagnostic_events", "record_occurrences", "record_variants",
                        "event_occurrences", "canonical_events", "event_variants", "logical_streams",
                        "content_blobs", "source_files",
                    ):
                        conn.execute(f"delete from {table}")
                conn.execute("update sources set discovery_status = 'not_indexed', stale = 0, last_successful_generation = null, file_count = 0, event_count = 0, last_successful_scan = null, error = null")
                conn.execute(
                    "update app_settings set generation = generation + 1, "
                    "lifecycle_epoch = lifecycle_epoch + ?, state = 'reset_empty', updated_at = ? where id = 1",
                    (int(advance_lifecycle_epoch), utc_now()),
                )

    def integrity_check(self) -> bool:
        with self.connect(readonly=True) as conn:
            return conn.execute("pragma integrity_check").fetchone()[0] == "ok"

    def create_operation(
        self, kind: str, *, return_lifecycle_epoch: bool = False
    ) -> str | tuple[str, int]:
        operation_id = stable_id(kind, utc_now(), threading.get_ident())
        now = utc_now()
        with OPERATION_LOCKS.acquire(maintenance_lock_key(self.path)):
            with self.connect() as conn:
                conn.execute("begin immediate")
                if conn.execute("select 1 from operations where state in ('queued', 'running') limit 1").fetchone():
                    raise OperationConflict("A Unibase operation is already running")
                lifecycle_epoch = int(
                    conn.execute("select lifecycle_epoch from app_settings where id = 1").fetchone()[0]
                )
                if kind in {"reset", "resync"}:
                    conn.execute(
                        "update app_settings set lifecycle_epoch = lifecycle_epoch + 1, updated_at = ? where id = 1",
                        (now,),
                    )
                    lifecycle_epoch += 1
                conn.execute(
                    "insert into operations(operation_id, kind, state, created_at, updated_at) values (?, ?, 'queued', ?, ?)",
                    (operation_id, kind, now, now),
                )
        if return_lifecycle_epoch:
            return operation_id, lifecycle_epoch
        return operation_id

    def recover_interrupted_operations(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "update operations set state = 'failed', error = 'Interrupted by process restart', updated_at = ? where state in ('queued', 'running')",
                (utc_now(),),
            )

    def update_operation(
        self,
        operation_id: str,
        *,
        state: str,
        current: int | None = None,
        total: int | None = None,
        generation: int | None = None,
        error: BaseException | str | None = None,
    ) -> None:
        fields = ["state = ?", "updated_at = ?"]
        values: list[object] = [state, utc_now()]
        if current is not None:
            fields.append("progress_current = ?")
            values.append(current)
        if total is not None:
            fields.append("progress_total = ?")
            values.append(total)
        if generation is not None:
            fields.append("generation = ?")
            values.append(generation)
        fields.append("error = ?")
        values.append(sanitize_error(error))
        values.append(operation_id)
        with self.connect() as conn:
            conn.execute(f"update operations set {', '.join(fields)} where operation_id = ?", values)

    def operation_status(self, operation_id: str | None = None) -> dict:
        with self.connect(readonly=True) as conn:
            if operation_id:
                row = conn.execute("select * from operations where operation_id = ?", (operation_id,)).fetchone()
            else:
                row = conn.execute("select * from operations order by created_at desc limit 1").fetchone()
        operation = dict(row) if row else None
        return {"operation": operation, "generation": self.settings()["generation"], "state": self.settings()["state"]}


class RevisionConflict(RuntimeError):
    pass


class OperationConflict(RuntimeError):
    pass


def _safe_manifest_root(child: Path, root_value: object) -> Path | None:
    if not isinstance(root_value, str) or not root_value:
        return None
    pure = PurePosixPath(root_value.replace("\\", "/"))
    if pure.is_absolute() or ".." in pure.parts:
        return None
    root = (child / Path(*pure.parts)).resolve()
    try:
        root.relative_to(child.resolve())
    except ValueError:
        return None
    return root


def _eligible_paths(provider: str, root: Path) -> list[Path]:
    if provider == "codex":
        return sorted(path for path in (root / "sessions").glob("**/rollout-*.jsonl") if path.is_file())
    if provider == "claude":
        projects = root / "projects"
        excluded = {"tool-results", "file-history"}
        return sorted(
            path for path in projects.glob("**/*.jsonl")
            if path.is_file() and not excluded.intersection(path.relative_to(projects).parts)
        )
    db = root / "opencode.db"
    return [db] if db.is_file() else []


def _inventory_signature(provider: str, root: Path) -> str | None:
    paths = _eligible_paths(provider, root)
    if not paths:
        return None
    inventory = []
    for path in paths:
        stat = path.stat()
        inventory.append((path.relative_to(root).as_posix(), stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps(inventory, separators=(",", ":")).encode()).hexdigest()


def _legacy_roots(provider: str, child: Path) -> list[Path]:
    candidates = [child]
    if provider == "codex":
        candidates.append(child / ".codex")
    elif provider == "claude":
        candidates.append(child / ".claude")
    else:
        candidates.extend((child / "opencode", child / ".local" / "share" / "opencode"))
    return [candidate for candidate in candidates if _eligible_paths(provider, candidate)]


def discover_backup_sources(provider: str, add_stat_dir: Path) -> list[DiscoveredSource]:
    try:
        add_stat_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise
        # A read-only source root cannot gain an add_stat/ directory: mkdir
        # reports EROFS rather than EEXIST, so exist_ok never engages. Nothing
        # can have been snapshotted there either, so there is simply nothing to
        # discover. Read-only roots are normal (a `:ro` container mount, backups
        # on read-only media) and must not stop the live source registering.
        return []
    discovered: list[DiscoveredSource] = []
    for child in sorted(path for path in add_stat_dir.iterdir() if path.is_dir()):
        manifest_path = child / "snapshot.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                root = _safe_manifest_root(child, manifest.get("root"))
                valid = (
                    manifest.get("format") == SNAPSHOT_FORMAT
                    and manifest.get("version") == 1
                    and manifest.get("provider") == provider
                    and isinstance(manifest.get("id"), str)
                    and root is not None
                    and bool(_eligible_paths(provider, root))
                )
                if not valid:
                    raise ValueError("invalid snapshot manifest")
                snapshot_id = manifest["id"]
                label = safe_display_label(manifest.get("label"), child.name)
                discovered.append(
                    DiscoveredSource(
                        stable_id(provider, "snapshot", snapshot_id), provider, "normalized_backup", root,
                        child.name, label, False, SOURCE_PRIORITIES["normalized_backup"], snapshot_id,
                        str(manifest.get("created_at") or "") or None, "ready",
                    )
                )
            except (OSError, ValueError, json.JSONDecodeError):
                discovered.append(
                    DiscoveredSource(
                        stable_id(provider, "incomplete", child.name), provider, "normalized_backup", child,
                        child.name, child.name, False, SOURCE_PRIORITIES["normalized_backup"], None, None, "incomplete",
                    )
                )
            continue

        roots = _legacy_roots(provider, child)
        status = "ambiguous" if len(roots) > 1 else "ready" if roots else "incomplete"
        root = roots[0] if len(roots) == 1 else child
        discovered.append(
            DiscoveredSource(
                stable_id(provider, "legacy", child.name), provider, "legacy_backup", root, child.name,
                child.name, False, SOURCE_PRIORITIES["legacy_backup"], None, None, status,
                _inventory_signature(provider, root) if len(roots) == 1 else None,
            )
        )
    return discovered


def register_default_sources(
    unibase: Unibase,
    *,
    codex_root: Path | None = None,
    claude_root: Path | None = None,
    opencode_root: Path | None = None,
) -> list[dict]:
    roots = {
        "codex": (codex_root or Path.home() / ".codex").expanduser(),
        "claude": (claude_root or Path.home() / ".claude").expanduser(),
        "opencode": (opencode_root or default_opencode_data_dir()).expanduser(),
    }
    for provider, root in roots.items():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            if exc.errno != errno.EROFS:
                raise
            # Already-present read-only roots answer mkdir with EEXIST, which
            # exist_ok absorbs; only a genuinely missing root on read-only media
            # reaches here, and registration below still reports it accurately.
            pass
        add_stat = root / "add_stat"
        live_root = root
        source = DiscoveredSource(
            stable_id(provider, "live"), provider, "live", live_root, "live", f"Live {provider.title()}",
            True, SOURCE_PRIORITIES["live"], None, None, "not_indexed",
        )
        unibase.register_source(source)
        for backup in discover_backup_sources(provider, add_stat):
            unibase.register_source(backup)
    return unibase.sources()


def open_source_sqlite_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError("Usage source database is unavailable")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma query_only = on")
    conn.execute("pragma busy_timeout = 30000")
    return conn
