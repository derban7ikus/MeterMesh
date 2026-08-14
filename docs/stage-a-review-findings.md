# Stage A review findings — resolved

Reviewed 2026-08-13. Scope: all committed changes on `feat/multihost-stage-a` (`git diff main...HEAD`, commits `bcc7483..a76220b`) plus the uncommitted working-tree changes and the untracked `tests/test_stage_a.py`. Two independent axes: **Standards** (repo conventions + Fowler smell baseline) and **Spec** (`docs/multihost-handoff.md`, Stage A tasks A1–A10 and the sections they reference).

Headline: the branch contains **all of A1–A10**, not just the A1–A6 it nominally claims, plus Stage B task B2. Nothing Stage-A-required is missing. The actionable findings below were fixed in the working tree and the spec/documentation decisions were recorded.

## Standards axis

The repo documents no coding standards beyond the handoff's Global Constraints; README has no conventions. Findings 2–7 are Fowler-baseline judgement calls, not hard violations.

### S1. Global Constraints — compliant
No discovered absolute paths are persisted (`test_stage_a.py` asserts `assertNotIn(str(self.root), source["error"])`); errors are sanitized. The §15 tracker boxes were flipped to `[X]` after the focused gates and full suite passed.

### S2. Duplicated Code — invariant witness in `apply_codex_profile_bindings` (unibase.py ~1615–1725)
`invariant_before` and `invariant_after` are two byte-identical ~30-line dict-of-query blocks (`source_files` / `occurrence_provenance` / `non_codex`). Drift between the copies would silently weaken the A6 invariant proof.
**Resolution:** extracted `_codex_invariant_witness(conn)` and call it before and after the correction.

### S3. Duplicated Code — external-rollout scan in `import_codex_source` (codex_usage.py)
The loop shape `_validated_state_rollout` → `is_file()` → `subtree_key(sessions_root)` runs twice back-to-back — once building `external_subtrees`, once building `external_inventory`. The pending-error message ("Codex profile mapping pending for {n} external rollout(s); retained committed data") is also built in two branches.
**Resolution:** one validation pass now produces external rollout records and subtree keys; admission uses those records after binding lookup. `_codex_mapping_error()` owns the pending/incomplete diagnostic.

### S4. Duplicated Code — subtree-key SQL fragment (unibase.py)
`substr(relative_path, 10, instr(substr(relative_path, 10), ':') - 1)` recurs in four SQL strings (`_MIGRATION_12_SEED_SUBTREES`, `ensure_codex_subtree_fallbacks`, `codex_external_history_is_proven`, the `reset` preserve branch). The magic offset 10 is explained only at the migration site.
**Resolution:** `CODEX_SUBTREE_KEY_SQL` and its validity predicate centralize the one-based `external:` offset and are used by migration, fallback registration, history retention, and reset.

### S5. Primitive Obsession — binding-status strings
`"unmapped"` / `"ambiguous"` / `"already_proven"` / `"proven"` flow as bare strings through `_codex_correction_context`, `_plan_codex_profile_rebinding`, `apply_codex_profile_bindings`, and `codex_usage.py`'s `binding_result.get("status") in {"unmapped", "ambiguous"}`. Constants already exist for the DB column (`BINDING_PROVEN` style); the result statuses deserve the same.

**Resolution:** `CODEX_BINDING_RESULT_*` constants now cover the result statuses, including the Codex importer’s unmapped/ambiguous checks.

### S6. Data Clumps — identity tuple (mild)
`(host_key, profile_key, provider)` travels positionally through `source_event_keys`, `reconcile_source_event_keys`, `replace_source_event_updates`, alongside the 4-tuple from `event_identity()`. `EVENT_IDENTITY_COLUMNS` mitigates on the SQL side, and tuples are the repo idiom — low priority.

**Resolution:** the four-dimensional identity is now an `EventIdentity` named tuple and the three-field provider scope is an `EventScope` named tuple. Both remain tuple-compatible for SQLite and set operations, while the fields are named at the writer/projection boundaries.

