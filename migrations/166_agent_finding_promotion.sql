-- Migration 166: promoting an agent's finding into scoped evidence.
--
-- TempleDB has grown two systems of evidence that do not speak to each
-- other.
--
-- On one side, agent working memory: `agent_session_sections` holds
-- 4,470 findings across 795 sessions, written by
-- `templedb_agent_note_finding` as free text with an optional `refs`
-- list of file paths or tool ids. It is informal by construction and
-- that is its virtue — an agent records what it noticed, cheaply, mid
-- task, without having to name a revision or defend a warrant.
--
-- On the other, the claim calculus: `claims` + `claim_evidence` +
-- `claim_justifications` + `claim_antecedents`, where a proposition
-- carries a scope, an inference rule, structured evidence, AND/OR
-- support routes, defeaters and contradictions.
--
-- The gap between them is the interesting part of the system. A finding
-- is where knowledge enters; a claim is where it becomes defeasible,
-- re-checkable and invalidatable. With no path between them, every
-- durable engineering conclusion an agent reaches dies with its session
-- — 795 sessions' worth so far — and the calculus only ever sees
-- machine-generated claims (2,897 doctor + 2 test_runner, measured
-- 2026-12-22).
--
-- ── Promotion is deliberate. It is NOT a backfill ───────────────────
--
-- Nothing here promotes anything automatically, and no existing finding
-- is touched. Sweeping 4,470 findings into claims would assert 4,470
-- propositions nobody chose to stand behind, which is the failure mode
-- CLAIMS_AND_WARRANTS.md refuses when it declines to extract claims
-- from report prose, and the one migration 159 refuses again when it
-- declines to materialise 2,533 justification rows because "nobody
-- chose that grouping". A finding says "I noticed this". A claim says
-- "this holds at revision R, and here is why". The second is a strictly
-- stronger speech act and something has to perform it.
--
-- ── An agent's say-so stays distinguishable ─────────────────────────
--
-- The whole point of recording provenance is lost if a promoted finding
-- reads like a verified one. Migration 116 already built the mechanism:
-- `warrant_kind = 'asserted'` means "there is no predicate and never
-- will be — an agent's say-so, recorded as such so it is
-- distinguishable from a checked claim". Promotion uses a warrant in
-- that family ('agent-observation'), never a checked one, so
-- `claims status` cannot report a promoted finding as though a test run
-- or a build backed it.
--
-- ── Unresolved references must not read as support ──────────────────
--
-- A finding's refs are free text an agent typed. Some name real files,
-- some name tool calls, some name nothing at all (a path that never
-- existed, or one that has since been deleted). Migration 159 lists
-- "unknown — no evidence, or evidence that cannot be resolved — which
-- must never read as support" among the six states a reader has to tell
-- apart, so resolution is recorded as a count and a per-ref verdict
-- rather than silently dropped: a promotion with 0 of 3 refs resolved
-- is visibly weaker than one with 3 of 3, and neither is a lie about
-- which.
--
-- ── Why the promoted text is COPIED here ────────────────────────────
--
-- `claim_evidence` never copies its evidence — it joins to the table
-- that owns it. This table is the exception, and the exception is the
-- reason it exists at all: a finding is DELETED on retraction
-- (`store.remove_section_entry` is a hard DELETE, reached from both
-- `templedb_agent_finding_remove` and the Emacs "user deleted it"
-- path), and `ai agent gc` later deletes whole sessions that hold no
-- findings. So the row this evidence would join to is precisely the row
-- that disappears.
--
-- Copying the text as promoted also answers a question the join never
-- could: findings are mutable (`merge_section_entry` rewrites
-- `entry_json` in place), so the words a promotion was judged against
-- are not necessarily the words there now. `finding_text_hash` makes
-- that drift detectable, in the same spirit as
-- `claim_evidence.evidence_hash` and
-- `claim_antecedents.antecedent_status_at_declaration`.
--
-- Hence also NO foreign key on session_id. A FK would either cascade
-- (destroying the evidence when gc reaps the session, orphaning
-- claim_evidence rows that point here) or block (breaking `ai agent
-- gc`). Neither is acceptable for a record whose job is to outlive both
-- the finding and the conversation — which is exactly the point: a
-- later agent should be able to act on a promoted conclusion without
-- knowing the original session ever existed.

CREATE TABLE IF NOT EXISTS agent_finding_promotions (
    id              INTEGER PRIMARY KEY,

    -- The finding, as (session, entry) — `agent_session_sections`'
    -- own key, minus the section, which is always 'findings'.
    -- Deliberately NOT a foreign key; see the note above.
    session_id      INTEGER NOT NULL,
    entry_id        TEXT NOT NULL,

    claim_id        INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    -- Which support route this finding is a part of. NULL means the
    -- claim's synthesised 'default' justification, exactly as migration
    -- 159 defines NULL in claim_evidence.
    justification_id INTEGER REFERENCES claim_justifications(id)
                      ON DELETE SET NULL,

    -- The finding AS PROMOTED, so the evidence survives the finding.
    finding_text    TEXT NOT NULL,
    finding_text_hash TEXT NOT NULL,

    -- Reference resolution at promotion time. refs_json holds one
    -- object per ref: {"ref":..., "kind":..., "resolved":0|1}.
    refs_total      INTEGER NOT NULL DEFAULT 0,
    refs_resolved   INTEGER NOT NULL DEFAULT 0,
    refs_json       TEXT,

    promoted_by     TEXT NOT NULL,
    promoted_at     TEXT NOT NULL DEFAULT (datetime('now')),

    -- Retraction does not delete this row, for the same reason
    -- `undercut_claim` does not delete a claim: the finding really was
    -- promoted, and that is history. What retraction does is attach a
    -- defeater to the claim (claim_evidence.role='undercuts') and stamp
    -- these two columns.
    retracted_at    TEXT,
    retracted_by    TEXT,

    -- One promotion per (finding, claim). The same finding may support
    -- several claims, and a claim may rest on several findings.
    UNIQUE(session_id, entry_id, claim_id)
);

CREATE INDEX IF NOT EXISTS idx_finding_promotions_claim
    ON agent_finding_promotions(claim_id);

-- The retraction lookup: "was this finding ever promoted?", asked on
-- every finding deletion. Partial, because a retracted promotion is
-- never re-retracted.
CREATE INDEX IF NOT EXISTS idx_finding_promotions_finding
    ON agent_finding_promotions(session_id, entry_id)
    WHERE retracted_at IS NULL;
