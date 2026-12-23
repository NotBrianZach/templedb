-- Migration 165: scope becomes part of claim identity.
--
-- CLAIMS_CALCULUS.md defines a claim's scope as
--
--     σ(c) = ⟨project, commit, host, inputs⟩
--
-- and migration 116 keyed the table on three quarters of it:
--
--     UNIQUE(project_id, commit_id, statement)
--
-- `host_name` and `inputs_json` are stored but carry no identity, and
-- `claims_service.assert_claim`'s ON CONFLICT clause then *overwrote*
-- both. So two assertions of the same statement at the same revision,
-- made on different machines with different inputs, do not produce two
-- claims with two scopes. They produce ONE claim whose host and inputs
-- are whoever wrote last, carrying the union of both machines' evidence
-- — a claim that says "this holds on host B" while resting in part on
-- an observation only ever made on host A. That is precisely the
-- unearned scope the whole design exists to prevent, sitting in the
-- primary key.
--
-- ── What this is NOT ─────────────────────────────────────────────────
--
-- It is not a live data corruption. Measured before writing this:
-- host_name and inputs_json are NULL on all 2,899 claims, and
-- unmaintained_columns_baseline rows 68 and 69 already accept them as
-- all_null with the reason "every caller omits it". The only producer
-- that supplies a scope — ast_build_service.py:215, which passes
-- host_name and inputs — has never successfully written a claim: the
-- live mix is 2,897 doctor + 2 test_runner. So no two scopes have ever
-- collapsed, because no claim has ever had a scope to collapse.
--
-- That is the argument FOR fixing it now rather than against. The
-- defect is latent, the table is empty of affected rows, and the
-- backfill is therefore free. It stops being free the first time
-- ast_build_service's claim path starts working, which is a one-line
-- repair away and would then be writing host-scoped claims into a key
-- that cannot tell hosts apart.
--
-- It also already cost something. test_runner.py:862-872 hit this and
-- worked around it at the call site, moving host and tree digest INTO
-- the statement text:
--
--     "<slug>: all N tests pass on <host> against tree <digest>."
--
-- with a comment explaining that the old wording "collided under
-- UNIQUE(project_id, commit_id, statement)". That workaround is sound
-- and stays for now — the statement genuinely is a different
-- proposition — but it is scope smuggled through prose, and it is the
-- reason `undercut_claims_by_warrant` had to exist at all: once the
-- measurement is in the sentence, no defeater can find the claim by
-- spelling the sentence the same way.
--
-- ── Why a hash column and not UNIQUE(..., host_name, inputs_json) ────
--
-- Because SQLite treats NULLs as distinct in a UNIQUE constraint. With
-- host_name NULL — the common case, and currently the only case — every
-- row would be unique, ON CONFLICT would never fire, and every doctor
-- run would INSERT a new duplicate claim instead of re-observing the
-- existing one. 2,897 rows would become tens of thousands within a
-- week. A NOT NULL digest with a sentinel for "no scope" is what makes
-- the upsert keep working.
--
-- `scope_hash` is computed by claims_service._scope_hash as:
--
--     ''                        when host_name IS NULL and inputs IS NULL
--     sha256(canonical json)    otherwise
--
-- The empty-string sentinel is chosen so that every existing row —
-- all of which are host-independent and input-free — backfills to
-- exactly what the service will compute for the same scope tomorrow.
-- Doctor's hourly upsert therefore keeps matching its own 2,897 rows
-- across this migration, with no backfill of hashes and no rewrite.
-- (A wide rewrite would also have collapsed updated_at to one
-- timestamp and tripped no_new_unmaintained_columns, per migration
-- 159's note and project_unmaintained_columns_check_abstains.)
--
-- The CASE below is a safety net rather than a behaviour: it cannot
-- fire on current data. If a row somehow DID carry a host or inputs, it
-- must not be backfilled to '' — that would merge a host-scoped claim
-- into the host-independent bucket, committing the exact collapse this
-- migration removes. Such a row gets a distinct 'legacy:' key instead.
-- That key will not match what the service computes, so a re-assertion
-- would create a sibling row rather than updating it — which is the
-- safe direction to be wrong in: a duplicate is visible and fixable, a
-- silent merge of two scopes is neither.
--
-- ── The rebuild ─────────────────────────────────────────────────────
--
-- A table-level UNIQUE cannot be dropped in place, so this is the
-- standard 12-step rebuild. foreign_keys MUST be off for it: four
-- tables reference claims(id) ON DELETE CASCADE (claim_evidence,
-- claim_justifications, claim_applicability, claim_contradictions), and
-- with FK enforcement on, DROP TABLE performs an implicit DELETE FROM
-- that would cascade and destroy 13,594 evidence rows plus every
-- justification, applicability predicate and contradiction. The
-- migrator applies files via `conn.executescript`, which commits any
-- pending transaction first, so these pragmas take effect (a PRAGMA
-- inside an open transaction is a silent no-op — the failure mode this
-- note exists to flag). Verified against a copy of the live database
-- before landing: evidence rows and claim ids preserved exactly.
--
-- legacy_alter_table=ON keeps the final RENAME from rewriting the FK
-- clauses in those four children to point at `claims_new`.
--
-- Row ids are preserved by copying `id` explicitly, which is what makes
-- the children's claim_id references stay correct across the swap.

PRAGMA foreign_keys=OFF;
PRAGMA legacy_alter_table=ON;

CREATE TABLE claims_new (
    id              INTEGER PRIMARY KEY,

    statement       TEXT NOT NULL,

    -- ---- Scope: what the claim is about --------------------------
    project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    commit_id       INTEGER NOT NULL REFERENCES vcs_commits(id),
    host_name       TEXT,               -- NULL = host-independent
    inputs_json     TEXT,               -- template values, flags, env

    -- Digest of the (host_name, inputs) half of the scope, so that the
    -- whole of σ(c) can sit in one UNIQUE constraint without NULLs
    -- making every row distinct. '' means "no host, no inputs".
    scope_hash      TEXT NOT NULL DEFAULT '',

    -- ---- Warrant: names the inference rule, not the conclusion ----
    warrant_kind    TEXT NOT NULL,
    warrant_gloss   TEXT,

    -- ---- Attribution (optional) ----------------------------------
    asserted_by     TEXT NOT NULL,
    report_ref      TEXT,

    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),

    -- Re-running the same work at the same revision AND the same scope
    -- is a re-observation. Re-running it on another host is a different
    -- claim.
    UNIQUE(project_id, commit_id, statement, scope_hash)
);

INSERT INTO claims_new
    (id, statement, project_id, commit_id, host_name, inputs_json,
     scope_hash, warrant_kind, warrant_gloss, asserted_by, report_ref,
     created_at, updated_at)
SELECT
    id, statement, project_id, commit_id, host_name, inputs_json,
    CASE
        WHEN host_name IS NULL AND inputs_json IS NULL THEN ''
        ELSE 'legacy:' || COALESCE(host_name, '')
                       || '|' || COALESCE(inputs_json, '')
    END,
    warrant_kind, warrant_gloss, asserted_by, report_ref,
    created_at, updated_at
FROM claims;

DROP TABLE claims;
ALTER TABLE claims_new RENAME TO claims;

-- DROP TABLE took the old indexes with it.
CREATE INDEX IF NOT EXISTS idx_claims_scope
    ON claims(project_id, commit_id);
CREATE INDEX IF NOT EXISTS idx_claims_warrant
    ON claims(warrant_kind);

PRAGMA legacy_alter_table=OFF;
PRAGMA foreign_keys=ON;
