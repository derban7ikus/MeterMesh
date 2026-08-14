# Real-provider end-to-end tests

These tests exercise an actual previous build and the current build against
the machine's real Codex, Claude, and OpenCode data. They cover two upgrade
paths:

- Docker: build `main` (schema 11), start it with the real source directories
  mounted read-only, build the current image, recreate the container with the
  same named volume, and verify the schema-11-to-12 migration and retained
  usage.
- Native: perform clean `npm ci` and frontend builds for both contexts, start
  the previous and current Python servers against the same temporary Unibase,
  and verify the Vite frontend/API proxy after the upgrade.

Run both tests with:

```bash
tests/e2e/run-real.sh
```

Useful variants:

```bash
tests/e2e/run-real.sh --only docker
tests/e2e/run-real.sh --only native
tests/e2e/run-real.sh --previous-ref v2.2.2 --timeout 1200
```

The test requires Docker with Compose, Git, Node/npm, and these files:

```text
~/.codex/state_5.sqlite
~/.claude/projects/
~/.local/share/opencode/opencode.db
```

It never uses or overwrites `~/.metermesh`. Each test creates a temporary
Unibase and cleans it up. Provider trees are mounted read-only in Docker; the
native run may create an empty `add_stat/` directory while registering sources,
and removes that empty directory during cleanup. Existing provider database
changes are reported (the Codex process may legitimately update its live state
while the test runs).

The test is intentionally opt-in and is not included in the normal unit-test
discovery because importing real history can take several minutes and requires
Docker.
