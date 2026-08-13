# MeterMesh multi-host — handoff

**Status as of 2026-08-13:** design approved, §6 answered, Stage A in progress. `A1`–`A5` are committed on branch `feat/multihost-stage-a`. Base commit `37718f2`. **The task breakdown is §15; the next task is `A6`, and §17 holds its design and everything else a new session needs.**

| Commit | Task |
|---|---|
| `bcc7483` | handoff doc, §12 fixture, invariant harness |
| `3f6565b` | `A1` schema 12 layout and the Codex subtree registry |
| `3a8735a` | `A2` migrate schema 11 → 12, baseline only |
| `8425c89` | `A3`+`A4` carry the profile through the writer and the projection |
| `c3e4f82` | `A5` derive a Codex profile from the state inventory |

Suite: `PYTHONPATH=.:tests python3 -m unittest discover -s tests -p "test_*.py"` — 179 tests, green. `node --test tests/*.test.mjs` — 46 tests, green.

Tracking issue: <https://github.com/Greenleaf77/MeterMesh/issues/13>

We do not own this repo. We contribute by PR. The maintainer (`Greenleaf77`, repo owner) reviews in long, detailed comments and has run three review rounds on the proposal. All contracts below are agreed in that issue thread and should be treated as frozen unless renegotiated there.

---

## 1. What the feature is

Track AI usage from more than one machine in one MeterMesh dashboard, filterable by host, without putting credentials or an outbound network client in the MeterMesh API process.

The user-visible outcome has not changed across three review rounds. What grew is the prerequisite work.

## 2. Why the work is bigger than the feature

Review found a pre-existing local defect that has nothing to do with multi-host.

Codex `event_key` is `dedup_key`, which hashes **only** the usage tuple and `rate_limits`:

- `codex_usage.py:35` — `make_dedup_key(usage, rate_limits)`
- `codex_usage.py:312` — `event_key = item["dedup_key"]`

`stream_key` is `stable_id("codex", "stream", session_id)` (`codex_usage.py:154`) with no root dimension.

So two Codex profiles on **one** machine already collapse into one deduplication scope. A second profile is a real supported configuration: `_validated_state_rollout` (`codex_usage.py:157`) accepts any absolute path whose last `sessions`/`archived_sessions` component identifies a root, so `~/.codex-work/sessions` works today and the maintainer uses it.

Fixing that is now a prerequisite for adding hosts, and it is the majority of the risk in this work.

## 3. Frozen terminology

Two distinct concepts. Do not conflate them — conflating them caused an entire review round.

| Term | Meaning |
|---|---|
| `subtree_key` | Opaque file namespace for **one physical** `sessions` or `archived_sessions` directory. This already exists inside `external:<subtree_key>:<file_key>` (`codex_usage.py:244`). Existing bytes stay unchanged. |
| `profile_key` | The accounting / deduplication scope. Spans **both** `sessions` and `archived_sessions` of one Codex profile. New. `NOT NULL` everywhere. |

`profile_key` for Claude and OpenCode is a provider-specific deterministic sentinel. It is a `profile_key`, not a `root_key`.

## 4. Target identity model

```text
source          (host_key, provider, kind, relative_name)
stream          (host_key, profile_key, provider, stream_key)
event variant   (host_key, profile_key, provider, event_key, payload_hash)
canonical event (host_key, profile_key, provider, event_key)
active_events   carries host_key and profile_key
```

`source_files` and `event_occurrences` inherit the host through `sources` and carry no `host_key`.

Winner selection, dirty-key tracking, reconciliation and conflict detection all key on `(host_key, profile_key, provider, event_key)`.

**`event_key`, `stream_key` and existing source-file-key bytes are never re-hashed.** Identity widens by adding dimensions.

**`profile_key` must be `NOT NULL`.** SQLite treats every NULL in a UNIQUE index as distinct, so a nullable column would silently stop deduplicating Claude and OpenCode entirely.

Registry:

```text
codex_subtrees
  host_key       not null
  subtree_key    not null
  profile_key    not null
  binding_status not null           -- fallback_unresolved | proven
  binding_revision                  -- or successful_binding_epoch
  first_seen_at
  unique(host_key, subtree_key)     -- or composite PK
```

`binding_status` is required, not optional. A sentinel alone cannot tell a **proven** default-profile binding from a **compatibility fallback**, and rules 3 and 5 of §6 both key on that difference.

**Do not store `discovered_path`.** Paths from `state_5.sqlite` are used transiently to derive opaque mappings and are never persisted to Unibase.

## 5. Migration — schema 11 → 12

This is a relational transformation, not a column add. One schema 11 `event_variant` can already hold occurrences from two profiles (its uniqueness is `unique(provider, event_key, payload_hash)`), and one row cannot take two profile keys, so rows must **split**. Conversely `sessions` and `archived_sessions` of one profile must **merge** into one scope to preserve today's deduplication.

