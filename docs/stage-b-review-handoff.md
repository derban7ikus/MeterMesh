# Stage B review handoff

Reviewed 2026-08-14. This document is the starting point for the next fix
thread.

## Scope and status

- Branch: feat/multihost-stage-a
- Compared with main at merge-base 37718f2
- Review tool: Sol, using the gpt-5.6-sol review agent
- Scope: committed branch diff plus all current tracked and untracked Stage A/B
  worktree changes
- No files were changed, committed, or pushed during the review
- The worktree remains dirty with the Stage B implementation and tests

Sol reviewed the branch end to end. I independently reproduced the source-ID
collision, remote Codex binding, local OpenCode override, and queued-operation
epoch defects.

## Findings to fix

### F1 — Blocking: migration has no recovery backup

The schema 11 to 12 migration rebuilds and commits the live database in place,
then stamps version 12. It never creates or verifies the mandatory
pre-migration SQLite backup.

Locations:

- unibase.py:755-801, especially the commit at line 795
- docs/multihost-handoff.md:576-586, release gate R2

Impact: a latent migration or accounting defect has no supported rollback
path. This is a release blocker.

Fix direction:

1. Create a consistent backup before the 11 to 12 rebuild.
2. Verify the backup with SQLite integrity checks and refuse migration if the
   backup cannot be created or verified.
3. Document restoration and add a test that restores the pre-migration
   database.

### F2 — High: source IDs are not host-scoped

register_source first searches globally by source_id and prefers that row over
the host-scoped natural identity. The upsert then changes root_path and other
source metadata without changing the existing host_key.

Locations:

- unibase.py:1334-1347
- unibase.py:1365-1385
- schema identity: unibase.py:271-299

Reproduction:

    register source same-id on local
    register source same-id on remote-box
    resulting row: same-id, host_key=local, root_path=<remote root>

Impact: a remote source can overwrite the local source and subsequent event
writes can be attributed to the wrong host. This also breaks host-filtered
Settings and source-file ownership.

Fix direction: host-qualify persisted source IDs, or reject/rekey a source-ID
collision across hosts. Add a regression test registering identical live
source IDs on two hosts and assert two independent rows and host-authoritative
event writes.

### F3 — High: remote Codex imports use the local binding registry

import_codex_source does not pass source.host_key to the profile-binding
operations. The default arguments then read and write the local registry.
ensure_codex_subtree_fallbacks also inserts local-host rows unconditionally,
and codex_external_history_is_proven is called without the remote host.

Locations:

- codex_usage.py:361-376
- codex_usage.py:415-420
- codex_usage.py:522-523
- unibase.py:1404-1416
- unibase.py:1436-1461
- unibase.py:1826-1832
- unibase.py:2487-2512

Reproduction: importing a remote Codex source produced remote-host events,
but every subtree binding was stored under local and no remote binding existed.

Impact: bindings can cross-contaminate hosts, and a remote source with an
unavailable state inventory cannot retain its proven history through the
host-scoped registry.

Fix direction: validate source.host_key once and thread it through binding
correction, binding reads, fallback registration, and history-retention
checks. Add a test using the same subtree key independently on two hosts,
including missing/incomplete state retention.

### F4 — High: local provider override paths are applied to remote sources

import_registered_source passes the same codex_state_db to every live Codex
source and the same opencode_live_db to every live OpenCode source, regardless
of source.host_key.

Locations:

- dashboard_api.py:2265-2306
- dashboard_api.py:2282
- dashboard_api.py:2299

Reproduction: a remote OpenCode source with an empty remote root imported
records from the local opencode_live_db and attributed them to remote-box.

Impact: a remote host can be populated with local usage data. The same
problem applies to a local Codex state database passed to a remote Codex
source.

Fix direction: use host-keyed provider inputs, or apply the existing override
paths only when source.host_key is local. Add remote-source tests for Codex and
OpenCode that assert no local files are imported.

### F5 — High: queued Reset/Resync does not invalidate old host work

create_operation records a queued operation without advancing the lifecycle
epoch. Reset and Resync advance it only after their worker starts. A refresh
capturing the old epoch can therefore pass import_host_sources while Reset or
Resync is already queued.

Locations:

- unibase.py:2622-2634
- dashboard_api.py:2334-2337
- dashboard_api.py:2655
- dashboard_api.py:2695-2696
- dashboard_api.py:3594-3600
- dashboard_api.py:3620-3626

Reproduction: queue Reset, retain epoch 0, then call import_host_sources with
expected_lifecycle_epoch=0. It returned succeeded and invoked the importer
while the Reset operation was still queued.

Impact: stale refresh work can commit after a lifecycle decision has been
accepted.

Fix direction: advance the lifecycle epoch atomically when queueing Reset or
Resync and pass that epoch to the worker, or otherwise make queued lifecycle
operations invalidate refresh epochs before returning 202. Add a concurrency
regression test for both operations.

### F6 — Medium: B6 local-commit test does not test the real boundary

The local-before-blocked-remote test mocks import_host_sources itself and only
checks call order.

Location:

- tests/test_stage_b.py:245-278

Impact: the test would pass even if local writes were held in an outer
transaction until remote work finished. It does not prove that local data is
committed and queryable through an independent connection while remote work
is blocked.

Fix direction: run the real host boundary, write a local event, block the
remote importer with a barrier, and query the database from another
connection.

### F7 — Medium: legacy direct-read mode accepts host scope but ignores it

filters_from_query accepts a syntactically valid host when Unibase is absent,
but the legacy usage_payload branch calls load_usage without a host filter.
The frontend can preserve and display the URL-selected host even though the
returned data is unfiltered local data.

Locations:

- dashboard_api.py:3265-3297
- dashboard_api.py:3345-3363
- src/main.js:1879-1885

Fix direction: force host=all in legacy mode and expose that normalized value,
or implement host-aware filtering for the legacy data source. Add a
compatibility-path test.

### F8 — Low: normalized host scope is not written back to the URL

After the server normalizes an unknown or removed host to all, refresh updates
activeHost but does not call syncUrl. The address bar can retain a stale host
until a later UI action.

Locations:

- src/main.js:2466-2491
- src/main.js:2510

Fix direction: synchronize the URL after applying the response-normalized
host, and add a frontend behavioral test.

## Recommended fix order

1. F1: backup and recovery gate.
2. F2: host-scoped source identity.
3. F3 and F4: thread host identity through provider imports and inputs.
4. F5: invalidate queued lifecycle work.
5. F6: strengthen the host concurrency test.
6. F7 and F8: close legacy/frontend host-state gaps.

## Areas reviewed and found sound

Sol found no issues in the following areas:

- host-filtered Usage, charts, diagnostics, Requests, freshness, and cache
  keys
- source-authoritative host assignment for event writes
- path-scoped maintenance locks
- atomic per-host rollback and deterministic local-first ordering
- transactional schema rebuild and surrogate-ID preservation
- Codex profile correction invariants and pending external-file behavior
- output escaping, privacy filtering, and path/error sanitization

## Validation at review time

All existing checks passed before and during review:

- 203 Python tests
- 49 Node tests
- npm build
- npm smoke check
- git diff --check

The following release gates remain unchecked in
docs/multihost-handoff.md:576-597: R1 one release migration, R2 recovery,
R3 the full matrix with a real second read-only mount, R4 the optional Docker
profile, and R5 release documentation/version metadata.

## Next-thread instruction

Start by reading this document and the referenced lines. Implement the
findings in the recommended order, add regression tests alongside each fix,
then rerun the full validation matrix and update the release-gate checklist.
