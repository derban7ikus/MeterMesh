"""Build a schema 11 database with the schema 11 code, straight from git.

The migration must be measured against bytes the *shipped* importer wrote, not
against what the current importer would write. Once `SCHEMA_VERSION` moves to
12, the working tree can no longer produce a schema 11 database, so the fixture
is built in a subprocess whose `sys.path` holds the provider modules as they
were at the base commit of this work.

`tests/multihost_fixture.py` is copied in beside them, because it is the same
harness on both sides of the migration. Everything it uses of the product
modules is public and unchanged since the base commit; `snapshot()` in
particular must stay readable at schema 11 forever, or the before/after
comparison stops meaning anything.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_ROOT = REPO_ROOT / "tests"

# The base commit of the multi-host work: the last state in which the shipped
# code writes schema 11. docs/multihost-handoff.md names it.
SCHEMA_11_REF = "37718f2"

PINNED_MODULES = (
    "unibase.py",
    "codex_usage.py",
    "claude_usage.py",
    "opencode_usage.py",
    "dashboard_api.py",
)

_DRIVER = '''
import json
import sys
from pathlib import Path

import multihost_fixture as fixture_module
import unibase

root = Path(sys.argv[1])
if unibase.SCHEMA_VERSION != 11:
    raise SystemExit(f"pinned code is schema {unibase.SCHEMA_VERSION}, expected 11")
fixture = fixture_module.build_fixture(root)
Path(sys.argv[2]).write_text(json.dumps({
    "fixture": {name: str(value) for name, value in vars(fixture).items()},
    "snapshot": fixture_module.snapshot(fixture.unibase_path),
}), encoding="utf-8")
'''

_pinned_root: Path | None = None


class PinnedCodeUnavailable(RuntimeError):
    """The schema 11 code cannot be recovered, so the comparison cannot run."""


def pinned_root() -> Path:
    """A directory holding the schema 11 modules and the fixture harness."""
    global _pinned_root
    if _pinned_root is not None:
        return _pinned_root
    target = Path(tempfile.mkdtemp(prefix="metermesh-schema11-"))
    atexit.register(shutil.rmtree, target, True)
    for name in PINNED_MODULES:
        try:
            content = subprocess.run(
                ["git", "show", f"{SCHEMA_11_REF}:{name}"],
                cwd=REPO_ROOT, capture_output=True, check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PinnedCodeUnavailable(f"Cannot read {name} at {SCHEMA_11_REF}") from exc
        (target / name).write_bytes(content)
    shutil.copy(TESTS_ROOT / "multihost_fixture.py", target / "multihost_fixture.py")
    (target / "build_fixture.py").write_text(_DRIVER, encoding="utf-8")
    _pinned_root = target
    return target


def build_schema_11_fixture(root: Path) -> tuple[dict, dict]:
    """Build the fixture under `root`. Returns its paths and its snapshot.

    The snapshot is taken by the schema 11 code, on the schema 11 database. It
    is the `before` side of the §5 preservation contract.
    """
    pinned = pinned_root()
    result_path = Path(root) / "schema11-build.json"
    environment = dict(os.environ)
    # sys.path[0] is the driver's own directory, so the pinned modules shadow
    # the working tree. Nothing else may put the repository root in front.
    environment.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, str(pinned / "build_fixture.py"), str(root), str(result_path)],
        cwd=pinned, env=environment, capture_output=True, text=True,
    )
    if completed.returncode != 0:
        raise PinnedCodeUnavailable(
            f"Schema 11 fixture build failed:\n{completed.stdout[-2000:]}\n{completed.stderr[-2000:]}"
        )
    built = json.loads(result_path.read_text(encoding="utf-8"))
    return built["fixture"], built["snapshot"]