The transformation is now **two operations, not one** (§6, answered). The 11 → 12 migration itself only writes the baseline: every pre-existing Codex row gets the default-profile sentinel and `fallback_unresolved`, and the schema 11 projection stays exactly unchanged. The split/merge below is the **later proven correction**, which runs when a complete mapping exists — possibly on a much later refresh.

Once a complete, validated, unambiguous mapping exists, one transaction must:

1. Attribute every affected Codex occurrence to exactly one profile via source file → subtree mapping.
2. Split shared variants whose occurrences belong to different profiles.
3. Move or recreate occurrence relationships **without reparsing provider files**.
4. Split or merge canonical rows and logical streams by profile.
5. Rebuild the affected active projection.
6. Garbage-collect orphaned rows.
7. Run foreign-key and accounting invariant checks before commit.

If any relevant occurrence cannot be mapped unambiguously, **the entire correction is skipped**. No partial rebinding, no partial total change, no destructive reconciliation.

Preservation contract:

- unchanged one-to-one rows keep their surrogate IDs where feasible;
- when a row splits, one deterministic survivor keeps the existing ID; additional rows get new IDs;
- source IDs, source-file identities, stored key bytes and semantic provenance are preserved;
- unchanged accounting stays exactly equal;
- only fixtures with a demonstrated historical cross-profile collision may change totals or session counts.

Mapping rules:

- default globbed `file:…` entries → the configured/default Codex profile, deterministically;
- existing external subtree keys stay byte-for-byte unchanged;
- `sessions` and `archived_sessions` of one profile resolve to the same `profile_key`.

Profile-move continuity (user relocates `~/.codex-work`) is **out of scope**.

## 6. Profile binding lifecycle — ANSWERED 2026-08-13

Asked at <https://github.com/Greenleaf77/MeterMesh/issues/13#issuecomment-5280864711> with measured evidence from the built fixture (the default profile's live `sessions` rows hold `file:` keys while its `archived_sessions` rows hold an `external:` key with its own subtree; the fixture's three `external:` keys resolve to three distinct subtrees — `test_default_profile_spans_a_file_key_and_an_external_subtree` pins it). A per-subtree fallback would therefore split one profile and stop deduplication that works today.

Answered at <https://github.com/Greenleaf77/MeterMesh/issues/13#issuecomment-5281026500>. "Collapse unresolved legacy history by default, divide only on proof, and never collapse a proven mapping back" is **accepted**, with one boundary that reshapes the work:

> Collapse by default is the one-time schema 11 → 12 migration **baseline**, not a fallback that is reapplied on later refreshes.

The five frozen rules:

1. **Migration baseline.** Every pre-existing unresolved Codex row takes the configured/default-profile sentinel and `fallback_unresolved`. The schema 11 projection stays exactly unchanged.
2. **Proven correction.** When a complete, validated, unambiguous mapping attributes every affected occurrence, run the §5 split/merge as one transactional transformation, then mark the committed bindings `proven`.
3. **Monotonic proven bindings.** If `state_5.sqlite` later becomes missing, incomplete or ambiguous, keep the last proven bindings and the active projection unchanged. Never collapse proven profiles back to the default sentinel because discovery is momentarily unavailable.
4. **No partial correction.** If any relevant occurrence is unmapped or multiply mapped, abort the whole rebinding. No partial change to totals or sessions.
5. **New files are pending, not imported.** Default-globbed `file:…` rollouts map deterministically to the default profile. A newly seen external subtree or file with no proven profile mapping stays **pending**: it contributes no occurrence, stream, canonical row or active total until a complete mapping proves its profile. Mark the source stale with a sanitized diagnostic and do not mutate committed data.

Rule 5 is new behaviour, not a restatement. Today `import_codex_source` imports every external rollout that `_validated_state_rollout` accepts (`codex_usage.py:234-248`). Stage A must hold unproven ones back.

Rule 3 has a direct consequence for §10: the reindex publication epoch compare **must include `binding_revision`**. Full reindex copies main → staging → writes staging over main, so a proven binding committed to main after the staging copy would otherwise be destroyed — which is exactly the regression rule 3 forbids.

## 7. Delivery shape

The maintainer **rejected** two independently merged migrations. Approved shape:

```text
Stage A: local profile correctness + migration transformation
Stage B: host widening + host-aware read plane
Final gate: ONE complete schema 11 -> 12 migration and release
```

Stages A and B are internal review stages, stacked branches or commits. No supported build may stamp an intermediate profile-only layout as schema 12. Users must not cross 12 then 13 for this feature. Identity tables are rebuilt once.

Consequence to keep in mind: the riskiest code ships in one irreversible migration (the ladder only moves forward). The pre-migration database backup and documented recovery path are mandatory, not optional.

Later stages, unchanged from round 1:

