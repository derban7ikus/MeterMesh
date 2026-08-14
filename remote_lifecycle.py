"""Transport-independent remote host lifecycle for MeterMesh.

The dashboard process owns the Unibase and the public host registry.  Remote
credentials and transport commands live in an owner-only file and are consumed
by :mod:`remote_worker`, so a normal HTTP request never receives or logs them.

Remote data is exchanged as immutable, manifest-described generations.  A
generation is not eligible for indexing until every manifest entry exists,
has the declared size and hash, and the candidate contains no undeclared
files.  The previous successful generation remains available until the new
generation has been imported successfully.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Protocol

try:  # pragma: no cover - Windows uses the in-process lock fallback.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

from unibase import (
    LOCAL_HOST_KEY,
    Unibase,
    maintenance_lock_key,
    sanitize_error,
    stable_id,
    utc_now,
    validate_host_key,
)


PROTOCOL_VERSION = 1
MANIFEST_FILE = "manifest.json"
CURRENT_FILE = "current"
DEFAULT_REPLICA_DIRECTORY = "replicas"
DEFAULT_CONNECTION_FILE = "remote-connections.json"
DEFAULT_STATE_FILE = "remote-state.json"
DEFAULT_REMOTE_KEY_DIRECTORY = "remote-keys"
DEFAULT_REMOTE_KNOWN_HOSTS_FILE = "remote-known_hosts"
DEFAULT_SIDECAR_USER = "root"
DEFAULT_SIDECAR_PORT = 2222
GENERATION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
COMPONENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/# @-]{0,199}$")
USER_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PUBLIC_KEY_PATTERN = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]+={0,3}(?: [^\r\n]*)?$")
REMOTE_PATH_PATTERN = re.compile(r"^[^\x00\r\n]{1,2048}$")
FORBIDDEN_CONFIG_KEYS = {
    "password",
    "passphrase",
    "private_key",
    "private_key_data",
    "secret",
    "token",
}
ALLOWED_CONFIG_KEYS = {
    "address",
    "host",
    "user",
    "port",
    "identity_file",
    "known_hosts_file",
    "remote_codex_root",
    "remote_state_db",
    "remote_opencode_db",
    "remote_work_dir",
    "export_command",
    "sidecar",
}


class RemoteLifecycleError(RuntimeError):
    """Base class for safe, user-facing remote lifecycle failures."""


class ManifestValidationError(RemoteLifecycleError):
    """A candidate generation violates the immutable manifest contract."""


class ConnectionConfigError(RemoteLifecycleError):
    """Owner-only remote connection configuration is invalid."""


class TransportError(RemoteLifecycleError):
    """SSH/rsync or another transport failed without exposing its command."""


@dataclass(frozen=True)
class ManifestFile:
    relative_path: str
    size: int
    sha256: str
    model: str | None = None


@dataclass(frozen=True)
class PublishedGeneration:
    host_key: str
    generation_id: str
    path: Path
    previous_generation: str | None
    manifest: dict


def _safe_component(value: object, label: str) -> str:
    text = str(value or "")
    if not COMPONENT_PATTERN.fullmatch(text):
        raise ManifestValidationError(f"Invalid {label}")
    return text


def _safe_generation_id(value: object) -> str:
    text = str(value or "")
    if not GENERATION_PATTERN.fullmatch(text):
        raise ManifestValidationError("Invalid generation id")
    return text


def _safe_relative_path(value: object, *, roots: tuple[str, ...]) -> str:
    text = str(value or "")
    if not text or "\\" in text or "\x00" in text:
        raise ManifestValidationError("Manifest path is not safe")
    path = PurePosixPath(text)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ManifestValidationError("Manifest path is not safe")
    if not path.parts or path.parts[0] not in roots:
        raise ManifestValidationError("Manifest path is outside the provider namespace")
    return path.as_posix()


def _safe_model(value: object) -> str:
    text = str(value or "(unknown)").strip()
    if not MODEL_PATTERN.fullmatch(text):
        raise ManifestValidationError("Manifest model is not allowlisted")
    return text


def _safe_sha256(value: object) -> str:
    text = str(value or "").lower()
    if not SHA256_PATTERN.fullmatch(text):
        raise ManifestValidationError("Manifest hash is invalid")
    return text


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_no_symlink(root: Path, relative_path: str) -> Path:
    root = Path(root)
    if root.is_symlink():
        raise ManifestValidationError("Generation root must not be a symlink")
    root = root.resolve()
    current = root
    for component in PurePosixPath(relative_path).parts:
        current = current / component
        if current.is_symlink():
            raise ManifestValidationError("Manifest generation contains a symlink")
    return current


def _has_symlink_between(root: Path, relative_path: str) -> bool:
    """Return whether a candidate path or one of its components is a link."""
    root = Path(root)
    if root.is_symlink():
        return True
    current = root
    for component in PurePosixPath(relative_path).parts:
        current = current / component
        if current.is_symlink():
            return True
    return False


def _parse_completed_at(value: object) -> str:
    text = str(value or "")
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestValidationError("Manifest completed_at is invalid") from exc
    if parsed.tzinfo is None:
        raise ManifestValidationError("Manifest completed_at must include a timezone")
    return text


def _manifest_entries(manifest: dict) -> dict[str, ManifestFile]:
    providers = manifest.get("providers")
    if not isinstance(providers, dict):
        raise ManifestValidationError("Manifest providers are missing")
    entries: dict[str, ManifestFile] = {}

    codex = providers.get("codex")
    if codex is not None:
        if not isinstance(codex, dict) or not isinstance(codex.get("roots"), list):
            raise ManifestValidationError("Codex manifest roots are invalid")
        seen_roots: set[str] = set()
        for root in codex["roots"]:
            if not isinstance(root, dict):
                raise ManifestValidationError("Codex manifest root is invalid")
            root_key = _safe_component(root.get("root_key"), "Codex root key")
            if root_key in seen_roots:
                raise ManifestValidationError("Codex root keys must be unique")
            seen_roots.add(root_key)
            rollouts = root.get("rollouts")
            if not isinstance(rollouts, list):
                raise ManifestValidationError("Codex manifest rollouts are invalid")
            for rollout in rollouts:
                if not isinstance(rollout, dict):
                    raise ManifestValidationError("Codex manifest rollout is invalid")
                relative = str(rollout.get("path") or "")
                path = PurePosixPath(relative)
                if not path.parts or path.parts[0] not in {"sessions", "archived_sessions"}:
                    raise ManifestValidationError("Codex rollout path is invalid")
                if path.name.startswith(".") or not path.name.startswith("rollout-") or not path.name.endswith(".jsonl"):
                    raise ManifestValidationError("Codex rollout filename is invalid")
                safe_rollout = _safe_relative_path(relative, roots=("sessions", "archived_sessions"))
                full = f"codex/roots/{root_key}/{safe_rollout}"
                if full in entries:
                    raise ManifestValidationError("Manifest contains a duplicate file")
                try:
                    size = int(rollout["size"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ManifestValidationError("Codex rollout size is invalid") from exc
                if size < 0:
                    raise ManifestValidationError("Codex rollout size is invalid")
                entries[full] = ManifestFile(
                    full,
                    size,
                    _safe_sha256(rollout.get("sha256")),
                    _safe_model(rollout.get("model")),
                )

    opencode = providers.get("opencode")
    if opencode is not None:
        if not isinstance(opencode, dict):
            raise ManifestValidationError("OpenCode manifest is invalid")
        snapshot = opencode.get("snapshot")
        if snapshot is not None:
            if not isinstance(snapshot, dict):
                raise ManifestValidationError("OpenCode snapshot is invalid")
            relative = _safe_relative_path(snapshot.get("path"), roots=("opencode",))
            if relative != "opencode/opencode.db":
                raise ManifestValidationError("OpenCode snapshot must be opencode/opencode.db")
            try:
                size = int(snapshot["size"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ManifestValidationError("OpenCode snapshot size is invalid") from exc
            if size < 0:
                raise ManifestValidationError("OpenCode snapshot size is invalid")
            entries[relative] = ManifestFile(relative, size, _safe_sha256(snapshot.get("sha256")))

    unknown = set(providers) - {"codex", "opencode"}
    if unknown:
        raise ManifestValidationError("Manifest contains an unsupported provider")
    return entries


def validate_manifest(
    manifest: object,
    generation_root: Path,
    *,
    expected_host_key: str | None = None,
    require_manifest_file: bool = False,
) -> dict[str, ManifestFile]:
    """Validate manifest metadata and every file in a candidate generation."""
    if not isinstance(manifest, dict):
        raise ManifestValidationError("Manifest must be an object")
    if manifest.get("protocol_version") != PROTOCOL_VERSION:
        raise ManifestValidationError("Unsupported manifest protocol version")
    try:
        host_key = validate_host_key(manifest.get("host_key"))
    except ValueError as exc:
        raise ManifestValidationError("Manifest host key is invalid") from exc
    if expected_host_key is not None and host_key != validate_host_key(expected_host_key):
        raise ManifestValidationError("Manifest host does not match the configured host")
    generation_id = _safe_generation_id(manifest.get("generation_id"))
    _parse_completed_at(manifest.get("completed_at"))
    entries = _manifest_entries(manifest)
    generation_root = Path(generation_root)
    if not generation_root.is_dir() or generation_root.is_symlink():
        raise ManifestValidationError("Generation directory is unavailable")
    manifest_path = generation_root / MANIFEST_FILE
    if require_manifest_file and not manifest_path.is_file():
        raise ManifestValidationError("Published generation has no manifest")
    for relative, entry in entries.items():
        path = _ensure_no_symlink(generation_root, relative)
        if not path.is_file():
            raise ManifestValidationError(f"Manifest file is missing: {relative}")
        stat_result = path.stat()
        if stat_result.st_size != entry.size:
            raise ManifestValidationError(f"Manifest file size mismatch: {relative}")
        if _file_sha256(path) != entry.sha256:
            raise ManifestValidationError(f"Manifest file hash mismatch: {relative}")
    declared = set(entries)
    actual: set[str] = set()
    for path in generation_root.rglob("*"):
        relative = path.relative_to(generation_root).as_posix()
        if path.is_symlink():
            raise ManifestValidationError("Generation contains a symlink")
        if path.is_file() and relative != MANIFEST_FILE:
            actual.add(relative)
    undeclared = actual - declared
    if undeclared:
        raise ManifestValidationError("Generation contains files absent from the manifest")
    # Read the value once so malformed generation IDs cannot be hidden in an
    # otherwise valid directory name.
    if _safe_generation_id(generation_id) != generation_id:
        raise ManifestValidationError("Invalid generation id")
    return entries


def _atomic_write(path: Path, content: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(temporary, flags, mode or 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory = None
        if directory is not None:
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _owner_only_path(path: Path | str, label: str) -> Path:
    """Resolve an owner-controlled path without following a final symlink."""
    value = Path(path).expanduser()
    if value.is_symlink():
        raise ConnectionConfigError(f"{label} must not be a symlink")
    if value.exists() and not value.is_file():
        raise ConnectionConfigError(f"{label} must be a file")
    return value


def _check_owner_file_mode(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ConnectionConfigError(f"{label} must not be a symlink")
    if path.exists() and path.stat().st_mode & 0o077:
        raise ConnectionConfigError(f"{label} must be owner-only")


def _run_enrollment_command(command: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConnectionConfigError("SSH enrollment command is unavailable") from exc
    if result.returncode != 0:
        raise ConnectionConfigError("SSH enrollment command failed")
    return result


def _public_key_line(path: Path) -> str:
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as exc:
        raise ConnectionConfigError("Generated public key is unreadable") from exc
    if len(lines) != 1 or not PUBLIC_KEY_PATTERN.fullmatch(lines[0]):
        raise ConnectionConfigError("Generated public key is invalid")
    return lines[0]


def generate_remote_identity_key(host_key: str, key_path: Path | str) -> dict[str, str]:
    """Create one owner-only Ed25519 client key for a remote host.

    Existing keys are never replaced. The private key stays in the owner's
    filesystem; only the public key is returned so it can be installed in a
    sidecar's read-only authorized-keys mount.
    """
    host_key = validate_host_key(host_key)
    private_path = _owner_only_path(key_path, "Identity file")
    public_path = Path(f"{private_path}.pub")
    if public_path.is_symlink():
        raise ConnectionConfigError("Identity public key must not be a symlink")
    private_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(private_path.parent, 0o700)
    except OSError:
        pass
    if private_path.exists():
        _check_owner_file_mode(private_path, "Identity file")
        if not public_path.is_file():
            raise ConnectionConfigError("Identity public key is missing")
    else:
        _run_enrollment_command([
            "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"metermesh:{host_key}",
            "-f", str(private_path),
        ])
    try:
        os.chmod(private_path, 0o600)
        os.chmod(public_path, 0o644)
    except OSError:
        pass
    return {
        "identity_file": str(private_path),
        "public_key_file": str(public_path),
        "public_key": _public_key_line(public_path),
    }


def enroll_known_host(
    address: str,
    port: int,
    known_hosts_file: Path | str,
    *,
    accept_new_host_key: bool = False,
) -> dict[str, str]:
    """Enroll a sidecar host key into an owner-only known-hosts file.

    Enrollment is explicit because ssh-keyscan establishes transport
    reachability, not cryptographic identity. Operators should verify the
    printed fingerprint out of band before passing ``accept_new_host_key``.
    Subsequent runs reject a changed key instead of replacing it.
    """
    address = str(address or "").strip()
    try:
        port = int(port)
    except (TypeError, ValueError) as exc:
        raise ConnectionConfigError("Connection port is invalid") from exc
    if not address or any(char.isspace() for char in address) or "/" in address or not 1 <= port <= 65535:
        raise ConnectionConfigError("Connection address is invalid")
    if not accept_new_host_key:
        raise ConnectionConfigError("Known-host enrollment requires --accept-new-host-key")
    path = _owner_only_path(known_hosts_file, "Known-hosts file")
    _check_owner_file_mode(path, "Known-hosts file")
    result = _run_enrollment_command([
        "ssh-keyscan", "-T", "10", "-p", str(port), "-t", "ed25519", address,
    ])
    scanned = [line.strip() for line in result.stdout.splitlines() if line.strip() and not line.startswith("#")]
    if not scanned:
        raise ConnectionConfigError("SSH host did not provide an Ed25519 host key")
    host_token = address if port == 22 else f"[{address}]:{port}"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    existing_lines = [line for line in existing.splitlines() if line.strip()]
    for line in scanned:
        fields = line.split()
        if len(fields) < 3 or fields[1] != "ssh-ed25519":
            raise ConnectionConfigError("SSH host key scan returned an invalid key")
        key_blob = fields[2]
        same_host = [item.split() for item in existing_lines if item.split() and item.split()[0] == host_token]
        if same_host and all(len(item) >= 3 and item[1] == "ssh-ed25519" and item[2] == key_blob for item in same_host):
            continue
        if same_host:
            raise ConnectionConfigError("SSH host key changed; refusing to replace known host")
        existing_lines.append(line)
    _atomic_write(path, "\n".join(existing_lines) + "\n", mode=0o600)
    return {"known_hosts_file": str(path), "host": host_token, "host_key": scanned[0]}


def enroll_authorized_key(public_key: str, authorized_keys_file: Path | str) -> dict[str, str]:
    """Install an owner-generated public key in a sidecar key file."""
    if not PUBLIC_KEY_PATTERN.fullmatch(public_key.strip()):
        raise ConnectionConfigError("Public key is invalid")
    path = _owner_only_path(authorized_keys_file, "Authorized-keys file")
    _check_owner_file_mode(path, "Authorized-keys file")
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    blob = public_key.split()[1]
    def key_blob(line: str) -> str | None:
        fields = line.split()
        try:
            key_type = fields.index("ssh-ed25519")
        except ValueError:
            return None
        return fields[key_type + 1] if key_type + 1 < len(fields) else None

    if not any(key_blob(line) == blob for line in existing.splitlines()):
        restricted = f"no-agent-forwarding,no-port-forwarding,no-X11-forwarding,no-pty {public_key.strip()}"
        content = existing.rstrip("\n")
        content = f"{content}\n{restricted}" if content else restricted
        _atomic_write(path, content + "\n", mode=0o600)
    return {"authorized_keys_file": str(path), "public_key": public_key.strip()}


def enroll_sidecar(
    *,
    host_key: str,
    address: str,
    port: int = DEFAULT_SIDECAR_PORT,
    user: str = DEFAULT_SIDECAR_USER,
    key_path: Path | str,
    known_hosts_file: Path | str,
    authorized_keys_file: Path | str | None = None,
    accept_new_host_key: bool = False,
) -> dict[str, str]:
    """Generate a client key and enroll the matching sidecar host key."""
    config = validate_connection_config({"address": address, "user": user, "port": port})
    identity = generate_remote_identity_key(host_key, key_path)
    known = enroll_known_host(
        config["address"], config["port"], known_hosts_file,
        accept_new_host_key=accept_new_host_key,
    )
    authorized: dict[str, str] = {}
    if authorized_keys_file is not None:
        authorized = enroll_authorized_key(identity["public_key"], authorized_keys_file)
    return {**identity, **known, **authorized, "host_key": validate_host_key(host_key), "user": config["user"], "port": str(config["port"])}


@contextlib.contextmanager
def _owner_file_lock(path: Path):
    """Serialize JSON read-modify-write operations across worker processes."""
    if fcntl is None:
        yield
        return
    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class ReplicaStore:
    """Owner-controlled immutable generation storage for all remote hosts."""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser()
        if self.root.is_symlink():
            raise RemoteLifecycleError("Replica root must not be a symlink")
        self.root.mkdir(parents=True, exist_ok=True)
        self.locks_root = self.root / ".locks"
        if self.locks_root.is_symlink():
            raise RemoteLifecycleError("Replica lock root must not be a symlink")
        self.locks_root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
            os.chmod(self.locks_root, 0o700)
        except OSError:
            pass

    def host_root(self, host_key: str) -> Path:
        return self.root / validate_host_key(host_key)

    def generations_root(self, host_key: str) -> Path:
        host_root = self.host_root(host_key)
        if host_root.is_symlink():
            raise RemoteLifecycleError("Replica host root must not be a symlink")
        path = host_root / "generations"
        if path.is_symlink():
            raise RemoteLifecycleError("Replica generations root must not be a symlink")
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.host_root(host_key), 0o700)
            os.chmod(path, 0o700)
        except OSError:
            pass
        return path

    def staging_root(self, host_key: str) -> Path:
        host_root = self.host_root(host_key)
        if host_root.is_symlink():
            raise RemoteLifecycleError("Replica host root must not be a symlink")
        path = host_root / ".staging"
        if path.is_symlink():
            raise RemoteLifecycleError("Replica staging root must not be a symlink")
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.host_root(host_key), 0o700)
            os.chmod(path, 0o700)
        except OSError:
            pass
        return path

    def prepare_candidate(self, host_key: str, generation_id: str | None = None) -> Path:
        generation = _safe_generation_id(generation_id or uuid.uuid4().hex)
        candidate = self.staging_root(host_key) / generation
        if candidate.exists():
            raise RemoteLifecycleError("Generation staging directory already exists")
        candidate.mkdir(parents=True)
        try:
            os.chmod(candidate, 0o700)
        except OSError:
            pass
        return candidate

    def generation_path(self, host_key: str, generation_id: str) -> Path:
        return self.generations_root(host_key) / _safe_generation_id(generation_id)

    def current_generation(self, host_key: str) -> str | None:
        pointer = self.host_root(host_key) / CURRENT_FILE
        if not pointer.is_file() or pointer.is_symlink():
            return None
        generation = pointer.read_text(encoding="utf-8").strip()
        if not generation:
            return None
        generation = _safe_generation_id(generation)
        if not self.generation_path(host_key, generation).is_dir():
            return None
        return generation

    def set_current(self, host_key: str, generation_id: str | None) -> None:
        pointer = self.host_root(host_key) / CURRENT_FILE
        if generation_id is None:
            pointer.unlink(missing_ok=True)
            return
        generation = _safe_generation_id(generation_id)
        if not self.generation_path(host_key, generation).is_dir():
            raise RemoteLifecycleError("Cannot point current at an unpublished generation")
        _atomic_write(pointer, generation + "\n", mode=0o600)

    def remove_host(self, host_key: str) -> None:
        shutil.rmtree(self.host_root(host_key), ignore_errors=False)


class ReplicaPublisher:
    """Validate and atomically publish one candidate generation."""

    def __init__(self, store: ReplicaStore):
        self.store = store

    def publish(self, host_key: str, candidate: Path, manifest: dict) -> PublishedGeneration:
        host_key = validate_host_key(host_key)
        if not isinstance(manifest, dict):
            raise ManifestValidationError("Manifest must be an object")
        candidate = Path(candidate)
        generation_id = _safe_generation_id(manifest.get("generation_id"))
        staging_root = self.store.staging_root(host_key)
        if staging_root.is_symlink() or candidate.is_symlink():
            raise ManifestValidationError("Generation candidate is outside the staging directory")
        try:
            relative_candidate = candidate.absolute().relative_to(staging_root.absolute())
        except ValueError as exc:
            raise ManifestValidationError("Generation candidate is outside the staging directory") from exc
        if _has_symlink_between(staging_root, relative_candidate.as_posix()):
            raise ManifestValidationError("Generation candidate is outside the staging directory")
        previous = self.store.current_generation(host_key)
        validate_manifest(manifest, candidate, expected_host_key=host_key)
        manifest_path = candidate / MANIFEST_FILE
        _atomic_write(manifest_path, json.dumps(manifest, sort_keys=True, indent=2) + "\n", mode=0o600)
        validate_manifest(manifest, candidate, expected_host_key=host_key, require_manifest_file=True)
        destination = self.store.generation_path(host_key, generation_id)
        if destination.exists():
            raise ManifestValidationError("Generation id has already been published")
        candidate.parent.mkdir(parents=True, exist_ok=True)
        os.replace(candidate, destination)
        self.store.set_current(host_key, generation_id)
        return PublishedGeneration(host_key, generation_id, destination, previous, manifest)

    def load_current(self, host_key: str) -> tuple[Path, dict, dict[str, ManifestFile]] | None:
        generation_id = self.store.current_generation(host_key)
        if generation_id is None:
            return None
        path = self.store.generation_path(host_key, generation_id)
        manifest_path = path / MANIFEST_FILE
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ManifestValidationError("Published generation manifest is unreadable") from exc
        entries = validate_manifest(manifest, path, expected_host_key=host_key, require_manifest_file=True)
        return path, manifest, entries


def validate_connection_config(config: object) -> dict:
    """Validate an owner-only SSH/rsync config without accepting secrets."""
    if not isinstance(config, dict):
        raise ConnectionConfigError("Connection config must be an object")
    if FORBIDDEN_CONFIG_KEYS.intersection(config):
        raise ConnectionConfigError("Connection config cannot contain credentials")
    if set(config) - ALLOWED_CONFIG_KEYS:
        raise ConnectionConfigError("Connection config contains an unsupported field")
    address = str(config.get("address") or config.get("host") or "").strip()
    if not address or any(char.isspace() for char in address) or len(address) > 253 or "/" in address:
        raise ConnectionConfigError("Connection address is invalid")
    user = str(config.get("user") or "").strip()
    if not USER_PATTERN.fullmatch(user):
        raise ConnectionConfigError("Connection user is invalid")
    try:
        port = int(config.get("port", 22))
    except (TypeError, ValueError) as exc:
        raise ConnectionConfigError("Connection port is invalid") from exc
    if not 1 <= port <= 65535:
        raise ConnectionConfigError("Connection port is invalid")
    normalized = dict(config)
    normalized.update({"address": address, "user": user, "port": port})
    for key in (
        "identity_file", "known_hosts_file", "remote_codex_root", "remote_state_db",
        "remote_opencode_db", "remote_work_dir",
    ):
        value = normalized.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not REMOTE_PATH_PATTERN.fullmatch(value):
            raise ConnectionConfigError(f"Connection {key} is invalid")
    if "export_command" in normalized:
        command = normalized["export_command"]
        if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
            raise ConnectionConfigError("Connection export_command is invalid")
        normalized["export_command"] = list(command)
    if "sidecar" in normalized and not isinstance(normalized["sidecar"], bool):
        raise ConnectionConfigError("Connection sidecar flag is invalid")
    return normalized


class ConnectionConfigStore:
    """Read/write owner-only connection metadata; never exposes it to HTTP."""

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        if self.path.is_symlink():
            raise ConnectionConfigError("Connection config must not be a symlink")
        mode = self.path.stat().st_mode & 0o777
        if mode & 0o077:
            raise ConnectionConfigError("Connection config must be owner-only")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConnectionConfigError("Connection config is unreadable") from exc
        if not isinstance(value, dict):
            raise ConnectionConfigError("Connection config is invalid")
        hosts = value.get("hosts", value)
        if not isinstance(hosts, dict):
            raise ConnectionConfigError("Connection config hosts are invalid")
        normalized: dict[str, dict] = {}
        for key, item in hosts.items():
            try:
                host_key = validate_host_key(key)
            except ValueError as exc:
                raise ConnectionConfigError("Connection config host key is invalid") from exc
            normalized[host_key] = validate_connection_config(item)
        return normalized

    def get(self, host_key: str) -> dict | None:
        host_key = validate_host_key(host_key)
        with self._lock, _owner_file_lock(self.path):
            return self._read().get(host_key)

    def hosts(self) -> list[str]:
        with self._lock, _owner_file_lock(self.path):
            return sorted(self._read())

    def set(self, host_key: str, config: dict) -> dict:
        host_key = validate_host_key(host_key)
        normalized = validate_connection_config(config)
        with self._lock, _owner_file_lock(self.path):
            hosts = self._read()
            hosts[host_key] = normalized
            _atomic_write(self.path, json.dumps({"version": 1, "hosts": hosts}, sort_keys=True, indent=2) + "\n", mode=0o600)
        return dict(normalized)

    def remove(self, host_key: str) -> None:
        host_key = validate_host_key(host_key)
        with self._lock, _owner_file_lock(self.path):
            hosts = self._read()
            if host_key in hosts:
                del hosts[host_key]
                if hosts:
                    _atomic_write(self.path, json.dumps({"version": 1, "hosts": hosts}, sort_keys=True, indent=2) + "\n", mode=0o600)
                else:
                    self.path.unlink(missing_ok=True)


def public_connection_status(store: ConnectionConfigStore, host_key: str) -> dict:
    """Return only non-sensitive connection state for the host API."""
    return {"configured": store.get(host_key) is not None, "transport": "ssh-rsync"}


def _safe_remote_error(exc: BaseException) -> str:
    message = sanitize_error(exc)
    if "/" in message or "\\" in message:
        return f"Remote refresh failed ({exc.__class__.__name__})"
    return message


class RemoteStateStore:
    """Durable, non-secret per-host lifecycle state."""

    def __init__(self, path: Path | str):
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        if self.path.is_symlink():
            raise RemoteLifecycleError("Remote state must not be a symlink")
        mode = self.path.stat().st_mode & 0o777
        if mode & 0o077:
            raise RemoteLifecycleError("Remote state must be owner-only")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RemoteLifecycleError("Remote state is unreadable") from exc
        hosts = payload.get("hosts", {}) if isinstance(payload, dict) else {}
        if not isinstance(hosts, dict):
            raise RemoteLifecycleError("Remote state is invalid")
        return {str(key): dict(value) for key, value in hosts.items() if isinstance(value, dict)}

    def all(self) -> dict[str, dict]:
        with self._lock, _owner_file_lock(self.path):
            return self._read()

    @staticmethod
    def _public(host_key: str, value: dict) -> dict:
        return {
            "host_key": host_key,
            "status": str(value.get("status") or "disconnected"),
            "lifecycle_epoch": int(value.get("lifecycle_epoch") or 0),
            "generation_id": value.get("generation_id"),
            "last_successful_generation": value.get("last_successful_generation"),
            "warning": value.get("warning"),
            "error": value.get("error"),
            "updated_at": value.get("updated_at"),
        }

    def get(self, host_key: str) -> dict:
        host_key = validate_host_key(host_key)
        with self._lock, _owner_file_lock(self.path):
            value = self._read().get(host_key, {})
            return self._public(host_key, value)

    def update(self, host_key: str, **changes: object) -> dict:
        host_key = validate_host_key(host_key)
        with self._lock, _owner_file_lock(self.path):
            hosts = self._read()
            current = dict(hosts.get(host_key, {}))
            current.update(changes)
            current["host_key"] = host_key
            current["updated_at"] = utc_now()
            hosts[host_key] = current
            _atomic_write(self.path, json.dumps({"version": 1, "hosts": hosts}, sort_keys=True, indent=2) + "\n", mode=0o600)
            return self._public(host_key, current)

    def remove(self, host_key: str) -> None:
        host_key = validate_host_key(host_key)
        with self._lock, _owner_file_lock(self.path):
            hosts = self._read()
            if host_key in hosts:
                del hosts[host_key]
                if hosts:
                    _atomic_write(self.path, json.dumps({"version": 1, "hosts": hosts}, sort_keys=True, indent=2) + "\n", mode=0o600)
                else:
                    self.path.unlink(missing_ok=True)


class RemoteTransport(Protocol):
    def sync(self, host_key: str, config: dict, candidate: Path, previous_generation: str | None = None) -> object:
        """Fill candidate with a complete, manifest-described generation."""


def _ssh_target(config: dict) -> str:
    return f"{config['user']}@{config['address']}"


class SshRsyncTransport:
    """Native source-host exporter plus rsync fetcher.

    The remote command is deliberately configurable so a source host can use
    an installed helper or a checked-out MeterMesh tree.  The default invokes
    ``python3 -m remote_replica export`` and transfers only its generation
    directory; state databases and credentials never cross the boundary.
    """

    def __init__(self, *, runner: Callable[..., subprocess.CompletedProcess] | None = None, timeout: int = 900):
        self.runner = runner or subprocess.run
        self.timeout = timeout

    def _ssh_options(self, config: dict) -> list[str]:
        options = ["-o", "BatchMode=yes"]
        if config.get("known_hosts_file"):
            options.extend(["-o", f"UserKnownHostsFile={config['known_hosts_file']}", "-o", "StrictHostKeyChecking=yes"])
        if config.get("identity_file"):
            options.extend(["-i", str(config["identity_file"])])
        return ["-p", str(config["port"]), *options]

    def _run(self, command: list[str]) -> subprocess.CompletedProcess:
        try:
            result = self.runner(command, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise TransportError("Remote transport timed out") from exc
        except OSError as exc:
            raise TransportError("Remote transport is unavailable") from exc
        if result.returncode != 0:
            raise TransportError(f"Remote transport command failed with exit code {result.returncode}")
        return result

    def sync(self, host_key: str, config: dict, candidate: Path, previous_generation: str | None = None) -> object:
        config = validate_connection_config(config)
        host_key = validate_host_key(host_key)
        candidate = Path(candidate)
        candidate.mkdir(parents=True, exist_ok=True)
        remote_work_dir = str(config.get("remote_work_dir") or "/tmp")
        remote_candidate = f"{remote_work_dir.rstrip('/')}/.metermesh-{host_key}-{uuid.uuid4().hex}"
        command = list(config.get("export_command") or ["python3", "-m", "remote_replica", "export"])
        command.extend(["--host-key", host_key, "--output", remote_candidate])
        for key, flag in (
            ("remote_codex_root", "--codex-root"),
            ("remote_state_db", "--state-db"),
            ("remote_opencode_db", "--opencode-db"),
        ):
            if config.get(key):
                command.extend([flag, str(config[key])])
        if previous_generation:
            command.extend(["--previous-generation", _safe_generation_id(previous_generation)])
        remote_command = shlex.join(command)
        target = _ssh_target(config)
        ssh = ["ssh", *self._ssh_options(config), target, remote_command]
        try:
            self._run(ssh)
            rsync_ssh = shlex.join(["ssh", *self._ssh_options(config)])
            rsync = ["rsync", "-a", "--delete"]
            if not config.get("sidecar"):
                rsync.append("--protect-args")
            rsync.extend([
                "-e", rsync_ssh,
                f"{target}:{remote_candidate.rstrip('/')}/", str(candidate) + "/",
            ])
            self._run(rsync)
            if not (candidate / MANIFEST_FILE).is_file():
                raise TransportError("Remote transport returned no manifest")
        finally:
            cleanup = ["ssh", *self._ssh_options(config), target, f"rm -rf -- {shlex.quote(remote_candidate)}"]
            try:
                self.runner(cleanup, capture_output=True, text=True, timeout=min(self.timeout, 30))
            except Exception:
                pass
        return None


class RemoteLifecycle:
    """Run remote sync/import transitions without putting secrets in HTTP."""

    def __init__(
        self,
        database_path: Path | str,
        *,
        replica_root: Path | str | None = None,
        connection_store: ConnectionConfigStore | None = None,
        state_store: RemoteStateStore | None = None,
        transport: RemoteTransport | None = None,
        importer: Callable[[str, Path, dict], object] | None = None,
        max_workers: int = 4,
    ):
        self.database_path = Path(database_path).expanduser().resolve()
        self.database = Unibase(self.database_path)
        app_root = self.database_path.parent
        self.store = ReplicaStore(replica_root or app_root / DEFAULT_REPLICA_DIRECTORY)
        self.connections = connection_store or ConnectionConfigStore(app_root / DEFAULT_CONNECTION_FILE)
        self.states = state_store or RemoteStateStore(app_root / DEFAULT_STATE_FILE)
        self.transport = transport or SshRsyncTransport()
        self.importer = importer
        self.max_workers = max(1, min(int(max_workers), 16))
        self.publisher = ReplicaPublisher(self.store)
        self._host_locks: dict[str, threading.RLock] = {}
        self._host_locks_guard = threading.Lock()
        self._import_lock = threading.Lock()

    def _host_lock(self, host_key: str) -> threading.RLock:
        with self._host_locks_guard:
            return self._host_locks.setdefault(host_key, threading.RLock())

    @contextlib.contextmanager
    def _host_guard(self, host_key: str):
        """Serialize refresh/disconnect/forget across worker processes too."""
        host_key = validate_host_key(host_key)
        with self._host_lock(host_key):
            host_root = self.store.host_root(host_key)
            if host_root.is_symlink():
                raise RemoteLifecycleError("Replica host root must not be a symlink")
            host_root.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(host_root, 0o700)
            except OSError:
                pass
            lock_path = self.store.locks_root / f"{host_key}.lock"
            handle = lock_path.open("a+", encoding="utf-8")
            try:
                try:
                    os.chmod(lock_path, 0o600)
                except OSError:
                    pass
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()

    def host_state(self, host_key: str) -> dict:
        return self.states.get(host_key)

    def all_states(self) -> dict[str, dict]:
        return self.states.all()

    def configure_host(self, host_key: str, config: dict, display_name: str | None = None) -> dict:
        host_key = validate_host_key(host_key)
        if host_key == LOCAL_HOST_KEY:
            raise ConnectionConfigError("The local host cannot use remote transport")
        with self._host_guard(host_key):
            self.database.ensure_host(host_key, display_name)
            self.connections.set(host_key, config)
            previous = self.states.get(host_key)
            return self.states.update(
                host_key,
                status="configured",
                lifecycle_epoch=int(previous.get("lifecycle_epoch") or 0) + 1,
                warning=None,
                error=None,
            )

    def disconnect(self, host_key: str) -> dict:
        host_key = validate_host_key(host_key)
        if host_key == LOCAL_HOST_KEY:
            raise RemoteLifecycleError("The local host cannot be disconnected")
        with self._host_guard(host_key):
            previous = self.states.get(host_key)
            return self.states.update(
                host_key,
                status="disconnected",
                lifecycle_epoch=int(previous.get("lifecycle_epoch") or 0) + 1,
                warning=None,
                error=None,
            )

    def forget(self, host_key: str) -> None:
        host_key = validate_host_key(host_key)
        if host_key == LOCAL_HOST_KEY:
            raise RemoteLifecycleError("The local host cannot be forgotten")
        with self._host_guard(host_key):
            self.database.forget_host(host_key)
            self.connections.remove(host_key)
            self.states.remove(host_key)
            host_root = self.store.host_root(host_key)
            if host_root.exists():
                self.store.remove_host(host_key)

    def _transition(self, host_key: str, status: str, **changes: object) -> dict:
        return self.states.update(host_key, status=status, **changes)

    def refresh_host(self, host_key: str) -> dict:
        host_key = validate_host_key(host_key)
        if host_key == LOCAL_HOST_KEY:
            raise RemoteLifecycleError("Remote refresh cannot target the local host")
        with self._host_guard(host_key):
            config = self.connections.get(host_key)
            if config is None:
                return self._transition(host_key, "error", warning=None, error="Remote host is not configured")
            current_state = self.states.get(host_key)
            if current_state["status"] == "disconnected":
                return current_state
            previous = self.store.current_generation(host_key)
            lifecycle_epoch = self.database.lifecycle_epoch()
            self._transition(host_key, "syncing", warning=None, error=None)
            candidate = self.store.prepare_candidate(host_key)
            published: PublishedGeneration | None = None
            try:
                self.transport.sync(host_key, config, candidate, previous)
                manifest_path = candidate / MANIFEST_FILE
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if self.database.lifecycle_epoch() != lifecycle_epoch:
                    raise RemoteLifecycleError("Remote refresh was invalidated by a newer lifecycle decision")
                published = self.publisher.publish(host_key, candidate, manifest)
                self._transition(host_key, "published", generation_id=published.generation_id, warning=None, error=None)
                if self.importer is None:
                    return self._transition(host_key, "published", generation_id=published.generation_id, warning=None, error=None)
                if self.database.lifecycle_epoch() != lifecycle_epoch:
                    self.store.set_current(host_key, previous)
                    return self._transition(host_key, "stale", generation_id=previous, error=None)
                with self._import_lock:
                    self._transition(host_key, "importing", generation_id=published.generation_id, warning=None, error=None)
                    import_result = self.importer(host_key, published.path, published.manifest)
                if self.database.lifecycle_epoch() != lifecycle_epoch:
                    self.store.set_current(host_key, previous)
                    return self._transition(host_key, "stale", generation_id=previous, error=None)
                return self._transition(
                    host_key,
                    "ready",
                    generation_id=published.generation_id,
                    last_successful_generation=published.generation_id,
                    warning=(
                        f"{int(import_result['model_mismatches'])} rollout model metadata mismatch(es); manifest model used"
                        if isinstance(import_result, dict) and int(import_result.get("model_mismatches") or 0) > 0
                        else None
                    ),
                    error=None,
                )
            except Exception as exc:  # noqa: BLE001
                if published is not None:
                    self.store.set_current(host_key, previous)
                else:
                    candidate_parent = candidate.parent
                    shutil.rmtree(candidate, ignore_errors=True)
                    if not any(candidate_parent.iterdir()):
                        candidate_parent.rmdir()
                return self._transition(host_key, "error", generation_id=previous, warning=None, error=_safe_remote_error(exc))

    def refresh_all(
        self,
        *,
        local_refresh: Callable[[], object] | None = None,
        host_keys: Iterable[str] | None = None,
    ) -> dict[str, dict]:
        """Start local work immediately and sync configured remote hosts in parallel."""
        requested = list(host_keys) if host_keys is not None else self.connections.hosts()
        remote_hosts = [validate_host_key(host) for host in requested if host != LOCAL_HOST_KEY]
        results: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="metermesh-remote") as pool:
            futures: dict[str, Future] = {}
            if local_refresh is not None:
                futures[LOCAL_HOST_KEY] = pool.submit(local_refresh)
            for host_key in sorted(set(remote_hosts)):
                futures[host_key] = pool.submit(self.refresh_host, host_key)
            for host_key, future in futures.items():
                try:
                    value = future.result()
                    results[host_key] = value if isinstance(value, dict) else {"state": "succeeded", "result": value}
                except Exception as exc:  # noqa: BLE001
                    results[host_key] = {"state": "error", "error": _safe_remote_error(exc)}
        return results


def remote_paths_for_manifest(generation_path: Path, manifest: dict) -> dict[str, list[dict]]:
    """Return safe import descriptors for the current published generation."""
    validate_manifest(manifest, generation_path, expected_host_key=manifest.get("host_key"), require_manifest_file=True)
    descriptors: dict[str, list[dict]] = {"codex": [], "opencode": []}
    codex = manifest.get("providers", {}).get("codex", {})
    for root in codex.get("roots", []) if isinstance(codex, dict) else []:
        root_key = _safe_component(root.get("root_key"), "Codex root key")
        profile_key = stable_id("codex", "remote-profile", manifest["host_key"], root_key)
        for rollout in root.get("rollouts", []):
            relative = _safe_relative_path(rollout.get("path"), roots=("sessions", "archived_sessions"))
            descriptors["codex"].append({
                "root_key": root_key,
                "profile_key": profile_key,
                "relative_path": relative,
                "file_key": f"remote:{root_key}:{stable_id('codex', 'source-file', relative)}",
                "model": _safe_model(rollout.get("model")),
            })
    opencode = manifest.get("providers", {}).get("opencode", {})
    if isinstance(opencode, dict) and isinstance(opencode.get("snapshot"), dict):
        descriptors["opencode"].append({
            "relative_path": "opencode/opencode.db",
            "path": str(generation_path / "opencode" / "opencode.db"),
        })
    return descriptors
