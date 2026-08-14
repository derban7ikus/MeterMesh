#!/usr/bin/env python3
"""Create a same-path Docker sidecar fixture with two Codex profiles."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def rollout(session_id: str, model: str, day: str, input_tokens: int, output_tokens: int) -> str:
    return "\n".join(
        [
            json.dumps({
                "timestamp": f"{day}T00:00:00.000Z",
                "type": "session_meta",
                "payload": {"type": "session_meta", "id": session_id, "model": model},
            }),
            json.dumps({
                "timestamp": f"{day}T00:00:05.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": input_tokens,
                            "cached_input_tokens": 0,
                            "output_tokens": output_tokens,
                            "reasoning_output_tokens": 0,
                            "total_tokens": input_tokens + output_tokens,
                        },
                        "total_token_usage": {
                            "input_tokens": input_tokens,
                            "cached_input_tokens": 0,
                            "output_tokens": output_tokens,
                            "reasoning_output_tokens": 0,
                            "total_tokens": input_tokens + output_tokens,
                        },
                    },
                    "rate_limits": None,
                },
            }),
        ]
    ) + "\n"


def build(home: Path) -> None:
    default = home / ".codex"
    work = home / ".codex-work"
    opencode = home / ".local" / "share" / "opencode"
    claude = home / ".claude"
    default_sessions = default / "sessions" / "2026" / "08"
    default_archive = default / "archived_sessions"
    work_sessions = work / "sessions" / "2026" / "08"
    for directory in (default_sessions, default_archive, work_sessions, opencode, claude / "projects"):
        directory.mkdir(parents=True, exist_ok=True)

    files = {
        default_sessions / "rollout-shared.jsonl": rollout(
            "same-session", "sidecar-default", "2026-08-01", 101, 11
        ),
        default_archive / "rollout-default-archive.jsonl": rollout(
            "default-archive", "sidecar-default", "2026-08-02", 102, 12
        ),
        work_sessions / "rollout-shared.jsonl": rollout(
            "same-session", "sidecar-work", "2026-08-01", 201, 21
        ),
    }
    for path, content in files.items():
        path.write_text(content, encoding="utf-8")

    state = default / "state_5.sqlite"
    with sqlite3.connect(state) as connection:
        connection.execute("create table threads (id text primary key, rollout_path text, model text)")
        connection.executemany(
            "insert into threads values (?, ?, ?)",
            [
                ("default-live", str(default_sessions / "rollout-shared.jsonl"), "sidecar-default"),
                ("default-archive", str(default_archive / "rollout-default-archive.jsonl"), "sidecar-default"),
                ("work-live", str(work_sessions / "rollout-shared.jsonl"), "sidecar-work"),
            ],
        )

    for path in (default, work, opencode, claude):
        path.chmod(0o700)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: make_sidecar_fixtures.py <home>")
    home = Path(sys.argv[1]).absolute()
    home.mkdir(parents=True, exist_ok=True)
    build(home)


if __name__ == "__main__":
    main()