- **PR 2** — transport-independent remote lifecycle: host registry API, owner-only connection config, immutable generation/manifest protocol, per-host refresh state machine, Disconnect / retained replica / Forget, native SSH+rsync adapter with fake-transport and failure tests.
- **PR 3** — Docker sidecar implementing the frozen generation/manifest protocol, optional Compose profile, per-host key generation and known-host enrollment.

## 8. Product decisions

- **UI stays one aggregated Codex view.** No profile selector in this work. Default and Codex-Work are separate internally, summed in the existing Codex presentation.
- **Historical cross-profile collisions are corrected automatically** once mapping is complete and validated; totals may increase only by the proven correction.
- **No new backup mechanism for additional profiles.** Every existing Codex backup discovered under the configured root's `add_stat` directory belongs to the **configured/default** profile. It does not inherit an unspecified profile from the multi-profile live source. Codex-Work has no supported backup source in this work.
- **Disconnect retains the last successful replica**, not only indexed history, so a disconnected host stays rebuildable.

## 9. Concurrency and locking

Pipelined local-first, agreed:

1. Local discovery and import start immediately and never wait for remote transport.
2. Remote sync and validation run concurrently across hosts (sidecar, per-host lockfile, bounded pool).
3. Each successfully published remote generation independently enters the serialized import funnel.
4. A remote timeout or failure cannot postpone the local commit or local generation increment.
5. Updated local totals stay queryable while a refresh-all is in progress.

Each host import is **one unit** under a maintenance lock keyed by the canonical Unibase path. The unit re-reads database / operation / host / source state, pins one immutable replica generation, imports all eligible sources in deterministic order (`local` first, then `host_key` ascending), rebuilds the host/profile-aware dirty projection, and commits or rolls back as one unit.

Reset, Resync, Full reindex and Forget advance a lifecycle epoch that invalidates stale queued host units. Disconnect at a host boundary skips that host while retaining its replica and history.

**Lock key must include the Unibase path.** Today `OPERATION_LOCKS.acquire("maintenance")` is a process-global literal at six sites, while connection locks are already path-scoped (`f"db:{self.path}"`, `unibase.py:448`). Sites: `dashboard_api.py:2183`, `:2231`, `:2521`; `unibase.py:690`, `:1354`, `:1375`. Note `staging.reset()` (`unibase.py:1354`) currently takes the global lock, so staging work blocks main operations; path scoping deliberately removes that coupling. The publication step keeps the **main** path's lock.

## 10. Full reindex publication — real existing defect

`reset_worker` copies main → staging, imports into staging, then writes staging wholesale over main:

- `dashboard_api.py:2519` — `source_conn.backup(destination)`

Anything committed to main after the staging copy was created is destroyed. Today that loses a settings edit; with hosts it would silently revert a Disconnect or Forget.

Agreed fix (the maintainer rejected selective re-apply as needing a full relational merge design):

1. Capture the main settings revision and lifecycle/registry epoch when staging starts.
2. Under the main-path publication lock, compare immediately before publication.
3. If either changed, discard or restart the staging attempt from a new snapshot.
4. Never selectively replay Disconnect, Forget, source or settings rows onto a stale projection.

The premise checks out: the settings write path already rejects writes during an active operation (`dashboard_api.py:3317`).

## 11. Codex replica manifest (PR 2/3 contract, frozen now)

`state_5.sqlite` is **never** transferred — its absolute paths only resolve on the source host. The helper reads it **on the source host** and emits replica-relative paths.

```json
{
  "host_key": "…",
  "generation_id": "…",
  "protocol_version": 1,
  "completed_at": "…",
  "providers": {
    "codex": {
      "roots": [
        {
          "root_key": "opaque-stable-root-id",
          "rollouts": [
            { "path": "sessions/2026/08/rollout-….jsonl", "size": 1234, "sha256": "…", "model": "gpt-5-codex" },
            { "path": "archived_sessions/rollout-….jsonl", "size": 987, "sha256": "…", "model": "gpt-5-codex" }
          ]
        }
      ]
    }
  }
}
```

Replica layout mirrors the namespace: `codex/roots/<root-key>/sessions/…` and `…/archived_sessions/…`.

Rules:

- MeterMesh indexes only files the manifest lists.
- A file present in the replica but absent from the manifest fails **the entire candidate generation**. It is never published, `current` stays on the previous generation, no import starts, no reconciliation runs.
- Paths must be relative, under `sessions/` or `archived_sessions/`, matching `rollout-*.jsonl`, with no `..`, no absolute prefix, and **no symlink in any component**.
- Hash and size are verified before publication and again before import.
- Manifest carries only path, size, hash, bounded allowlisted `model`. No absolute path, working directory, repo name or session title.
- Manifest model is preferred over rollout metadata; disagreement is a sanitized diagnostic and never changes root identity or publication state.
- Replica file keys are replica-relative and host-scoped. The `external:` form is **not** used for remote hosts.

Replica publication is atomic: sync into a hidden staging generation → validate → write manifest → publish / update `current` → index only a published generation → keep the previous successful generation until the new one indexes successfully.

