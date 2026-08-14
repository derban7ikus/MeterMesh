#!/usr/bin/env python3
"""Allow only the exporter, rsync fetch, and temporary-generation cleanup."""

from __future__ import annotations

import os
import re
import shlex
import sys
from typing import NoReturn


SAFE_GENERATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
SIDECAR_CONFIG = "/run/metermesh/sidecar.env"


def _fail(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(126)


def _sidecar_config() -> dict[str, str]:
    values = {
        "METERMESH_SIDECAR_HOST_KEY": os.environ.get("METERMESH_SIDECAR_HOST_KEY", ""),
        "METERMESH_SIDECAR_WORK_DIR": os.environ.get("METERMESH_SIDECAR_WORK_DIR", "/tmp/metermesh"),
        "METERMESH_REMOTE_CODEX_ROOT": os.environ.get("METERMESH_REMOTE_CODEX_ROOT", ""),
        "METERMESH_REMOTE_STATE_DB": os.environ.get("METERMESH_REMOTE_STATE_DB", ""),
        "METERMESH_REMOTE_OPENCODE_DB": os.environ.get("METERMESH_REMOTE_OPENCODE_DB", ""),
    }
    try:
        with open(SIDECAR_CONFIG, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return values
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key in values:
            values[key] = value
    return values


def _safe_generation_path(value: str, work_dir: str, host_key: str) -> bool:
    prefix = f"{work_dir.rstrip('/')}/.metermesh-{host_key}-"
    if not value.startswith(prefix) or not value.endswith("/") and value.count("/") != prefix.count("/"):
        return False
    name = value.rstrip("/").rsplit("/", 1)[-1]
    return bool(re.fullmatch(rf"\.metermesh-{re.escape(host_key)}-[0-9a-f]{{32}}", name))


def _check_export(tokens: list[str], host_key: str, work_dir: str, config: dict[str, str]) -> None:
    if tokens[:4] != ["python3", "-m", "remote_replica", "export"]:
        _fail("sidecar accepts only the remote_replica exporter")
    values: dict[str, str] = {}
    index = 4
    allowed = {"--host-key", "--output", "--codex-root", "--state-db", "--opencode-db", "--previous-generation"}
    while index < len(tokens):
        flag = tokens[index]
        if flag not in allowed or index + 1 >= len(tokens) or flag in values:
            _fail("sidecar exporter arguments are invalid")
        values[flag] = tokens[index + 1]
        index += 2
    if values.get("--host-key") != host_key or "--output" not in values:
        _fail("sidecar exporter host or output is invalid")
    output = values["--output"]
    if not _safe_generation_path(output, work_dir, host_key):
        _fail("sidecar exporter output is outside its temporary area")
    if "--previous-generation" in values and not SAFE_GENERATION.fullmatch(values["--previous-generation"]):
        _fail("sidecar previous generation is invalid")
    expected_paths = {
        "--codex-root": config.get("METERMESH_REMOTE_CODEX_ROOT"),
        "--state-db": config.get("METERMESH_REMOTE_STATE_DB"),
        "--opencode-db": config.get("METERMESH_REMOTE_OPENCODE_DB"),
    }
    for flag, expected in expected_paths.items():
        if flag in values and expected and values[flag] != expected:
            _fail("sidecar exporter source path is not configured")


def _check_cleanup(tokens: list[str], host_key: str, work_dir: str) -> None:
    if len(tokens) != 4 or tokens[:3] != ["rm", "-rf", "--"]:
        _fail("sidecar accepts only generation cleanup")
    if not _safe_generation_path(tokens[3], work_dir, host_key):
        _fail("sidecar cleanup path is invalid")


def _check_rsync(tokens: list[str], host_key: str, work_dir: str) -> None:
    if not tokens or os.path.basename(tokens[0]) != "rsync" or "--server" not in tokens or "--sender" not in tokens:
        _fail("sidecar accepts only rsync sender sessions")
    paths = [token for token in tokens[1:] if token.startswith(f"{work_dir.rstrip('/')}/")]
    if len(paths) != 1 or not _safe_generation_path(paths[0], work_dir, host_key):
        _fail("sidecar rsync path is invalid")
    if any(".." in token or "\\" in token for token in tokens):
        _fail("sidecar rsync arguments are invalid")


def main() -> int:
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    config = _sidecar_config()
    try:
        tokens = shlex.split(original)
    except ValueError:
        _fail("sidecar command is invalid")
    if not tokens:
        _fail("interactive sidecar shells are disabled")
    host_key = config["METERMESH_SIDECAR_HOST_KEY"]
    work_dir = config["METERMESH_SIDECAR_WORK_DIR"]
    if tokens[:4] == ["python3", "-m", "remote_replica", "export"]:
        _check_export(tokens, host_key, work_dir, config)
    elif tokens[:3] == ["rm", "-rf", "--"]:
        _check_cleanup(tokens, host_key, work_dir)
    elif "--server" in tokens and "--sender" in tokens:
        _check_rsync(tokens, host_key, work_dir)
    else:
        _fail("sidecar command is not in the replica protocol")
    # sshd starts forced commands from the login user's home and does not
    # preserve the image's arbitrary environment. Pin the exporter module path
    # before replacing this process.
    os.environ["PYTHONPATH"] = "/app"
    os.execvp(tokens[0], tokens)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
