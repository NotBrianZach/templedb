-- Migration 155: claim defeaters, authority-flip baseline, archive sweep log
--
-- From the epistemic integrity audit (reports/templedb/
-- what-templedb-knows-and-how-firmly-an-epistemic-integrity-au).
-- Three tables, each closing a case where the database could not tell a
-- fact from the absence of one.
--
-- No schema change is needed for the defeater itself: claim_evidence
-- already has `role CHECK (role IN ('supports','undercuts'))`. It had
-- simply never been written to -- 0 of 11,698 rows carried 'undercuts'
-- before claims_service.undercut_claim existed. What this migration adds
-- is the state the two new doctor behaviours need.

-- ── 1. Baseline for authority_claims_are_stable ─────────────────────
--
-- The check it replaces (symbol_refs_are_authority_disjoint) could not
-- fail: entities is UNIQUE(kind, external_ref), so its
-- `HAVING COUNT(DISTINCT source_authority) > 1` was unsatisfiable. The
-- real signal is a row in observations_archive whose
-- prior_source_authority differs -- one entity relabelled, not two rows.
--
-- A baseline rather than an absolute count, for the reason
-- file_states_have_recoverable_content learned the hard way: a check
-- that reports an already-understood problem forever becomes a
-- permanent red, and a permanent red is read as no signal at all.
CREATE TABLE IF NOT EXISTS acknowledged_authority_flips (
    archive_id   INTEGER PRIMARY KEY REFERENCES observations_archive(id)
                   ON DELETE CASCADE,
    -- Why this flip is tolerated. Required, because an acknowledgement
    -- with no reason is indistinguishable from someone silencing the
    -- check, which is the failure mode being fixed.
    note         TEXT NOT NULL,
    acknowledged_by TEXT,
    acknowledged_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The one flip that has ever happened, acknowledged so the check starts
-- green and reports only what is new. Machine is written by two
-- adapters: the fleet adapter tags it 'templedb', the nix-generation
-- adapter tags it 'nix', and they share one external_ref namespace. The
-- underlying collision is NOT fixed by this row -- it is recorded and
-- deferred, and the follow-up is to put source_authority in the ref
-- encoding for multi-writer kinds. Acknowledging a known flip is not
-- the same as asserting there is no problem.
INSERT OR IGNORE INTO acknowledged_authority_flips
    (archive_id, note, acknowledged_by)
SELECT id,
       'Known: Machine is written by both the fleet adapter (templedb) '
       || 'and the nix-generation adapter (nix) into one external_ref '
       || 'namespace. Recorded by the 2026-12-13 epistemic audit as the '
       || 'first and so far only observed instance of the collision '
       || 'ENTITY_GRAPH_DESIGN.md predicts. Deferred, not resolved.',
       'migration-155'
  FROM observations_archive
 WHERE entity_kind = 'Machine'
   AND entity_ref = 'zMothership2'
   AND prior_source_authority IS NOT source_authority;

-- ── 2. Accounting for observations_archive sweeps ───────────────────
--
-- graph observations-gc deleted by age with no record, so a gap in an
-- append-only history was indistinguishable from an absence of events.
-- entity_deletions already makes exactly this argument for entities.
CREATE TABLE IF NOT EXISTS archive_sweeps (
    id            INTEGER PRIMARY KEY,
    cutoff_days   INTEGER NOT NULL,
    rows_before   INTEGER NOT NULL,
    rows_removed  INTEGER NOT NULL,
    rows_after    INTEGER NOT NULL,
    swept_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── 3. Retire the ghost invariant ───────────────────────────────────
--
-- commit_hash_case_is_unambiguous was replaced by
-- commit_hash_is_canonical (see _check_commit_hash_is_canonical's
-- docstring), but its invariant_checks rows stayed. Consequences, both
-- live until now:
--
--   * `templedb summary` groups invariant_checks by check_name, so it
--     counted 52 invariants against 51 in code and rendered the retired
--     one's last status ('ok', 2026-10-06) as a passing invariant.
--   * the pane dates itself by the OLDEST per-check result -- a
--     deliberate choice so a single `--check X` run cannot make the
--     whole pane look current -- so the ghost pinned "stalest 67d ago"
--     on permanently. A staleness warning that never clears is
--     indistinguishable from no warning.
--
-- summary.py now derives its roster from EntityCommands.CHECK_NAMES and
-- renders an unknown name as `retired`, which handles every future
-- rename without a migration. These rows are still deleted: six rows of
-- history for a check that ran for one day in October are not worth the
-- ambiguity, and `doctor history --check` would otherwise keep offering
-- a name that no longer resolves.
DELETE FROM invariant_checks
 WHERE check_name = 'commit_hash_case_is_unambiguous';

-- Claims asserted by that check go too. They are scoped to real commits
-- and were true when written, but the warrant names a predicate that no
-- longer exists, so nothing can ever re-check them -- and a claim whose
-- warrant is unresolvable is exactly the 'unverifiable' outcome phase 2
-- exists to keep distinguishable from 'holds'. Better absent than
-- permanently green.
DELETE FROM claim_evidence
 WHERE claim_id IN (SELECT id FROM claims
                     WHERE statement = 'invariant commit_hash_case_is_unambiguous holds');
DELETE FROM claims
 WHERE statement = 'invariant commit_hash_case_is_unambiguous holds';