OpenCode: create a standalone snapshot on the **source** host with `VACUUM INTO` or the SQLite backup API, then transfer that file. Copying `opencode.db` plus `-wal` and checkpointing the copy is **rejected** — the two files can be captured at different source moments.

## 12. Required test matrix

Schema 11 fixture must contain:

- configured/default Codex **and** a genuine additional Codex-Work profile;
- `sessions` and `archived_sessions` under one profile;
- identical relative rollout filenames across profiles;
- equal session IDs across profiles;
- one intentional cross-profile token/rate-limit collision;
- same-profile duplicate telemetry and default live/backup duplication.

Run the same fixture through: schema migration → normal incremental refresh → non-destructive Resync → Full reindex → reopen/restart → Docker with a real second same-path read-only Codex-Work mount.

Assert:

- Codex-Work stays indexed and aggregated into the existing Codex view;
- cross-profile events and sessions are independent;
- same-profile duplicates and default live/backups still deduplicate;
- incomplete or unavailable state retains the previous projection unchanged;
- no existing provider file is reparsed solely because of migration;
- accounting changes only by the exact demonstrated correction;
- both Docker profile mounts stay read-only;
- local import commits while a remote sync is blocked;
- Settings, Disconnect, Forget, Reset, Resync and Full reindex interleave only at host boundaries.

Use synchronization barriers/events for concurrency tests, never timing sleeps.

Six more focused tests, requested with the §6 answer:

1. Migration with **no** available mapping preserves schema 11 totals and sessions exactly.
2. A later complete mapping splits the intentional Codex / Codex-Work collision.
3. Later loss or ambiguity of `state_5.sqlite` retains the proven split across refresh, restart **and Full reindex**.
4. A newly seen unmapped external file stays pending — no occurrence, stream, canonical row or active total.
5. Rollback when any existing occurrence cannot be mapped.
6. Same-profile `sessions` / `archived_sessions` deduplication stays intact.

**Docker trap:** `docker-compose.yml` uses same-path binds with `create_host_path: false`. Adding a `${HOME}/.codex-work` mount to the **default** service breaks `docker compose up -d` for every user without that directory, violating the round-1 constraint that default Compose stays unchanged. Put it in an optional profile or a test-only override.

## 13. Key code locations

| What | Where |
|---|---|
| Schema version (currently 11) | `unibase.py:19` |
| Codex dedup key | `codex_usage.py:35`, `:312` |
| Codex stream key | `codex_usage.py:154` |
| Multi-root validation | `codex_usage.py:157` |
| External file key construction | `codex_usage.py:242`, `:244` |
| Codex default discovery (`sessions` only) | `codex_usage.py:117` |
| Dirty-key sets (widen to include profile) | `codex_usage.py:263`, `claude_usage.py:237`, `opencode_usage.py:278` |
| Active projection rebuild | `unibase.py:1207` |
| `reconcile_source_files` | `unibase.py:1152` |
| Operation locks | `unibase.py:383`, `:396` |
| One-active-operation index | `unibase.py:378` |
| Source registration (one live Codex source) | `unibase.py:1548` |
| Backup discovery (`add_stat`) | `unibase.py:1488`, `:1577` |
| Usage/chart WHERE builder | `dashboard_api.py:1140` |
| Requests clause builder | `dashboard_api.py:1879-1893` |
| Usage response cache | `dashboard_api.py:60`, `:3076` |
| Refresh loop + maintenance lock | `dashboard_api.py:2231` |
| Refresh scheduler / cooldown | `dashboard_api.py:2294-2397` |
| Reset/reindex staging publish | `dashboard_api.py:2477-2525` |
| Settings operation guard | `dashboard_api.py:3317` |
| Frontend scope state (pattern to copy) | `src/provider-state.js`, `src/main.js` |

Read plane is small: one WHERE builder, one Requests clause list, a tuple cache key, and a 10-line frontend state module. Adding host scope is mechanical. The risk is entirely in identity and migration.

## 14. Things we proposed that were rejected — do not re-propose

- "Rebinding is a registry update only" — **wrong**. `profile_key` is materialized in identity rows, so rows must split/merge.
- Global `root_key primary key` — **wrong**. Must be host-scoped, `unique(host_key, subtree_key)`.
- Persisting `discovered_path` in the registry — rejected on privacy grounds.
- PR 1a / PR 1b as two merged releases — rejected. Internal stages only, one schema 12 release.
- Selective re-apply of lifecycle state on reindex publication — rejected in favour of epoch compare-and-restart.
- Automatic profile-move continuity — out of scope.
- "Parsers and discovery stay unchanged" — withdrawn. Discovery changes for replicas, and all three parsers change for the widened dirty-key tuple.

## 15. Work breakdown

Done already:

1. ~~Post the §6 fallback question to issue #13~~ — answered 2026-08-13.
2. ~~Build the schema 11 fixture and the invariant harness~~ — see §16.

