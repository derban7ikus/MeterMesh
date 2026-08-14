"""Codex rollout discovery, telemetry reconstruction, and Unibase ingestion."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

from unibase import (
    BINDING_PROVEN,
    CODEX_BINDING_RESULT_AMBIGUOUS,
    CODEX_BINDING_RESULT_UNMAPPED,
    CODEX_DEFAULT_PROFILE_KEY,
    EventIdentity,
    LOCAL_HOST_KEY,
    Unibase,
    validate_host_key,
)
from unibase import open_source_sqlite_readonly, sanitize_error, stable_id


PARSER_VERSION = 3
DEDUP_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
ROLLOUT_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ROLLOUT_FILENAME = re.compile(r"^rollout-.*\.jsonl$")


def _codex_mapping_error(pending_external_files: int) -> str:
    if pending_external_files:
        return (
            f"Codex profile mapping pending for {pending_external_files} external rollout(s); "
            "retained committed data"
        )
    return "Codex state inventory is incomplete or ambiguous; retained committed data"


def _codex_import_result(
    *,
    files: int,
    scanned_files: int,
    processed_lines: int,
    malformed_lines: int,
    token_count_events: int,
    minimum_timestamp: str | None,
    maximum_timestamp: str | None,
    processed_records: int,
    active_event_count: int,
    pending_external_files: int,
) -> dict[str, object]:
    """Build the stable Codex import response for every lifecycle path."""
    return {
        "files": files,
        "scanned_files": scanned_files,
        "processed_files": scanned_files,
        "processed_lines": processed_lines,
        "malformed_lines": malformed_lines,
        "token_count_events": token_count_events,
        "unique_usage_records": active_event_count,
        "duplicate_usage_events": max(token_count_events - active_event_count, 0),
        "minimum_timestamp": minimum_timestamp,
        "maximum_timestamp": maximum_timestamp,
        "processed_records": processed_records,
        "new_events": processed_records,
        "events": active_event_count,
        "pending_external_files": pending_external_files,
    }


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def normalize_dedup_usage(value: object) -> tuple[int, int, int, int, int]:
    usage = value if isinstance(value, dict) else {}
    return tuple(int(usage.get(name) or 0) for name in DEDUP_USAGE_FIELDS)


def make_dedup_key(usage: object, rate_limits: object) -> str:
    canonical = canonical_json({"usage": normalize_dedup_usage(usage), "rate_limits": rate_limits})
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def usage_event(
    stream_key: str,
    model: str,
    timestamp: str,
    usage: dict[str, int],
    source: str,
    classification: str,
    response_id: str | None = None,
) -> dict:
    raw_input = usage["input_tokens"]
    cache_read = usage["cached_input_tokens"]
    occurred_at = int(dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp())
    return {
        "stream_key": stream_key,
        "timestamp_utc": dt.datetime.fromtimestamp(occurred_at, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "occurred_at": occurred_at,
        "model": model,
        "source": source,
        "classification": classification,
        "response_id": response_id,
        "input_tokens": max(raw_input - cache_read, 0),
        "cache_read_tokens": cache_read,
        "cache_write_tokens": 0,
        "output_tokens": usage["output_tokens"],
        "reasoning_tokens": usage["reasoning_output_tokens"],
    }


def scan_rollout_deduplicated_usage(rollout_path: Path, stream_key: str, model: str) -> dict:
    usage_events = []
    diagnostics = {
        "processed_lines": 0,
        "malformed_lines": 0,
        "token_count_events": 0,
        "minimum_timestamp": None,
        "maximum_timestamp": None,
    }
    with rollout_path.open(encoding="utf-8", errors="replace") as handle:
        for line_number, line in enumerate(handle, 1):
            diagnostics["processed_lines"] += 1
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                diagnostics["malformed_lines"] += 1
                continue
            if item.get("type") != "event_msg":
                continue
            payload = item.get("payload") or {}
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            diagnostics["token_count_events"] += 1
            info = payload.get("info") or {}
            usage_value = info.get("last_token_usage") if isinstance(info, dict) else None
            try:
                normalized = normalize_dedup_usage(usage_value)
            except (TypeError, ValueError):
                continue
            timestamp = item.get("timestamp")
            if not isinstance(timestamp, str) or not timestamp:
                continue
            usage = dict(zip(DEDUP_USAGE_FIELDS, normalized))
            try:
                event = usage_event(stream_key, model, timestamp, usage, "deduplicated", "usage_update")
            except ValueError:
                continue
            event["input_tokens"] = max(normalized[0] - normalized[1], 0)
            event["dedup_key"] = make_dedup_key(usage_value, payload.get("rate_limits"))
            event["source_line"] = line_number
            usage_events.append(event)
            normalized_timestamp = event["timestamp_utc"]
            if diagnostics["minimum_timestamp"] is None or normalized_timestamp < diagnostics["minimum_timestamp"]:
                diagnostics["minimum_timestamp"] = normalized_timestamp
            if diagnostics["maximum_timestamp"] is None or normalized_timestamp > diagnostics["maximum_timestamp"]:
                diagnostics["maximum_timestamp"] = normalized_timestamp
    return {"usage_events": usage_events, "diagnostics": diagnostics}


def codex_usage_files(root: Path) -> list[Path]:
    sessions = root / "sessions"
    return sorted(path for path in sessions.glob("**/rollout-*.jsonl") if path.is_file()) if sessions.is_dir() else []


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def rollout_metadata(path: Path, content_hash: str) -> tuple[str, str]:
    session_id = None
    model = None
    with path.open(encoding="utf-8", errors="ignore") as handle:
        for _ in range(80):
            line = handle.readline()
            if not line:
                break
            if "session_meta" not in line and '"model"' not in line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = item.get("payload") or {}
            if payload.get("type") == "session_meta" or item.get("type") == "session_meta":
                session_id = payload.get("id") or payload.get("session_id")
                model = payload.get("model") or model
            model = payload.get("model") or model
            if session_id and model:
                break
    if not session_id:
        match = ROLLOUT_UUID.search(str(path).replace("\\", "/"))
        session_id = match.group(0) if match else content_hash
    return stable_id("codex", "stream", session_id), str(model or "(unknown)")


def _validated_state_rollout(value: object) -> tuple[Path, Path, str] | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or not ROLLOUT_FILENAME.fullmatch(path.name):
        return None
    session_indexes = [
        index for index, part in enumerate(path.parts)
        if part in {"sessions", "archived_sessions"}
    ]
    if not session_indexes:
        return None
    try:
        sessions_root = Path(*path.parts[: session_indexes[-1] + 1]).resolve()
        resolved = path.resolve()
        relative = resolved.relative_to(sessions_root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved, sessions_root, relative


def subtree_key(sessions_root: Path) -> str:
    """The opaque namespace of one physical rollout directory.

    These bytes are already stored inside `external:<subtree_key>:<file_key>`
    source-file keys, and §4 requires them to stay exactly as they are.
    """
    return stable_id("codex", "rollout-root", str(sessions_root))


def profile_key_for(sessions_root: Path, default_root: Path) -> str:
    """The accounting scope one rollout directory belongs to (§3).

    `sessions` and `archived_sessions` of one profile share a parent, so both
    resolve to the same key -- which is what keeps a profile that spans both
    directories deduplicating as one scope. The configured root is the default
    profile, and takes the sentinel that the migration baseline and the default
    globbed `file:` rollouts already carry.

    The derived key is a digest of the profile's directory, in the same shape
    as the subtree keys that already ship. No path is stored (§4).
    """
    home = sessions_root.parent
    if home == default_root:
        return CODEX_DEFAULT_PROFILE_KEY
    return stable_id("codex", "profile", str(home))


def state_profile_map(state_path: Path, default_root: Path) -> tuple[dict[str, str], bool]:
    """Derive subtree -> profile from a `state_5.sqlite` inventory, transiently.

    Returns the mapping and whether the inventory is complete. The mapping is
    only a candidate: what a subtree is actually accounted to is what the
    `codex_subtrees` registry says, and only the proven correction of §5 may
    change that. Attributing occurrences on a partial inventory would be the
    partial rebinding that §6 rule 4 forbids.
    """
    _, mapping, _, complete = _state_inventory(state_path, default_root)
    return mapping, complete


def _state_rollout_rows(state_path: Path) -> tuple[list, bool]:
    try:
        with open_source_sqlite_readonly(state_path) as conn:
            columns = {row[1] for row in conn.execute("pragma table_info(threads)")}
            if "rollout_path" not in columns:
                return [], False
            model_sql = "model" if "model" in columns else "null"
            return conn.execute(
                f"select rollout_path, {model_sql} model from threads where rollout_path != ''"
            ).fetchall(), True
    except Exception:
        return [], False


def _state_rollouts(state_path: Path) -> tuple[dict[Path, str], bool]:
    rollouts, _, _, complete = _state_inventory(state_path, state_path.parent)
    return rollouts, complete


def _state_inventory(
    state_path: Path,
    default_root: Path,
) -> tuple[dict[Path, str], dict[str, str], list[tuple[Path, Path, str]], bool]:
    """Read one immutable state snapshot for both rollout and profile maps."""
    if not state_path.is_file():
        return {}, {}, [], False
    try:
        resolved_default = Path(default_root).resolve()
    except (OSError, RuntimeError):
        return {}, {}, [], False
    rows, readable = _state_rollout_rows(state_path)
    if not readable:
        return {}, {}, [], False

    rollouts: dict[Path, str] = {}
    mapping: dict[str, str] = {}
    entries: dict[Path, tuple[Path, Path, str]] = {}
    complete = True
    for row in rows:
        validated = _validated_state_rollout(row["rollout_path"])
        if validated is None:
            complete = False
            continue
        resolved, sessions_root, relative = validated
        if not resolved.is_file():
            complete = False
            continue
        model = str(row["model"] or "(unknown)")
        rollouts[resolved] = model
        mapping[subtree_key(sessions_root)] = profile_key_for(sessions_root, resolved_default)
        entries[resolved] = (resolved, sessions_root, relative)
    return rollouts, mapping, [entries[path] for path in sorted(entries)], complete


def import_codex_source(
    unibase: Unibase,
    source: dict,
    *,
    state_path: Path | None = None,
    require_state_inventory: bool = False,
    force_full_scan: bool = False,
    non_destructive: bool = False,
) -> dict[str, object]:
    source_id = str(source["source_id"])
    host_key = validate_host_key(source.get("host_key") or LOCAL_HOST_KEY)
    root = Path(source["root_path"])
    if not root.exists():
        error = FileNotFoundError("Codex source is unavailable")
        unibase.mark_source_error(source_id, error)
        raise error
    remote_rollouts = source.get("remote_rollouts")
    remote_models: dict[Path, str] = {}
    if isinstance(remote_rollouts, list):
        default_files = []
        for item in remote_rollouts:
            if not isinstance(item, dict):
                continue
            relative = str(item.get("relative_path") or "")
            path = (root / relative).resolve()
            if path.is_file() and path.is_relative_to(root.resolve()):
                default_files.append(path)
                remote_models[path] = str(item.get("model") or "(unknown)")
    else:
        default_files = codex_usage_files(root)
    default_paths = {path.resolve() for path in default_files}
    is_live = source.get("kind") == "live"
    state_path = state_path or root / "state_5.sqlite"
    state_rollouts, candidate, state_entries, state_inventory_complete = _state_inventory(state_path, root.resolve())
    backup_models = {path.name: model for path, model in state_rollouts.items()} if not is_live else {}

    # A complete inventory is only a candidate until the relational
    # correction proves it against the registry. Incomplete discovery leaves
    # the registry/correction untouched, retains proven external history, and
    # still permits deterministic default-profile imports.
    binding_result: dict[str, object] | None = None
    external_subtrees: set[str] = set()
    external_rollouts: list[tuple[Path, str, str]] = []
    if is_live:
        for path, sessions_root, relative in state_entries:
            if path in default_paths:
                continue
            root_key = subtree_key(sessions_root)
            external_subtrees.add(root_key)
            external_rollouts.append((
                path,
                f"external:{root_key}:{stable_id('codex', 'source-file', relative)}",
                root_key,
            ))
        if state_inventory_complete:
            binding_result = unibase.apply_codex_profile_bindings(
                candidate,
                host_key=host_key,
                external_subtrees=external_subtrees,
            )
            if binding_result.get("status") in {
                CODEX_BINDING_RESULT_UNMAPPED,
                CODEX_BINDING_RESULT_AMBIGUOUS,
            }:
                # A candidate that cannot account for every committed subtree
                # is not an authoritative deletion.  §6 rule 4 requires the
                # whole correction to abort, preserving the committed view.
                state_inventory_complete = False
        bindings = unibase.codex_subtree_bindings(host_key)
    else:
        bindings = unibase.codex_subtree_bindings(host_key)

    # Admit each external rollout independently once its subtree has a proven
    # registry binding. An incomplete candidate can therefore keep local
    # `file:` imports usable and continue known external imports, while a new
    # or ambiguous external subtree remains pending rather than falling back
    # into the default profile (§6 rule 5).
    pending_external_files = 0
    external_inventory: list[tuple[Path, str, str]] = []
    if is_live:
        blocked_subtrees: set[str] = set()
        if (
            binding_result
            and binding_result.get("status") in {CODEX_BINDING_RESULT_UNMAPPED, CODEX_BINDING_RESULT_AMBIGUOUS}
            and binding_result.get("subtree_key")
        ):
            blocked_subtrees.add(str(binding_result["subtree_key"]))
        for resolved, file_key, root_key in external_rollouts:
            binding = bindings.get(root_key)
            if (
                root_key in blocked_subtrees
                or binding is None
                or binding.get("binding_status") != BINDING_PROVEN
            ):
                pending_external_files += 1
                continue
            external_inventory.append((resolved, file_key, str(binding["profile_key"])))

    # Every admitted entry carries the profile the rollout is accounted to.
    # Rollouts globbed under the configured root are the default profile by
    # definition (§5). External rollouts use only a proven registry binding.
    inventory: list[tuple[Path, str, str]] = []
    if isinstance(remote_rollouts, list):
        remote_profile_key = str(source.get("remote_profile_key") or CODEX_DEFAULT_PROFILE_KEY)
        remote_prefix = str(source.get("remote_file_prefix") or "remote")
        for item in remote_rollouts:
            if not isinstance(item, dict):
                continue
            relative = str(item.get("relative_path") or "")
            path = (root / relative).resolve()
            if not path.is_file() or not path.is_relative_to(root.resolve()):
                continue
            inventory.append((
                path,
                str(item.get("file_key") or f"{remote_prefix}:{stable_id('codex', 'source-file', relative)}"),
                str(item.get("profile_key") or remote_profile_key),
            ))
    else:
        for path in default_files:
            relative = path.relative_to(root).as_posix()
            inventory.append((
                path, f'file:{stable_id("codex", "source-file", relative)}', CODEX_DEFAULT_PROFILE_KEY,
            ))
        inventory.extend(external_inventory)

    if (
        require_state_inventory
        and not state_inventory_complete
        and not unibase.codex_external_history_is_proven(source_id, host_key)
    ):
        raise RuntimeError("Codex state inventory is unavailable or incomplete")

    scan_generation = unibase.begin_source_scan(source_id)
    parser_version = PARSER_VERSION
    seen_paths = []
    parsed_files = 0
    imported = 0
    processed_lines = 0
    malformed_lines = 0
    token_count_events = 0
    minimum_timestamp = None
    maximum_timestamp = None
    dirty_event_keys: set[EventIdentity] = set()
    try:
        for path, file_key, profile_key in inventory:
            seen_paths.append(file_key)
            stat = path.stat()
            previous = unibase.file_checkpoint(source_id, file_key)
            if (
                previous
                and not force_full_scan
                and int(previous.get("parser_version") or 0) == parser_version
                and int(previous["size"]) == stat.st_size
                and int(previous["mtime_ns"]) == stat.st_mtime_ns
            ):
                continue
            content_hash = _file_hash(path)
            unchanged = bool(
                previous
                and not force_full_scan
                and int(previous.get("parser_version") or 0) == parser_version
                and previous.get("content_hash") == content_hash
                and int(previous["size"]) == stat.st_size
            )
            if unchanged:
                unibase.upsert_source_file(
                    source_id, file_key, "codex_rollout", size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                    complete_offset=stat.st_size, content_hash=content_hash, scan_generation=scan_generation,
                    parser_version=parser_version,
                )
                continue
            unibase.register_content_blob(content_hash, stat.st_size, "codex", parser_version)
            source_file_id = int(previous["source_file_id"]) if previous else unibase.upsert_source_file(
                source_id, file_key, "codex_rollout", size=0, mtime_ns=0, content_hash=None,
                scan_generation=scan_generation, parser_version=parser_version,
            )
            stream_key, metadata_model = rollout_metadata(path, content_hash)
            model = remote_models.get(path.resolve(), state_rollouts.get(path.resolve(), backup_models.get(path.name, metadata_model)))
            telemetry = scan_rollout_deduplicated_usage(path, stream_key, model)
            diagnostics = telemetry["diagnostics"]
            processed_lines += int(diagnostics["processed_lines"])
            malformed_lines += int(diagnostics["malformed_lines"])
            token_count_events += int(diagnostics["token_count_events"])
            file_minimum = diagnostics["minimum_timestamp"]
            file_maximum = diagnostics["maximum_timestamp"]
            if file_minimum and (minimum_timestamp is None or file_minimum < minimum_timestamp):
                minimum_timestamp = file_minimum
            if file_maximum and (maximum_timestamp is None or file_maximum > maximum_timestamp):
                maximum_timestamp = file_maximum
            parsed_events = []
            for item in telemetry["usage_events"]:
                event_key = item["dedup_key"]
                parsed_events.append({
                    "provider": "codex",
                    "profile_key": profile_key,
                    "event_key": event_key,
                    "stream_key": stream_key,
                    "timestamp_utc": item["timestamp_utc"],
                    "occurred_at": item["occurred_at"],
                    "model": model,
                    "native_provider_id": "openai",
                    "semantics": "codex_global_dedup",
                    "classification": item["classification"],
                    "input_tokens": item["input_tokens"],
                    "cache_read_tokens": item["cache_read_tokens"],
                    "cache_write_tokens": 0,
                    "output_tokens": item["output_tokens"],
                    "reasoning_tokens": item["reasoning_tokens"],
                    "cost_usd": None,
                    "cost_kind": "unavailable",
                })
                imported += 1
            if non_destructive:
                dirty_event_keys.update(
                    unibase.add_events(source_id, source_file_id, parsed_events, scan_generation)
                )
            else:
                dirty_event_keys.update(
                    unibase.replace_source_file_events(source_id, source_file_id, parsed_events, scan_generation)
                )
            unibase.upsert_source_file(
                source_id, file_key, "codex_rollout", size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                complete_offset=stat.st_size, content_hash=content_hash, scan_generation=scan_generation,
                parser_version=parser_version,
            )
            parsed_files += 1
        if is_live and not state_inventory_complete:
            seen_paths.extend(
                key for key in unibase.source_file_keys(source_id, file_kind="codex_rollout")
                if key.startswith("external:")
            )
        if non_destructive:
            seen_paths.extend(key for key in unibase.source_file_keys(source_id) if key not in seen_paths)
        unibase.ensure_codex_subtree_fallbacks(source_id, host_key)
        unibase.reconcile_source_files(
            source_id,
            scan_generation,
            seen_paths,
            rebuild_active=False,
            dirty_event_keys=dirty_event_keys,
            complete=(not non_destructive and (not is_live or state_inventory_complete)),
        )
        if is_live and not state_inventory_complete:
            unibase.mark_source_error(source_id, _codex_mapping_error(pending_external_files))
        active_events = unibase.active_event_rows("codex")
        return _codex_import_result(
            files=len(set(seen_paths)),
            scanned_files=parsed_files,
            processed_lines=processed_lines,
            malformed_lines=malformed_lines,
            token_count_events=token_count_events,
            minimum_timestamp=minimum_timestamp,
            maximum_timestamp=maximum_timestamp,
            processed_records=imported,
            active_event_count=len(active_events),
            pending_external_files=pending_external_files,
        )
    except Exception as exc:
        unibase.mark_source_error(source_id, sanitize_error(exc) or "Codex import failed")
        raise
