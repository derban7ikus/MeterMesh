"""Owner-run remote lifecycle worker.

The HTTP server can enqueue or report host state without loading this module.
Run this worker from a user-owned service, cron job, or explicit CLI command so
the SSH/rsync transport and owner-only connection file stay outside the API
process.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from codex_usage import rollout_metadata
from dashboard_api import import_registered_source
from remote_lifecycle import (
    ConnectionConfigStore,
    DEFAULT_REMOTE_KEY_DIRECTORY,
    DEFAULT_REMOTE_KNOWN_HOSTS_FILE,
    DEFAULT_SIDECAR_PORT,
    DEFAULT_SIDECAR_USER,
    RemoteLifecycle,
    RemoteStateStore,
    enroll_authorized_key,
    generate_remote_identity_key,
    enroll_sidecar,
    remote_paths_for_manifest,
)
from unibase import DiscoveredSource, Unibase, stable_id, validate_host_key


def import_remote_generation(database_path: Path, host_key: str, generation_path: Path, manifest: dict) -> dict:
    """Register and import the immutable generation as one host unit."""
    database = Unibase(database_path)
    descriptors = remote_paths_for_manifest(generation_path, manifest)
    generation_id = str(manifest["generation_id"])
    completed_at = str(manifest["completed_at"])
    model_mismatches = 0
    for descriptor in descriptors["codex"]:
        path = generation_path / "codex" / "roots" / descriptor["root_key"] / descriptor["relative_path"]
        actual_model = rollout_metadata(path, "")[1]
        manifest_model = str(descriptor.get("model") or "(unknown)")
        if actual_model != "(unknown)" and manifest_model != "(unknown)" and actual_model != manifest_model:
            model_mismatches += 1
    codex_by_root: dict[str, list[dict]] = defaultdict(list)
    for descriptor in descriptors["codex"]:
        codex_by_root[str(descriptor["root_key"])].append(descriptor)
    sources: list[dict] = []
    with database.source_transaction():
        for root_key, rollouts in sorted(codex_by_root.items()):
            source_id = stable_id("remote-source", host_key, "codex", root_key)
            source = DiscoveredSource(
                source_id,
                "codex",
                "normalized_backup",
                generation_path / "codex" / "roots" / root_key,
                f"remote/codex/{root_key}",
                f"Remote Codex {root_key[:8]}",
                True,
                500,
                generation_id,
                completed_at,
                "ready",
                host_key=host_key,
            )
            database.register_source(source)
            row = next(row for row in database.sources(host_key=host_key) if row["source_id"] == source_id)
            row.update(
                remote_rollouts=rollouts,
                remote_profile_key=rollouts[0]["profile_key"],
                remote_file_prefix=f"remote:{root_key}",
            )
            sources.append(row)
        if descriptors["opencode"]:
            source_id = stable_id("remote-source", host_key, "opencode", "snapshot")
            source = DiscoveredSource(
                source_id,
                "opencode",
                "normalized_backup",
                generation_path / "opencode" / "opencode.db",
                "remote/opencode/snapshot",
                "Remote OpenCode",
                True,
                500,
                generation_id,
                completed_at,
                "ready",
                host_key=host_key,
            )
            database.register_source(source)
            row = next(row for row in database.sources(host_key=host_key) if row["source_id"] == source_id)
            sources.append(row)

        current_ids = {str(row["source_id"]) for row in sources}
        # A published generation is a complete view of the remote host. A
        # source root absent from it is disabled, retaining provenance without
        # leaving stale remote totals active.
        with database.connect() as conn:
            old_remote = conn.execute(
                "select source_id from sources where host_key = ? and kind = 'normalized_backup' and relative_name like 'remote/%'",
                (host_key,),
            ).fetchall()
            for row in old_remote:
                if str(row["source_id"]) not in current_ids:
                    conn.execute("update sources set enabled = 0, stale = 0, updated_at = ? where source_id = ?", (completed_at, row["source_id"]))
        for source in sources:
            import_registered_source(
                database,
                source,
                force_full_scan=True,
                non_destructive=False,
                host_transaction=True,
            )
    database.rebuild_active_events()
    return {
        "host_key": host_key,
        "generation_id": generation_id,
        "sources": len(sources),
        "model_mismatches": model_mismatches,
    }


def _lifecycle(database_path: Path) -> RemoteLifecycle:
    return RemoteLifecycle(
        database_path,
        connection_store=ConnectionConfigStore(database_path.parent / "remote-connections.json"),
        state_store=RemoteStateStore(database_path.parent / "remote-state.json"),
        importer=lambda host, generation, manifest: import_remote_generation(database_path, host, generation, manifest),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the MeterMesh owner-side remote lifecycle worker")
    parser.add_argument("--db", type=Path, required=True, help="Unibase path")
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser("configure")
    configure.add_argument("--host-key", required=True)
    configure.add_argument("--display-name")
    configure.add_argument("--address", required=True)
    configure.add_argument("--user", required=True)
    configure.add_argument("--port", type=int, default=22)
    configure.add_argument("--identity-file")
    configure.add_argument("--known-hosts-file")
    configure.add_argument("--remote-codex-root")
    configure.add_argument("--remote-state-db")
    configure.add_argument("--remote-opencode-db")
    configure.add_argument("--remote-work-dir", default="/tmp")
    configure.add_argument("--export-command", nargs="+")

    enroll = subparsers.add_parser(
        "enroll",
        help="generate a per-host SSH key and enroll a Docker sidecar host key",
    )
    enroll.add_argument("--host-key", required=True)
    enroll.add_argument("--display-name")
    enroll.add_argument("--address", required=True)
    enroll.add_argument("--user", default=DEFAULT_SIDECAR_USER)
    enroll.add_argument("--port", type=int, default=DEFAULT_SIDECAR_PORT)
    enroll.add_argument("--identity-file")
    enroll.add_argument("--known-hosts-file")
    enroll.add_argument("--authorized-keys-file")
    enroll.add_argument(
        "--key-only",
        action="store_true",
        help="generate the client key without contacting the sidecar yet",
    )
    enroll.add_argument(
        "--accept-new-host-key",
        action="store_true",
        help="explicitly trust the host key returned by ssh-keyscan",
    )
    enroll.add_argument("--remote-codex-root")
    enroll.add_argument("--remote-state-db")
    enroll.add_argument("--remote-opencode-db")
    enroll.add_argument("--remote-work-dir", default="/tmp/metermesh")

    for command in ("refresh", "disconnect", "forget"):
        item = subparsers.add_parser(command)
        if command != "refresh":
            item.add_argument("--host-key", required=True)
        else:
            item.add_argument("--host-key")
            item.add_argument("--all", action="store_true")

    args = parser.parse_args()
    database_path = args.db.expanduser().resolve()
    lifecycle = _lifecycle(database_path)
    if args.command == "configure":
        host_key = validate_host_key(args.host_key)
        config = {
            "address": args.address,
            "user": args.user,
            "port": args.port,
            "identity_file": args.identity_file,
            "known_hosts_file": args.known_hosts_file,
            "remote_codex_root": args.remote_codex_root,
            "remote_state_db": args.remote_state_db,
            "remote_opencode_db": args.remote_opencode_db,
            "remote_work_dir": args.remote_work_dir,
        }
        if args.export_command:
            config["export_command"] = args.export_command
        print(json.dumps(lifecycle.configure_host(host_key, config, args.display_name), sort_keys=True))
    elif args.command == "enroll":
        host_key = validate_host_key(args.host_key)
        key_path = args.identity_file or (
            database_path.parent / DEFAULT_REMOTE_KEY_DIRECTORY / host_key / "id_ed25519"
        )
        known_hosts_file = args.known_hosts_file or database_path.parent / DEFAULT_REMOTE_KNOWN_HOSTS_FILE
        if args.key_only:
            enrollment = generate_remote_identity_key(host_key, key_path)
            if args.authorized_keys_file:
                enrollment.update(enroll_authorized_key(enrollment["public_key"], args.authorized_keys_file))
            print(json.dumps({"host": {**enrollment, "host_key": host_key}, "configured": False}, sort_keys=True))
            return 0
        enrollment = enroll_sidecar(
            host_key=host_key,
            address=args.address,
            port=args.port,
            user=args.user,
            key_path=key_path,
            known_hosts_file=known_hosts_file,
            authorized_keys_file=args.authorized_keys_file,
            accept_new_host_key=args.accept_new_host_key,
        )
        config = {
            "address": args.address,
            "user": args.user,
            "port": args.port,
            "identity_file": enrollment["identity_file"],
            "known_hosts_file": enrollment["known_hosts_file"],
            "remote_codex_root": args.remote_codex_root,
            "remote_state_db": args.remote_state_db,
            "remote_opencode_db": args.remote_opencode_db,
            "remote_work_dir": args.remote_work_dir,
            "sidecar": True,
        }
        state = lifecycle.configure_host(host_key, config, args.display_name)
        print(json.dumps({"host": enrollment, "state": state}, sort_keys=True))
    elif args.command == "refresh":
        if args.all:
            print(json.dumps(lifecycle.refresh_all(), sort_keys=True))
        elif args.host_key:
            print(json.dumps(lifecycle.refresh_host(args.host_key), sort_keys=True))
        else:
            parser.error("refresh requires --host-key or --all")
    elif args.command == "disconnect":
        lifecycle.disconnect(args.host_key)
        print(json.dumps({"host_key": args.host_key, "status": "disconnected"}, sort_keys=True))
    elif args.command == "forget":
        lifecycle.forget(args.host_key)
        print(json.dumps({"host_key": args.host_key, "status": "forgotten"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