Everything below is the remaining work. Task IDs are stable; use them in commit subjects and in issue #13.

### 15.1 PR map

| PR | Contents | Ships |
|---|---|---|
| **PR 1** | Stage A (`A1`–`A10`) + Stage B (`B1`–`B6`) + release gate (`R1`–`R5`) | ONE schema 11 → 12 migration and one release |
| **PR 2** | Remote lifecycle (`P2-1`–`P2-6`) | No schema break; host transport out of the API process |
| **PR 3** | Docker sidecar (`P3-1`–`P3-3`) | Optional Compose profile |

Stage A and Stage B are **internal** stages of PR 1 — stacked commits, not two merges (§7, §14). No commit that a user can install may stamp an intermediate layout as schema 12.

### 15.2 One decision that shapes every Stage A task

**`A1` writes the complete schema 12 layout — `host_key` *and* `profile_key` — in the first commit.** Stage A then implements only profile semantics on it, and Stage B implements host semantics with no further table rebuild. `host_key` holds the constant `'local'` until `B1`.

This is our engineering choice, not a maintainer contract, and it exists to satisfy two of their constraints mechanically: "identity tables are rebuilt once" and "no intermediate profile-only layout stamped as 12". Splitting the layout across stages would mean rewriting the migration in the middle of the work.

### 15.3 Stage A — local profile correctness

**`A1` — schema 12 layout and registry**
Add `host_key` and `profile_key` (both `not null`) to `logical_streams`, `event_variants`, `canonical_events` and `active_events`, and `host_key` alone to `sources`. Widen their unique constraints per §4. Add the `codex_subtrees` registry of §4. Add the sentinel constants: default Codex profile, Claude, OpenCode.
*Decided while writing `A1`:* `sources` takes **no** `profile_key`. §4 gives a source the identity `(host_key, provider, kind, relative_name)`, and one live Codex source legitimately carries files from more than one profile, so a `not null` `profile_key` there could only hold a value that is wrong for part of its own content. Profile attribution lives on the event and stream rows, which is where §4 puts it.
*Trap:* a `unique(...)` table constraint builds an implicit index that SQLite **cannot** drop, so `sources`, `logical_streams`, `event_variants` and `canonical_events` need a full table rebuild — create, insert-select with explicit surrogate IDs, drop, rename. `active_events` has no such constraint, so `alter table ... add column` is enough there. `event_occurrences` and `source_files` gain nothing; they inherit through their parents (§4).
*Files:* `unibase.py` (`MIGRATION_1`, `SCHEMA_VERSION`).

**`A2` — migration 11 → 12, baseline only**
The §6 rule 1 baseline and nothing else: every pre-existing Codex row takes the default-profile sentinel with `binding_status = fallback_unresolved`; Claude and OpenCode rows take their sentinels. Surrogate IDs are preserved exactly. No provider file is reparsed.
*Trap:* connections open with `pragma foreign_keys = on` (`unibase.py:168`), and that pragma is a no-op inside a transaction. The rebuild needs `foreign_keys = off` → `begin` → rebuild → `pragma foreign_key_check` → `commit` → `foreign_keys = on`.
*Gate:* §12 test 1. `differences(before, after)` from §16 must return `[]`. This is the safest first commit in the whole project: it must move no number.
*Decided while writing `A2`:* `active_events` is rebuilt like the other four, not altered. `alter table ... add column` needs a `not null` default, and the only honest default would be one provider's sentinel written onto every provider's rows. Rebuilding costs four index recreations and makes a migrated database byte-identical in layout to a fresh one, which `test_migration_11_to_12.py` asserts.
*Also decided:* the `before` state is built by the schema 11 code itself, extracted from the base commit with `git show` and run in a subprocess (`tests/schema11.py`). Once `SCHEMA_VERSION` is 12 the working tree can no longer write schema 11, and a hand-written schema 11 database would only prove that the migration matches our idea of schema 11.

**`A3` — writer path carries the profile**
Widen the dirty-key tuple and every write that keys on `(provider, event_key)`: `add_event`, `add_events`, `replace_source_file_events`, winner selection inputs, conflict detection. All three parsers pass a `profile_key` (`codex_usage.py:263`, `claude_usage.py:237`, `opencode_usage.py:278`).
*Gate:* the whole existing suite stays green, and the harness still reports no change for the fixture.

