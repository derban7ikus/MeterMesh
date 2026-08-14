#!/usr/bin/env python3
"""Run opt-in end-to-end tests against the machine's real provider data.

The suite deliberately does not use the user's normal ``~/.metermesh`` path.
It creates a temporary Unibase, imports the real Codex, Claude, and OpenCode
trees, starts the previous build, then starts the current build against the
same index. The Docker case does the same with a named Docker volume.

This is intentionally separate from the normal unit-test discovery because it
needs Docker, a working npm install, and potentially a long read of real usage
history.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = Path(__file__).with_name("real-compose.yml")
MIGRATION_BACKUP_SUFFIX = ".pre-migration-11.bak"
PROVIDERS = ("codex", "claude", "opencode")


class TestFailure(RuntimeError):
    """A real-environment assertion failed."""


def log(message: str) -> None:
    print(f"[real-e2e] {message}", flush=True)


def command_text(args: list[str]) -> str:
    return shlex.join(args)


def run_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    log(f"$ {command_text(args)}")
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=capture,
    )
    if check and result.returncode != 0:
        detail = ""
        if capture:
            detail = "\n" + "\n".join((result.stdout + result.stderr).splitlines()[-30:])
        raise TestFailure(f"command failed ({result.returncode}): {command_text(args)}{detail}")
    return result


def require_command(name: str) -> None:
    if shutil.which(name) is None:
        raise TestFailure(f"required command is unavailable: {name}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def provider_paths(home: Path) -> dict[str, Path]:
    paths = {
        "codex_root": home / ".codex",
        "codex_db": home / ".codex" / "state_5.sqlite",
        "claude_root": home / ".claude",
        "claude_projects": home / ".claude" / "projects",
        "opencode_root": home / ".local" / "share" / "opencode",
        "opencode_db": home / ".local" / "share" / "opencode" / "opencode.db",
    }
    expected = (
        ("Codex source directory", paths["codex_root"], "dir"),
        ("Codex state database", paths["codex_db"], "file"),
        ("Claude source directory", paths["claude_root"], "dir"),
        ("Claude projects directory", paths["claude_projects"], "dir"),
        ("OpenCode source directory", paths["opencode_root"], "dir"),
        ("OpenCode database", paths["opencode_db"], "file"),
    )
    missing = []
    for label, path, kind in expected:
        valid = path.is_dir() if kind == "dir" else path.is_file()
        if not valid:
            missing.append(f"{label}: {path}")
    if missing:
        raise TestFailure(
            "real-provider precondition failed; missing:\n  " + "\n  ".join(missing)
        )
    return paths


class ProviderGuard:
    """Track the small amount of source-tree state the test may legitimately touch."""

    def __init__(self, paths: dict[str, Path]) -> None:
        self.paths = paths
        self.add_stat = {
            paths[f"{provider}_root"] / "add_stat": None
            for provider in PROVIDERS
        }
        self.add_stat_existed = {path: path.exists() for path in self.add_stat}
        self.source_db_stats = {
            paths[key]: self._stat(paths[key])
            for key in ("codex_db", "opencode_db")
        }

    @staticmethod
    def _stat(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_size, stat.st_mtime_ns

    def finish(self) -> None:
        problems: list[str] = []
        for path, before in self.source_db_stats.items():
            after = self._stat(path)
            if before != after:
                log(f"provider database changed during test (possibly concurrent provider activity): {path}")

        for path, existed in self.add_stat_existed.items():
            if existed or not path.exists():
                continue
            try:
                children = list(path.iterdir())
            except OSError as exc:
                problems.append(f"could not inspect test-created {path}: {exc}")
                continue
            if children:
                problems.append(
                    f"test-created {path} contains {len(children)} item(s); left in place"
                )
            else:
                path.rmdir()
                log(f"removed empty test-created directory {path}")

        if problems:
            raise TestFailure("source-tree guard failed:\n  " + "\n  ".join(problems))


def http_bytes(base_url: str, path: str, timeout: float = 10.0) -> bytes:
    request = Request(base_url.rstrip("/") + path, headers={"Accept": "*/*"})
    with urlopen(request, timeout=timeout) as response:
        body = response.read()
        if response.status != 200:
            raise TestFailure(f"GET {path} returned HTTP {response.status}")
        return body


def http_json(base_url: str, path: str, timeout: float = 10.0) -> dict:
    try:
        return json.loads(http_bytes(base_url, path, timeout).decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise TestFailure(f"GET {path} did not return JSON") from exc


def process_is_alive(process: subprocess.Popen[str] | None) -> bool:
    return process is not None and process.poll() is None


def container_is_running(container: str) -> bool:
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", container],
        text=True,
        capture_output=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def provider_ready(settings: dict, usage: dict) -> tuple[bool, str]:
    unibase = settings.get("unibase") or {}
    if unibase.get("state") != "ready":
        return False, f"Unibase state={unibase.get('state', '-')!r}"

    source_counts: dict[str, int] = {}
    for provider in PROVIDERS:
        rows = (settings.get("sources") or {}).get(provider) or []
        live = [row for row in rows if row.get("kind") == "live"]
        if not live:
            return False, f"{provider} live source is not registered"
        row = live[0]
        status = row.get("status")
        event_count = int(row.get("event_count") or 0)
        source_counts[provider] = event_count
        if status not in {"ready", "not_indexed"} or row.get("error"):
            return False, f"{provider} source status={status!r} error={bool(row.get('error'))}"
        if event_count <= 0:
            return False, f"{provider} source has no indexed events yet"

    breakdown = usage.get("provider_breakdown") or {}
    usage_counts = {
        provider: int((breakdown.get(provider) or {}).get("events") or 0)
        for provider in PROVIDERS
    }
    missing = [provider for provider, count in usage_counts.items() if count <= 0]
    if missing:
        return False, f"usage provider breakdown is still empty: {', '.join(missing)}"
    total_tokens = int((usage.get("totals") or {}).get("total_tokens") or 0)
    if total_tokens <= 0:
        return False, "usage total is still zero"
    return True, (
        "ready; source events="
        + ", ".join(f"{provider}:{source_counts[provider]}" for provider in PROVIDERS)
        + f"; total_tokens={total_tokens}"
    )


def wait_for_index(
    base_url: str,
    *,
    timeout: int,
    process: subprocess.Popen[str] | None = None,
    container: str | None = None,
) -> tuple[dict, dict]:
    deadline = time.monotonic() + timeout
    next_report = 0.0
    last_reason = "not started"
    while time.monotonic() < deadline:
        if process is not None and not process_is_alive(process):
            raise TestFailure(f"MeterMesh process exited with code {process.returncode}")
        if container is not None and not container_is_running(container):
            raise TestFailure("MeterMesh container stopped before indexing completed")
        try:
            settings = http_json(base_url, "/api/settings")
            usage = http_json(base_url, "/api/usage?provider=all&range=all&timezone=UTC")
            ready, reason = provider_ready(settings, usage)
            last_reason = reason
            if ready:
                log(f"index ready: {reason}")
                return settings, usage
        except (HTTPError, URLError, TimeoutError, OSError, TestFailure, json.JSONDecodeError) as exc:
            last_reason = str(exc)

        now = time.monotonic()
        if now >= next_report:
            log(f"waiting for index ({last_reason})")
            next_report = now + 15
        time.sleep(2)
    raise TestFailure(f"timed out after {timeout}s waiting for real provider index: {last_reason}")


def summary_from_http(settings: dict, usage: dict) -> dict:
    breakdown = usage.get("provider_breakdown") or {}
    return {
        "active_events": int(((settings.get("unibase") or {}).get("counts") or {}).get("active_events") or 0),
        "retained_variants": int(((settings.get("unibase") or {}).get("counts") or {}).get("retained_variants") or 0),
        "total_tokens": int((usage.get("totals") or {}).get("total_tokens") or 0),
        "providers": {
            provider: int((breakdown.get(provider) or {}).get("events") or 0)
            for provider in PROVIDERS
        },
    }


def assert_real_summary(summary: dict, label: str) -> None:
    if summary["active_events"] <= 0 or summary["retained_variants"] <= 0:
        raise TestFailure(f"{label}: index has no retained events: {summary}")
    if summary["total_tokens"] <= 0:
        raise TestFailure(f"{label}: total tokens are zero")
    missing = [provider for provider, count in summary["providers"].items() if count <= 0]
    if missing:
        raise TestFailure(f"{label}: providers have no events: {', '.join(missing)}")


def archive_ref(ref: str, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    archive_path = destination.parent / f"{destination.name}.tar"
    with archive_path.open("wb") as output:
        result = subprocess.run(
            ["git", "archive", "--format=tar", ref],
            cwd=REPO_ROOT,
            stdout=output,
            stderr=subprocess.PIPE,
            text=False,
        )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace") if result.stderr else ""
        raise TestFailure(f"could not archive previous ref {ref!r}: {detail.strip()}")
    try:
        with tarfile.open(archive_path, mode="r") as archive:
            archive.extractall(destination)
    finally:
        archive_path.unlink(missing_ok=True)


def copy_current_tree(destination: Path) -> None:
    ignored_names = {
        ".git",
        "node_modules",
        "dist",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".venv",
    }

    def ignore(_path: str, names: list[str]) -> set[str]:
        return {name for name in names if name in ignored_names}

    shutil.copytree(REPO_ROOT, destination, ignore=ignore)


def sqlite_summary(path: Path) -> dict:
    import sqlite3

    if not path.is_file():
        raise TestFailure(f"Unibase was not created: {path}")
    with sqlite3.connect(path) as connection:
        version = int(connection.execute("pragma user_version").fetchone()[0])
        active_events = int(connection.execute("select count(*) from active_events").fetchone()[0])
        retained_variants = int(connection.execute("select count(*) from event_variants").fetchone()[0])
        sample_ids = [
            int(row[0])
            for row in connection.execute(
                "select canonical_event_id from active_events order by canonical_event_id limit 5"
            )
        ]
    return {
        "schema": version,
        "active_events": active_events,
        "retained_variants": retained_variants,
        "sample_ids": sample_ids,
        "migration_backup": Path(str(path) + MIGRATION_BACKUP_SUFFIX).is_file(),
    }


def docker_sqlite_summary(container: str) -> dict:
    script = (
        "import json, pathlib, sqlite3; "
        "p=pathlib.Path('/data/unibase/unibase.sqlite3'); "
        "c=sqlite3.connect(p); "
        "version=int(c.execute('pragma user_version').fetchone()[0]); "
        "active=int(c.execute('select count(*) from active_events').fetchone()[0]); "
        "variants=int(c.execute('select count(*) from event_variants').fetchone()[0]); "
        "ids=[int(r[0]) for r in c.execute("
        "'select canonical_event_id from active_events order by canonical_event_id limit 5')]; "
        "print(json.dumps({'schema':version,'active_events':active,'retained_variants':variants,"
        "'sample_ids':ids,'migration_backup':pathlib.Path(str(p)+'.pre-migration-11.bak').is_file()}))"
    )
    result = run_command(
        ["docker", "exec", container, "python3", "-c", script],
        capture=True,
    )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise TestFailure(f"container returned an invalid Unibase summary: {result.stdout}") from exc


def assert_migration(old_db: dict, new_db: dict, label: str) -> None:
    if old_db["schema"] != 11:
        raise TestFailure(f"{label}: previous build did not create schema 11: {old_db}")
    if new_db["schema"] != 12:
        raise TestFailure(f"{label}: current build did not migrate to schema 12: {new_db}")
    if not new_db["migration_backup"]:
        raise TestFailure(f"{label}: schema-11 migration backup was not created")
    if new_db["active_events"] <= 0 or new_db["retained_variants"] <= 0:
        raise TestFailure(f"{label}: upgrade lost the indexed data: {new_db}")
    old_ids = set(old_db["sample_ids"])
    new_ids = set(new_db["sample_ids"])
    if old_ids and not old_ids.intersection(new_ids):
        raise TestFailure(
            f"{label}: no sampled canonical event survived the upgrade; old={old_db} new={new_db}"
        )


def compose_environment(
    *,
    image: str,
    volume: str,
    host_port: int,
) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": str(Path.home()),
            "METERMESH_IMAGE": image,
            "METERMESH_VOLUME": volume,
            "METERMESH_HOST_PORT": str(host_port),
            "METERMESH_UID": str(os.getuid()),
            "METERMESH_GID": str(os.getgid()),
        }
    )
    return environment


def compose_command(project: str, *args: str) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-name",
        project,
        "--file",
        str(COMPOSE_FILE),
        *args,
    ]


def compose_exec(
    project: str,
    environment: dict[str, str],
    *args: str,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return run_command(
        compose_command(project, *args),
        env=environment,
        capture=capture,
        check=check,
    )


def stop_process(process: subprocess.Popen[str] | None, label: str) -> None:
    if process is None or process.poll() is not None:
        return
    log(f"stopping {label}")
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        log(f"{label} did not stop gracefully; killing it")
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=20)


def start_native_server(
    context: Path,
    database: Path,
    paths: dict[str, Path],
    port: int,
    log_path: Path,
) -> subprocess.Popen[str]:
    command = [
        sys.executable,
        "dashboard_api.py",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--unibase-db",
        str(database),
        "--db",
        str(paths["codex_db"]),
        "--claude-projects",
        str(paths["claude_projects"]),
        "--opencode-db",
        str(paths["opencode_db"]),
    ]
    log(f"$ {command_text(command)} (background; log={log_path})")
    output = log_path.open("w", encoding="utf-8")
    environment = os.environ.copy()
    environment["PYTHONUNBUFFERED"] = "1"
    kwargs: dict = {
        "cwd": context,
        "env": environment,
        "stdout": output,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    output.close()
    return process


def start_vite(context: Path, frontend_port: int, api_port: int, log_path: Path) -> subprocess.Popen[str]:
    npm = shutil.which("npm") or "npm"
    command = [
        npm,
        "run",
        "dev",
        "--",
        "--host",
        "127.0.0.1",
        "--port",
        str(frontend_port),
    ]
    log(f"$ {command_text(command)} (background; log={log_path})")
    output = log_path.open("w", encoding="utf-8")
    environment = os.environ.copy()
    environment["METERMESH_API_PORT"] = str(api_port)
    kwargs: dict = {
        "cwd": context,
        "env": environment,
        "stdout": output,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    output.close()
    return process


def run_docker_upgrade(paths: dict[str, Path], previous_ref: str, timeout: int, keep: bool) -> None:
    guard = ProviderGuard(paths)
    work = Path(tempfile.mkdtemp(prefix="metermesh-real-docker-"))
    suffix = uuid.uuid4().hex[:10]
    project = f"metermesh-real-{suffix}"
    old_image = f"metermesh-real-old:{suffix}"
    current_image = f"metermesh-real-current:{suffix}"
    volume = f"metermesh-real-unibase-{suffix}"
    host_port = free_port()
    environment = compose_environment(image=old_image, volume=volume, host_port=host_port)
    container = ""
    old_summary: dict | None = None
    try:
        log(f"Docker upgrade test: previous ref={previous_ref}; artifacts={work}")
        old_context = work / "previous"
        archive_ref(previous_ref, old_context)
        run_command(["docker", "build", "--progress=plain", "-t", old_image, str(old_context)])
        run_command(["docker", "volume", "create", volume], capture=True)

        compose_exec(project, environment, "up", "-d", "--no-build")
        container = compose_exec(project, environment, "ps", "-q", "metermesh", capture=True).stdout.strip()
        if not container:
            raise TestFailure("Compose did not create the previous-build container")
        base_url = f"http://127.0.0.1:{host_port}"
        old_settings, old_usage = wait_for_index(
            base_url,
            timeout=timeout,
            container=container,
        )
        old_summary = summary_from_http(old_settings, old_usage)
        assert_real_summary(old_summary, "Docker previous build")
        old_db = docker_sqlite_summary(container)
        if old_db["schema"] != 11:
            raise TestFailure(f"Docker previous build schema mismatch: {old_db}")
        log(f"previous Docker build is serving real data: {old_summary}; db={old_db}")
        index_body = http_bytes(base_url, "/")
        if b"<main id=\"app\"></main>" not in index_body:
            raise TestFailure("previous Docker build did not serve the built SPA")

        log("building the current image while the previous container is still running")
        run_command(["docker", "build", "--progress=plain", "-t", current_image, str(REPO_ROOT)])

        compose_exec(project, environment, "down", "--remove-orphans")
        environment = compose_environment(image=current_image, volume=volume, host_port=host_port)
        compose_exec(project, environment, "up", "-d", "--no-build")
        container = compose_exec(project, environment, "ps", "-q", "metermesh", capture=True).stdout.strip()
        if not container:
            raise TestFailure("Compose did not create the current-build container")
        current_settings, current_usage = wait_for_index(
            base_url,
            timeout=timeout,
            container=container,
        )
        current_summary = summary_from_http(current_settings, current_usage)
        assert_real_summary(current_summary, "Docker current build")
        current_db = docker_sqlite_summary(container)
        assert_migration(old_db, current_db, "Docker upgrade")
        log(f"current Docker build preserved real data: {current_summary}; db={current_db}")

        index_body = http_bytes(base_url, "/")
        if b"<main id=\"app\"></main>" not in index_body:
            raise TestFailure("current Docker build did not serve the built SPA")

        probe = str(Path.home() / ".codex" / f".metermesh-real-probe-{suffix}")
        probe_script = (
            "import os; p="
            + repr(probe)
            + "; "
            "\ntry:\n os.open(p, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600); print('writable'); os.unlink(p)\n"
            "except OSError: print('read-only')"
        )
        probe_result = run_command(
            ["docker", "exec", container, "python3", "-c", probe_script],
            capture=True,
        )
        if probe_result.stdout.strip() != "read-only":
            raise TestFailure("Docker provider bind mount accepted a write")
        log("Docker provider mounts remained read-only")
    except Exception:
        if container:
            logs = run_command(["docker", "logs", container], capture=True, check=False)
            if logs.stdout or logs.stderr:
                log("container log tail:\n" + "\n".join((logs.stdout + logs.stderr).splitlines()[-30:]))
        raise
    finally:
        compose_exec(project, environment, "down", "--remove-orphans", capture=True, check=False)
        run_command(["docker", "volume", "rm", "-f", volume], capture=True, check=False)
        run_command(["docker", "image", "rm", "-f", old_image, current_image], capture=True, check=False)
        try:
            guard.finish()
        finally:
            if keep:
                log(f"kept Docker artifacts at {work}; volume={volume}; images={old_image},{current_image}")
            else:
                shutil.rmtree(work, ignore_errors=True)


def run_native_upgrade(paths: dict[str, Path], previous_ref: str, timeout: int, keep: bool) -> None:
    guard = ProviderGuard(paths)
    work = Path(tempfile.mkdtemp(prefix="metermesh-real-native-"))
    old_process: subprocess.Popen[str] | None = None
    current_process: subprocess.Popen[str] | None = None
    vite_process: subprocess.Popen[str] | None = None
    try:
        log(f"native upgrade test: previous ref={previous_ref}; artifacts={work}")
        old_context = work / "previous"
        current_context = work / "current"
        archive_ref(previous_ref, old_context)
        copy_current_tree(current_context)

        # A clean dependency install and frontend build are part of the native
        # install path; neither context uses the repository's existing
        # node_modules directory.
        run_command(["npm", "ci"], cwd=old_context)
        run_command(["npm", "run", "build"], cwd=old_context)
        run_command(["npm", "ci"], cwd=current_context)
        run_command(["npm", "run", "build"], cwd=current_context)

        database = work / "unibase.sqlite3"
        api_port = free_port()
        frontend_port = free_port()
        old_process = start_native_server(
            old_context,
            database,
            paths,
            api_port,
            work / "previous-api.log",
        )
        base_api = f"http://127.0.0.1:{api_port}"
        old_settings, old_usage = wait_for_index(
            base_api,
            timeout=timeout,
            process=old_process,
        )
        old_summary = summary_from_http(old_settings, old_usage)
        assert_real_summary(old_summary, "native previous build")
        old_db = sqlite_summary(database)
        if old_db["schema"] != 11:
            raise TestFailure(f"native previous build schema mismatch: {old_db}")
        log(f"previous native build is serving real data: {old_summary}; db={old_db}")
        stop_process(old_process, "previous native server")
        old_process = None

        current_process = start_native_server(
            current_context,
            database,
            paths,
            api_port,
            work / "current-api.log",
        )
        current_settings, current_usage = wait_for_index(
            base_api,
            timeout=timeout,
            process=current_process,
        )
        current_summary = summary_from_http(current_settings, current_usage)
        assert_real_summary(current_summary, "native current build")
        current_db = sqlite_summary(database)
        assert_migration(old_db, current_db, "native upgrade")
        log(f"current native build preserved real data: {current_summary}; db={current_db}")

        vite_process = start_vite(
            current_context,
            frontend_port,
            api_port,
            work / "current-vite.log",
        )
        frontend_url = f"http://127.0.0.1:{frontend_port}"
        deadline = time.monotonic() + min(timeout, 120)
        frontend_reason = "not started"
        next_frontend_report = 0.0
        while time.monotonic() < deadline:
            if not process_is_alive(vite_process):
                raise TestFailure(f"Vite exited with code {vite_process.returncode}")
            try:
                body = http_bytes(frontend_url, "/")
                if b'id="app"' in body:
                    proxied_usage = http_json(
                        frontend_url,
                        "/api/usage?provider=all&range=all&timezone=UTC",
                    )
                    proxied_tokens = int(
                        (proxied_usage.get("totals") or {}).get("total_tokens") or 0
                    )
                    if proxied_tokens > 0:
                        log("native Vite frontend served the SPA and proxied real API data")
                        break
                    frontend_reason = f"Vite proxy returned zero tokens ({len(body)}-byte SPA)"
                else:
                    frontend_reason = f"Vite response lacks the app mount ({len(body)} bytes)"
            except (HTTPError, URLError, TimeoutError, OSError, TestFailure, json.JSONDecodeError) as exc:
                frontend_reason = str(exc)
            now = time.monotonic()
            if now >= next_frontend_report:
                log(f"waiting for native frontend ({frontend_reason})")
                next_frontend_report = now + 15
            time.sleep(1)
        else:
            raise TestFailure("timed out waiting for the native Vite frontend and API proxy")
    except Exception:
        for log_path in (work / "previous-api.log", work / "current-api.log", work / "current-vite.log"):
            if log_path.exists():
                log(f"{log_path.name} tail:\n" + "\n".join(log_path.read_text(errors="replace").splitlines()[-30:]))
        raise
    finally:
        stop_process(vite_process, "native Vite server")
        stop_process(current_process, "current native server")
        stop_process(old_process, "previous native server")
        try:
            guard.finish()
        finally:
            if keep:
                log(f"kept native artifacts at {work}")
            else:
                shutil.rmtree(work, ignore_errors=True)


def check_prerequisites(modes: list[str], previous_ref: str, home: Path) -> dict[str, Path]:
    require_command("git")
    if "docker" in modes:
        require_command("docker")
        run_command(["docker", "info"], capture=True)
        run_command(["docker", "compose", "version"], capture=True)
    if "native" in modes:
        require_command("npm")
    run_command(["git", "rev-parse", "--verify", previous_ref], cwd=REPO_ROOT, capture=True)
    return provider_paths(home)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        choices=("docker", "native"),
        action="append",
        help="run only this test type; repeat to run both (default: both)",
    )
    parser.add_argument(
        "--previous-ref",
        default=os.environ.get("METERMESH_E2E_PREVIOUS_REF", "main"),
        help="git ref used as the previous build (default: main)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=int(os.environ.get("METERMESH_REAL_TEST_TIMEOUT", "900")),
        help="seconds allowed for each real-provider import (default: 900)",
    )
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help="keep temporary contexts and logs; Docker images/volume are also kept",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    modes = args.only or ["docker", "native"]
    if args.timeout <= 0:
        raise TestFailure("--timeout must be positive")
    home = Path.home()
    paths = check_prerequisites(modes, args.previous_ref, home)
    log(
        "using real sources: "
        + ", ".join(str(paths[key]) for key in ("codex_db", "claude_projects", "opencode_db"))
    )
    log("normal ~/.metermesh is not used; each test owns a temporary Unibase")

    failures: list[tuple[str, BaseException]] = []
    tests = []
    if "docker" in modes:
        tests.append(("Docker previous-build upgrade", run_docker_upgrade))
    if "native" in modes:
        tests.append(("native previous-build upgrade", run_native_upgrade))

    for label, test in tests:
        log(f"BEGIN {label}")
        try:
            test(paths, args.previous_ref, args.timeout, args.keep_artifacts)
        except Exception as exc:  # noqa: BLE001
            failures.append((label, exc))
            log(f"FAIL {label}: {exc}")
            if args.keep_artifacts:
                traceback.print_exc()
        else:
            log(f"PASS {label}")

    if failures:
        log("real end-to-end suite failed")
        for label, exc in failures:
            log(f"  {label}: {exc}")
        return 1
    log("real end-to-end suite passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TestFailure as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1)