### S7. Duplicated Code — early-return stats dict in `import_codex_source`
The 14-key result dict is written twice (pending-hold branch and normal return).
**Fix:** shared builder so the two shapes cannot diverge.
**Resolution:** `_codex_import_result()` is the single result-shape builder. The stricter no-scan early return was removed as part of the per-file pending fix.

No Middle Man, Refused Bequest, notable Feature Envy, or Speculative Generality (the `host_key` defaults are explicitly Stage B per §15.4 — the documented plan overrides the smell).

## Spec axis

### P1. Tracker scope vs stated scope — all ten Stage A tasks are done
The working-tree doc marks A1–A10 `[X]` ("Stage A complete"), though the branch nominally claimed A1–A6. Verified all ten exist and none is half-implemented: A1/A2 (`_MIGRATION_12_TABLES`, `_migrate_11_to_12`), A3/A4 (`event_identity`, `EVENT_IDENTITY_COLUMNS`), A5 (`state_profile_map`), A6 (`apply_codex_profile_bindings`), A7/A8 (pending path in `import_codex_source`, `reset(preserve_proven_codex=True)`), A9 (`_reindex_publication_epoch`), A10 (`tests/test_stage_a.py`). No Stage-A requirement is missing.

### P2. A9 implements only the weaker option of §10 item 3
Spec: "discard **or restart** the staging attempt from a new snapshot." The code only discards — it raises "Staging snapshot is stale; retry Full reindex" — and the doc's A9 text was rewritten to match. Acceptable, but it is the weaker of the two allowed behaviours.

### P3. A7 is stricter than §6 rule 5 — worst spec finding
Spec scopes "pending" to *the unmapped file*: "Default-globbed `file:…` rollouts map deterministically to the default profile. A newly seen external subtree or file with no proven profile mapping stays pending." Instead `codex_usage.py`:
1. holds back **all** proven external files when any single one is pending ("Do not import a subset of external files when another one is pending"), and
2. early-returns without rescanning default `file:` rollouts at all while inventory is incomplete (comment admits it is "deliberately stricter").

Consequence: new default-profile usage stops appearing while any external mapping is pending, which rubs against the acceptance criterion that local imports "remain usable."
**Resolution:** narrowed pending to the individual external rollout/subtree. Deterministic default `file:` imports continue during an incomplete inventory, and already-proven external bindings remain admissible; only unmapped or ambiguous external candidates are held pending. The handoff A7 text now records this behavior.

### P4. Scope creep — Stage B task B2 is effectively implemented but tracked `[ ]`
B2: "Replace the six `OPERATION_LOCKS.acquire(\"maintenance\")` literals with path-scoped keys." Zero literals remain; `maintenance_lock_key()` now guards ~10 sites, including ones B2 never named: `update_settings` (was `"settings"` lock), `seed_legacy_preference` and `register_source` (previously unlocked), `set_source_enabled` (was per-source `source:{id}` — now serializes against maintenance), `source_transaction`, `rebuild_active_events`. Partly forced by A9's epoch-compare, but §15.4's unchecked B2 entry no longer describes the code.
**Resolution:** checked B2 and documented the extra path-scoped lock sites. The broader coverage is required so settings, source registry, source transactions, operation state, and projection writes cannot race staging publication.

### P5. Minor additive behaviour
`pending_external_files` added to the import result dict; the A6 invariant-witness snapshot (justifiable under §5 step 7 "run foreign-key and accounting invariant checks before commit").

**Resolution:** retained and documented. The result field is additive and stable across all Codex import paths; the invariant witness is now a named helper.

## Summary

| Axis | Findings | Resolution |
|---|---:|---|
| Standards | 7 (0 hard violations) | All seven resolved; the full suite is the S1 gate. |
| Spec | 5 (nothing missing) | P2 accepted as the spec-permitted discard path; P3/P4 resolved in code and docs. |

No open review decisions remain.