**`A4` — read path and projection carry the profile**
`rebuild_active_events` (`unibase.py:1207`) and `reconcile_source_files` (`unibase.py:1152`) key on `(host_key, profile_key, provider, event_key)`.
*Gate:* §12 test 6 — same-profile `sessions`/`archived_sessions` deduplication stays intact.
*Decided while writing `A3`+`A4`:* they are **one commit**. `A3`'s gate is a green suite, and the suite cannot be green while the writer names a profile the projection ignores. One helper, `event_identity()`, produces the tuple, and `EVENT_IDENTITY_COLUMNS` builds the SQL for it, so no query can key on part of the tuple by accident.
*Also decided:* `profile_key` is **required** in the event dict, not defaulted per provider. A Codex event that quietly took the default profile because a caller forgot to name one would merge two profiles again. `host_key` still defaults to `'local'` until `B1`. The cost is that every synthetic event in the suite names a profile; that churn is the widened contract, visible.
*Also decided:* the fixture gained one payload. The default profile now repeats a payload across its live `sessions` **and** its `archived_sessions`, because §12 test 6 had no data to stand on otherwise, and that pair is exactly what `A6` must not split. It moves no measured baseline in §16.
*Extra gate now in place:* a fresh schema 12 import of the fixture reproduces the schema 11 import exactly — same identity rows, stored key bytes, totals, and surrogate-ID sums in the Requests snapshot token (`tests/test_profile_identity.py`). That is a stronger statement than the migration test, and it is what proves identity widened rather than changed.

**`A5` — subtree → profile derivation**
Derive the opaque `subtree_key` → `profile_key` mapping from a complete `state_5.sqlite` inventory, transiently. Default-globbed `file:…` rollouts bind to the default profile deterministically. `sessions` and `archived_sessions` of one profile resolve to one `profile_key`. **Persist no path** (§4).
*Files:* `codex_usage.py` around `_state_rollouts` / `_validated_state_rollout`.
*Shipped as:* `codex_usage.subtree_key(sessions_root)`, `codex_usage.profile_key_for(sessions_root, default_root)`, `codex_usage.state_profile_map(state_path, default_root) -> (dict[subtree_key, profile_key], complete)`, plus `Unibase.codex_subtree_bindings()` and `Unibase.binding_revision()`.
*Decided while writing `A5`:* a derived `profile_key` is `stable_id("codex", "profile", <profile home>)` — the profile home is `sessions_root.parent`, which is why both directories of one profile resolve to one key. It is a digest, the same shape as the `subtree_key` bytes that already ship, so no path is stored.
*Also decided:* the mapping is a **candidate only**. What a subtree is accounted to is what `codex_subtrees` says; only `A6` may change that. Letting an ordinary import attribute occurrences straight from a fresh inventory would be the partial rebinding §6 rule 4 forbids.
*Also decided:* there is no ambiguity to detect inside the derivation. Both keys come from the *resolved* directory, so two inventory rows reaching one directory by different names agree by construction. Ambiguity is a property of registry-versus-candidate disagreement, and it belongs to `A6`.

**`A6` — proven correction transaction** — **NEXT. Design in §17, nothing written yet.**
The §5 steps 1–7 as one transaction, then mark the bindings `proven` and advance `binding_revision`. Abort the whole rebinding if any relevant occurrence is unmapped or multiply mapped (§6 rule 4).
*Gate:* §12 tests 2 and 5. The fixture's collision must become two canonical events and two streams, and every other number must stay equal.

**`A7` — pending unmapped files** (§6 rule 5, new behaviour)
A newly seen external subtree or file with no proven mapping contributes no occurrence, stream, canonical row or active total. Mark the source stale with a sanitized diagnostic. Do not mutate committed data. Today `import_codex_source` imports every rollout `_validated_state_rollout` accepts (`codex_usage.py:234-248`).
*Gate:* §12 test 4.

**`A8` — monotonic proven bindings** (§6 rule 3)
A later missing, incomplete or ambiguous `state_5.sqlite` never collapses a proven binding back to the sentinel.
*Gate:* §12 test 3, across refresh and restart.

**`A9` — reindex publication epoch** (§10, and §6 rule 3)
Capture the settings revision **and `binding_revision`** when staging starts; compare under the main-path publication lock immediately before `source_conn.backup(destination)` (`dashboard_api.py:2519`); discard or restart on any change. Never selectively replay rows.
*Gate:* the Full reindex half of §12 test 3.

**`A10` — Stage A test matrix**
Extend `tests/multihost_fixture.py` with a before/after migration harness, and add §12 tests 1–6 as real tests. Run the fixture through migration → incremental refresh → non-destructive Resync → Full reindex → reopen.

### 15.4 Stage B — host widening and read plane

**`B1` — host registry and `local` bootstrap.** Host table, reserved `local` key, opaque immutable keys with editable display names. `host_key` stops being a constant.
**`B2` — path-scoped operation locks.** Replace the six `OPERATION_LOCKS.acquire("maintenance")` literals with a key that includes the Unibase path (§9): `dashboard_api.py:2183`, `:2231`, `:2521`; `unibase.py:690`, `:1354`, `:1375`. Publication keeps the **main** path's lock.
**`B3` — per-host import unit.** One unit per host under the maintenance lock, deterministic order (`local` first, then `host_key` ascending), commit or roll back as one unit, lifecycle epoch invalidates stale queued units (§9).
**`B4` — read plane host scope.** The usage/chart WHERE builder (`dashboard_api.py:1140`), the Requests clause list (`:1879-1893`), the usage cache key tuple (`:60`, `:3076`), and the API filter parameter.
**`B5` — frontend host scope.** Copy the `src/provider-state.js` + `src/main.js` pattern. The Codex view stays one aggregated view — **no profile selector** (§8).
**`B6` — Stage B tests.** Host filtering, `all`-equals-sum, cache key separation, and local import committing while a remote sync is blocked.

