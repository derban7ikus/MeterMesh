"""Source-host exporter for the PR 2 immutable replica protocol."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Iterable

from codex_usage import (
    _state_inventory,
    profile_key_for,
    rollout_metadata,
    subtree_key,
)
from opencode_usage import snapshot_opencode_database
from unibase import CODEX_DEFAULT_PROFILE_KEY, stable_id, utc_now, validate_host_key


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_source_path(source: Path) -> Path:
    source = Path(source).expanduser()
    current = source
    while True:
        if current.is_symlink():
            raise RuntimeError("Replica source path contains a symlink")
        if current.parent == current:
            break
        current = current.parent
    resolved = source.resolve()
    if not resolved.is_file():
        raise RuntimeError("Replica source file is unavailable")
    return resolved


def _safe_copy(source: Path, destination: Path) -> None:
    source = _safe_source_path(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    try:
        os.chmod(destination.parent, 0o700)
        os.chmod(destination, 0o600)
    except OSError:
        pass


def _rollout_inventory(codex_root: Path, state_db: Path | None) -> Iterable[dict]:
    configured_root = codex_root.expanduser()
    if configured_root.is_symlink():
        raise RuntimeError("Codex replica root must not be a symlink")
    if not configured_root.is_dir():
        raise RuntimeError("Codex replica root is unavailable")
    root = configured_root.resolve()
    state_rollouts: dict[Path, str] = {}
    state_profiles: dict[str, str] = {}
    state_entries: list[tuple[Path, Path, str]] = []
    if state_db is not None:
        state_rollouts, state_profiles, state_entries, _complete = _state_inventory(state_db.expanduser(), root)
    profile_by_subtree = state_profiles
    candidates: dict[Path, tuple[Path, str, str]] = {}
    for path, sessions_root, relative in state_entries:
        candidates[path.resolve()] = (sessions_root, relative, profile_by_subtree.get(subtree_key(sessions_root), CODEX_DEFAULT_PROFILE_KEY))

    files: set[Path] = {
        _safe_source_path(path)
        for path, _sessions_root, _relative in state_entries
        if path.is_file() and not path.is_symlink()
    }
    for directory_name in ("sessions", "archived_sessions"):
        directory = root / directory_name
        if directory.is_dir() and not directory.is_symlink():
            files.update(
                _safe_source_path(path)
                for path in directory.glob("**/rollout-*.jsonl")
                if path.is_file() and not path.is_symlink()
            )
    for path in sorted(files):
        candidate = candidates.get(path)
        if candidate is not None:
            sessions_root, relative, profile_key = candidate
        else:
            # Files below the configured root are deterministic default-profile
            # files. Unknown external roots are not emitted without state
            # evidence, so the receiver never guesses a profile.
            if not path.is_relative_to(root):
                continue
            directory_name = "archived_sessions" if "archived_sessions" in path.parts else "sessions"
            marker = path.parts.index(directory_name)
            sessions_root = Path(*path.parts[: marker + 1])
            relative = path.relative_to(sessions_root).as_posix()
            profile_key = profile_key_for(sessions_root, root)
        root_key = stable_id("codex", "remote-root", profile_key)
        model = state_rollouts.get(path, rollout_metadata(path, _sha256(path))[1])
        manifest_path = f"{sessions_root.name}/{relative}"
        yield {
            "path": path,
            "root_key": root_key,
            "profile_key": profile_key,
            "relative_path": manifest_path,
            "size": path.stat().st_size,
            "sha256": _sha256(path),
            "model": model,
        }


def export_generation(
    *,
    host_key: str,
    output: Path,
    codex_root: Path | None = None,
    state_db: Path | None = None,
    opencode_db: Path | None = None,
) -> dict:
    host_key = validate_host_key(host_key)
    output = output.expanduser()
    if output.is_symlink():
        raise RuntimeError("Replica output directory must not be a symlink")
    if output.exists():
        if any(output.iterdir()):
            raise RuntimeError("Replica output directory must be empty")
    else:
        output.mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(output, 0o700)
    except OSError:
        pass
    providers: dict[str, dict] = {}
    if codex_root is not None:
        rollouts = list(_rollout_inventory(codex_root, state_db))
        roots: dict[str, dict] = {}
        for item in rollouts:
            root = roots.setdefault(item["root_key"], {"root_key": item["root_key"], "rollouts": []})
            relative = item["relative_path"]
            destination_relative = f"codex/roots/{item['root_key']}/{relative}"
            destination = output / destination_relative
            _safe_copy(item["path"], destination)
            root["rollouts"].append({
                "path": relative,
                "size": item["size"],
                "sha256": item["sha256"],
                "model": item["model"],
            })
        providers["codex"] = {"roots": [roots[key] for key in sorted(roots)]}
    if opencode_db is not None:
        source = opencode_db.expanduser()
        if source.is_file():
            destination = output / "opencode" / "opencode.db"
            snapshot_opencode_database(source, destination)
            providers["opencode"] = {
                "snapshot": {
                    "path": "opencode/opencode.db",
                    "size": destination.stat().st_size,
                    "sha256": _sha256(destination),
                }
            }
    if not providers:
        raise RuntimeError("No supported provider source was configured for the replica")
    manifest = {
        "host_key": host_key,
        "generation_id": uuid.uuid4().hex,
        "protocol_version": 1,
        "completed_at": utc_now(),
        "providers": providers,
    }
    # The manifest is the readiness marker and is written last.
    temporary = output / ".manifest.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            handle.write(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output / "manifest.json")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Export a MeterMesh remote replica generation")
    subparsers = parser.add_subparsers(dest="command", required=True)
    export = subparsers.add_parser("export")
    export.add_argument("--host-key", required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--codex-root", type=Path)
    export.add_argument("--state-db", type=Path)
    export.add_argument("--opencode-db", type=Path)
    export.add_argument("--previous-generation")
    args = parser.parse_args()
    if args.command == "export":
        export_generation(
            host_key=args.host_key,
            output=args.output,
            codex_root=args.codex_root,
            state_db=args.state_db,
            opencode_db=args.opencode_db,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
