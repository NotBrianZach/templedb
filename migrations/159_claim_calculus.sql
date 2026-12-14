-- Migration 159: the claim calculus — justifications, antecedents,
-- applicability and contradiction.
--
-- Phase 1 (migration 116) gave a claim a scope, a warrant name and a
-- flat bag of evidence with a two-valued `role`. That is enough to say
-- "this is supported" and, since migration 155's defeater work, "this
-- acquired contrary evidence". It is not enough to say any of the six
-- things a reader actually needs to tell apart:
--
--   historical truth      true at its own revision, silent about now
--   inapplicability       the question the claim answers no longer
--                         arises (host retired, path deleted)
--   defeated support      the route from evidence to claim was cut,
--                         usually because something the claim DEPENDS
--                         on was defeated
--   direct contradiction  another claim at the same scope asserts the
--                         negation, and both are supported
--   conflicting evidence  supporting and undercutting observations
--                         coexist and neither dominates
--   unknown               no evidence, or evidence that cannot be
--                         resolved — which must never read as support
--
-- Three of those six are unrepresentable in phase 1 for a structural
-- reason rather than a missing column: `claim_evidence` is a FLAT bag.
-- A bag cannot distinguish
--
--     "C holds because of e1 AND c2"          (one route, two parts)
--     "C holds because of e1, OR because of c2" (two independent routes)
--
-- and the difference is the whole of defeasible support. Undercut e1 in
-- the first reading and C falls; in the second it stands on c2. With one
-- bag per claim, `undercut_claim` could only mean "this claim is now
-- contested", never "one of its routes was cut" — so a claim with a
-- second, independent, intact justification was reported DEFEATED, and a
-- claim whose only justification rested on a defeated antecedent was
-- reported as covering HEAD. Both answers are wrong in the direction
-- that matters: one cries wolf, the other reassures.
--
-- So this migration adds the AND/OR layer and the two relations a
-- defeasible reading needs, and changes nothing about how existing
-- evidence is stored.
--
-- ── Compatibility: the default justification ────────────────────────
--
-- `claim_evidence.justification_id` is NULLABLE and every one of the
-- 11,515 rows written before this keeps NULL. NULL is not "unassigned";
-- it is a named reading: those rows constitute the claim's *default*
-- justification, labelled 'default', appealing to the claim's own
-- `claims.warrant_kind`. `claim_calculus.label()` synthesises that
-- justification rather than requiring a row for it, so every existing
-- claim gets a status under the new calculus with no backfill and no
-- rewrite.
--
-- No backfill is deliberate, and for the same reason
-- CLAIMS_AND_WARRANTS.md gives for not extracting claims from report
-- prose: materialising 2,533 justification rows would assert that
-- somebody chose that grouping, and nobody did. The synthesised default
-- is visibly synthesised (`claim_justifications.id IS NULL` in the
-- read surface) and a writer who means something more specific says so
-- by creating a real row.
--
-- A wide backfill would also have tripped
-- no_new_unmaintained_columns the way migration 148's did: rewriting
-- every row collapses `*_at` to one timestamp and the invariant
-- abstains on the whole table.

-- ── 1. Justifications: the OR layer ─────────────────────────────────

CREATE TABLE IF NOT EXISTS claim_justifications (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,

    -- Distinguishes alternatives. A label, not a number, because the
    -- point of a second justification is that it is a DIFFERENT KIND of
    -- argument — 'suite-green' and 'reviewed-by-hand' are independent
    -- in a way 'justification 1' and 'justification 2' are not, and the
    -- independence is the thing a reader has to judge.
    label           TEXT NOT NULL,

    -- The inference rule THIS route appeals to. Denormalised from
    -- claims.warrant_kind on purpose: alternative justifications for one
    -- claim appeal to different rules almost by definition, so a single
    -- warrant on the claim cannot describe them. claims.warrant_kind
    -- stays as the warrant of the default justification and is NOT
    -- rewritten.
    warrant_kind    TEXT NOT NULL,
    warrant_gloss   TEXT,

    -- Whether the two routes are genuinely independent is a JUDGEMENT,
    -- not a fact derivable from the rows: two justifications can quote
    -- different evidence and still share a hidden common cause (same
    -- host, same stale checkout). Recording the asserter's judgement
    -- explicitly keeps "nobody checked" distinguishable from "checked
    -- and they are independent" — the same reason `asserted` is a
    -- first-class warrant kind rather than an absent one.
    independence    TEXT NOT NULL DEFAULT 'unassessed'
                      CHECK (independence IN ('unassessed',
                                              'independent',
                                              'shared-cause')),
    independence_note TEXT,

    asserted_by     TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),

    -- Re-asserting the same route is a re-observation, mirroring
    -- claims' own UNIQUE(project_id, commit_id, statement).
    UNIQUE(claim_id, label)
);

-- The AND layer is claim_evidence, repointed. A row with
-- justification_id = J is a part of route J; a row with NULL is a part
-- of the synthesised default route.
ALTER TABLE claim_evidence ADD COLUMN justification_id INTEGER
    REFERENCES claim_justifications(id) ON DELETE CASCADE;