### 15.5 Release gate for PR 1

**`R1`** Squash Stage A and Stage B into one 11 → 12 migration. Verify no intermediate commit stamps 12 with a partial layout.
**`R2`** Pre-migration database backup and a documented recovery path. Mandatory, not optional (§7) — the ladder only moves forward.
**`R3`** Full §12 matrix, including Docker with a real second same-path read-only Codex-Work mount.
**`R4`** Docker: the Codex-Work mount goes in an **optional profile or a test-only override**. Never in the default service — `create_host_path: false` would break `docker compose up -d` for every user without that directory (§12 trap).
**`R5`** CHANGELOG, README and version metadata.

### 15.6 PR 2 — remote lifecycle

**`P2-1`** Host registry API and owner-only connection config. No credential in the API process.
**`P2-2`** The immutable generation/manifest protocol of §11: validator, atomic publication, `current` pointer, previous generation retained until the new one indexes.
**`P2-3`** Per-host refresh state machine, bounded pool, serialized import funnel (§9 items 2–5).
**`P2-4`** Disconnect / retained replica / Forget. Disconnect keeps the last successful replica (§8).
**`P2-5`** Native SSH + rsync adapter, with a fake transport and failure tests.
**`P2-6`** OpenCode source-host snapshot with `VACUUM INTO`. Copying `opencode.db` plus `-wal` is rejected (§11).

### 15.7 PR 3 — Docker sidecar

**`P3-1`** Sidecar image implementing the frozen protocol.
**`P3-2`** Optional Compose profile, per-host key generation, known-host enrollment.
**`P3-3`** Docker tests, both profile mounts read-only.

### 15.8 Order and parallelism

`A1` → `A2` is the critical path and must land first; nothing else can be validated until the baseline provably moves no number. `A3` and `A4` follow together — they landed as one commit, for the reason recorded under `A4`. `A5` → `A6` → `A7` → `A8` are sequential because each consumes the previous one's state. `A9` depends only on `A8`'s `binding_revision` column, so it can be written in parallel; the column exists already (`app_settings.binding_revision`, plus a per-row stamp on `codex_subtrees`), so `A9` is unblocked today. `A10` grows with every task and is not a separate final step.

In Stage B, `B2` is independent of everything and can be done at any time. `B4` and `B5` are mechanical and parallel once `B1` lands.

## 16. What is built

`tests/multihost_fixture.py`

- `build_fixture(root)` writes real provider files and imports them with the loaded product code. It returns a `Fixture` with every path. `state_5.sqlite` holds host-absolute paths, so it is generated at test time and nothing binary is committed. The module is loaded on both sides of the migration, so nothing in it — `snapshot()` above all — may mention a column that schema 11 does not have.
- Fixture content covers the §12 matrix: default Codex profile and Codex-Work; `sessions` and `archived_sessions` under one profile; the same relative rollout path in both profiles; the same session ID in both profiles; one intentional cross-profile token/rate-limit collision (`COLLISION_USAGE`); same-profile duplicate telemetry; a default `add_stat` legacy backup for live/backup duplication; plus Claude (with a repeated event UUID) and OpenCode.
- `snapshot(unibase_path)` captures the §5 preservation contract — identity counts, stored source-file key bytes, canonical event keys, logical streams, occurrences per canonical event, sessions per provider, the full usage payload for all four provider scopes, and the Requests payload with its snapshot token (which encodes surrogate-ID sums, so an ID that moves is detected).
- `differences(before, after)` returns dotted paths, so a failure names the field that moved.
- `pinned_pricing()` pins pricing to the fallback table, so cost is deterministic and no test makes a network call.

`tests/schema11.py`

- `build_schema_11_fixture(root)` extracts the five product modules at base commit `37718f2` with `git show`, copies `multihost_fixture.py` in beside them, and runs the build in a subprocess whose `sys.path` starts at that directory. It returns the fixture paths and the `before` snapshot, both measured by the schema 11 code. Tests skip with `PinnedCodeUnavailable` when git cannot reach the base commit.

`tests/test_multihost_fixture.py` — 11 tests. Some assert the §2 **defect** on purpose and say so in a comment; those are the assertions Stage A inverts.

`tests/test_migration_11_to_12.py` — the `A2` gate: no number moves, every surrogate ID survives, every row takes the local host and its default profile, every existing subtree registers as `fallback_unresolved`, the registry stores no path, and the migrated layout equals a fresh schema 12 layout. One test deletes every provider file before migrating, which is how §12's "no provider file is reparsed" is proven rather than asserted.

`tests/test_profile_identity.py` — the `A3`+`A4` gate: a fresh schema 12 import equals the schema 11 import field for field, every written row carries a host and a profile, and §12 test 6 (one profile spanning `sessions` and `archived_sessions` stays one canonical event, keyed by `same_profile_event_key()`).

`tests/test_codex_profile_binding.py` — the `A5` gate: both directories of one profile resolve to one profile, the configured root is the default sentinel, the two fixture profiles are distinct, no derived key carries a path, a missing / unreadable / partly unusable inventory is reported incomplete, a symlinked profile home is not a second profile, and the registry readers report what the migration seeded.

Measured schema 11 behaviour of the fixture (the pre-migration baseline):

| Fact | Value |
|---|---|
| Codex active events | 5 — one fewer than the 6 distinct payloads, because the cross-profile pair collapses |
| Canonical rows for the collision key | 1, with 3 occurrences: default profile, Codex-Work, default backup |
| Streams for the shared session ID | 1, spanning both profiles |
| `external:` subtrees | 3 — default `archived_sessions`, Codex-Work `sessions`, Codex-Work `archived_sessions` |
| Claude / OpenCode active events | 2 / 1, deduplicated |
| Occurrences of `same_profile_event_key()` | 4 — two default live rollouts, the default `archived_sessions`, and the default backup. One canonical event, and it must stay one |

Stage A must turn the first three rows into two canonical events, two streams and an unchanged count for every other row.

## 17. Where `A6` stands

Nothing is written. This is the design worked out before the session stopped, plus the two things it uncovered that change other tasks.

### 17.1 Shape

The correction is not part of the file scan. It is a relational transformation over data already indexed, and it must run **before** the scan of a live Codex source, so the scan sees final bindings. Put it in `codex_usage.py` next to `state_profile_map()` and call it from `import_codex_source()` for live sources.

```text
candidate, complete = state_profile_map(state_path, root)
if not complete:            -> do nothing at all (rule 3: keep proven bindings, keep the projection)
bindings = unibase.codex_subtree_bindings()
target profile of a source file:
    file:…                  -> CODEX_DEFAULT_PROFILE_KEY          (§5, deterministic)
    external:<subtree>:…    -> candidate[subtree]                 (absent -> unmapped -> abort everything)
    no source file at all   -> unmapped -> abort everything
```

Then one transaction: split variants whose occurrences no longer agree on a profile, move the occurrences, split or merge the canonical rows, rebuild only the affected projection, garbage-collect, `pragma foreign_key_check`, commit, mark those subtrees `proven`, advance `binding_revision` in `app_settings`.

### 17.2 Survivor rule

§5 wants one deterministic survivor per split. Use: **if the row's current `profile_key` is among the target profiles, that row keeps its surrogate ID**; otherwise the lexicographically smallest target profile keeps it. Additional profiles get new rows. After the migration baseline everything is on the default sentinel, so this keeps every default-profile ID exactly where it was and gives Codex-Work new IDs — which is the outcome §5's preservation contract asks for.

`event_occurrences` has the primary key `(event_variant_id, source_id, source_file_id)`, so moving an occurrence is `insert or ignore` into the new variant then `delete` from the old one, never an `update` that could collide.

### 17.3 Ambiguity is registry-versus-candidate

`A5` established that the derivation itself cannot be ambiguous. The abort conditions for `A6` are therefore:

- a stored `external:` subtree the candidate mapping does not name — **unmapped**;
- a Codex occurrence with no source file — **unmapped**;
- a subtree the registry already marks `proven` under a different profile than the candidate — **ambiguous** (§6 rule 3 and §5's "profile-move continuity is out of scope" meet here; keep the proven binding, abort the correction).

### 17.4 Uncovered: the read plane counts sessions across profiles

`dashboard_api.py:1597` and `:1604` build sessions as `(provider, stream_key)`. The two profiles in the fixture share a session ID on purpose, so after the split the events divide but the session count does **not** — the dashboard would still report one session where §12 requires "cross-profile events and sessions are independent".

Session identity in the read plane has to become `(host_key, profile_key, provider, stream_key)`: `_usage_session_rows` (`dashboard_api.py:1251`) must select both columns, and the four session sets around `:1590` must key on them. Do it as part of `A6`, because `A6`'s gate is the sessions half of §12 test 2.

Consequence for the gate: `snapshot()['usage']` **will** move — Codex sessions go from 4 to 5 — and that is the exact demonstrated correction §5 allows. The `A6` test must assert the shape of the change, not `differences(...) == []`.

### 17.5 `logical_streams` holds no rows

Nothing in the product writes `logical_streams` or `record_variants`; they exist in the schema and are empty. §5 step 4 says "split or merge canonical rows and logical streams by profile", and for the split that is a no-op. Do not write speculative code for it. "Two streams for the shared session ID" means two `(profile_key, stream_key)` pairs in `active_events`, which follows from splitting the events plus §17.4.