-- ── 2. Antecedents: claim-to-claim support ──────────────────────────
--
-- CLAIMS_AND_WARRANTS.md declared `Claim --depends-on--> Claim` in its
-- edge table and said depends-on "is what makes 'this fixes the bug'
-- tractable". It had 0 writers and 0 rows, in the graph or anywhere
-- else, so the transitive half of the design has never existed.
--
-- A relational table rather than relying on the entity graph alone:
--   * the graph is a PROJECTION (ENTITY_PROJECTION.md), rebuilt by
--     ingest from relational tables. A support edge that lives only in
--     `relations` has no authority to be re-derived from, and a graph
--     prune would silently delete support.
--   * cycle detection must be exact. `relations` mixes 30-odd edge
--     kinds across 172k rows; walking it for claim ancestry means
--     filtering a huge table on every hop.
-- The graph edge is still written, from here, as a mirror.
CREATE TABLE IF NOT EXISTS claim_antecedents (
    id              INTEGER PRIMARY KEY,
    justification_id INTEGER NOT NULL
                      REFERENCES claim_justifications(id) ON DELETE CASCADE,
    antecedent_claim_id INTEGER NOT NULL
                      REFERENCES claims(id) ON DELETE CASCADE,

    -- Captured when the dependency was declared, in the same spirit as
    -- claim_evidence.evidence_hash: if the antecedent's own support has
    -- moved since, the dependant was reasoned about against a state
    -- that no longer obtains, and the calculus should say so rather
    -- than silently re-evaluate.
    antecedent_status_at_declaration TEXT,

    observed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(justification_id, antecedent_claim_id)
);

-- ── 3. Applicability: computed, never stored ────────────────────────
--
-- What is stored is the PREDICATE, not its value. Storing the value
-- would be the `valid` flag CLAIMS_AND_WARRANTS.md refuses, one level
-- up: a sweep that flips applicability to false makes a claim look
-- retracted when all that happened is that the world moved.
--
-- Inapplicability is a third truth value, not a soft false. "Config for
-- host H builds" when H has been decommissioned is not false and not
-- true — the question does not arise. Collapsing it into `defeated`
-- manufactures a contradiction out of a retirement, and collapsing it
-- into `holds` asserts something about a machine that no longer exists.
CREATE TABLE IF NOT EXISTS claim_applicability (
    -- One predicate per claim. A conjunction of conditions is expressed
    -- in predicate_args_json, not as multiple rows: two rows would need
    -- an AND/OR layer of their own, and the recursion has to stop.
    claim_id        INTEGER PRIMARY KEY REFERENCES claims(id)
                      ON DELETE CASCADE,

    -- Registry key in claim_calculus.APPLICABILITY. An unknown kind
    -- evaluates to 'unknown', never to applicable: a predicate nobody
    -- implemented must not read as a satisfied one.
    predicate_kind  TEXT NOT NULL,
    predicate_args_json TEXT,

    declared_by     TEXT NOT NULL,
    declared_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ── 4. Contradiction: the rebutting defeater ────────────────────────
--
-- `claim_evidence.role='undercuts'` is an UNDERCUTTING defeater in
-- Pollock's sense: it attacks the inference, not the conclusion. "The
-- tree was dirty" does not assert the tests failed; it says the run
-- licenses nothing. REBUTTING defeat — another claim asserting the
-- negation — has no representation in phase 1 at all, and the two must
-- not be collapsed: an undercut claim has no support, a rebutted claim
-- has support that something else's support denies. The second is an
-- inconsistency somebody has to resolve; the first is just a gap.
--
-- Deliberately NOT derived from the statements. Two statements
-- contradict each other only under a reading of the sentences, and
-- inferring that from text would manufacture conflicts nobody observed
-- — the exact failure mode CLAIMS_AND_WARRANTS.md's "no backfill from
-- report prose" clause exists to avoid. A contradiction is declared.
CREATE TABLE IF NOT EXISTS claim_contradictions (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    other_claim_id  INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,

    -- Why these two cannot both hold. Required, for the same reason
    -- acknowledged_authority_flips.note is: a declared contradiction
    -- with no stated reading is indistinguishable from a typo, and this
    -- one makes two claims mutually suspect.
    note            TEXT NOT NULL,
    declared_by     TEXT NOT NULL,
    observed_at     TEXT NOT NULL DEFAULT (datetime('now')),

    -- Contradiction is symmetric, and the calculus reads it in both
    -- directions, so only one row is needed. The CHECK stops the
    -- degenerate self-contradiction, which would otherwise make a claim
    -- rebut itself and come out contradicted forever.
    CHECK (claim_id <> other_claim_id),
    UNIQUE(claim_id, other_claim_id)
);

-- ── Indexes ─────────────────────────────────────────────────────────
--
-- `label()` loads a whole claim set in five queries and labels in
-- memory (see docs/CLAIMS_CALCULUS.md "Cost"), so these serve the
-- per-claim `explain` path and the antecedent/contradiction reverse
-- walks, which are the only places that query one row at a time.
CREATE INDEX IF NOT EXISTS idx_claim_justifications_claim
    ON claim_justifications(claim_id);

CREATE INDEX IF NOT EXISTS idx_claim_evidence_justification
    ON claim_evidence(justification_id)
    WHERE justification_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_claim_antecedents_justification
    ON claim_antecedents(justification_id);

-- The reverse direction: "what depends on this claim". Needed by
-- `claims explain` to say who falls with a defeat, and by any future
-- incremental invalidation.
CREATE INDEX IF NOT EXISTS idx_claim_antecedents_antecedent
    ON claim_antecedents(antecedent_claim_id);

CREATE INDEX IF NOT EXISTS idx_claim_contradictions_other
    ON claim_contradictions(other_claim_id);
