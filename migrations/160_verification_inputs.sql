-- Migration 160: content-addressed execution inputs for invariant checks.
--
-- `invariant_checks` records that a check ran, how long it took and what
-- it found. It does not record *what it ran against*, so nothing can
-- answer the only question an incremental verifier needs to ask:
--
--     are the inputs this verdict was observed against still the
--     inputs that are there now?
--
-- Without that, reuse is guesswork. `ran_at` is a clock reading, not a
-- statement about state: a verdict from three minutes ago can already be
-- void (a migration landed) and a verdict from three weeks ago can still
-- be exactly current (nothing the check reads has moved). Time is the
-- wrong axis and this table replaces it with content.
--
-- ── What a row is ───────────────────────────────────────────────────
--
-- One row per *decision* a `templedb verify` run made about one check,
-- not one row per check. A row records:
--
--   input_digest   sha256 over the full, ordered content of every input
--                  component the check's declared footprint names.
--                  Content-addressed: computed from the bytes/rows
--                  themselves, never from a timestamp or a row count.
--   components_json  the per-component digests, so `--explain` can name
--                  WHICH input moved rather than only that one did.
--   env_digest     the parts of the environment the verdict depends on
--                  that are not DB content — interpreter version, and
--                  for host-reading checks the resolved build.
--   code_digest    sha256 of the check's own source. A verdict is a
--                  function of the predicate as well as of the data;
--                  editing `_check_no_undefined_names` must invalidate
--                  every cached verdict it produced, and this is what
--                  makes that automatic rather than remembered.
--   footprint_version  bumped by hand when a footprint declaration
--                  changes meaning in a way code_digest cannot see
--                  (e.g. a component is added). Old rows then stop
--                  matching instead of silently comparing apples to
--                  pears.
--
-- ── Reuse does not fabricate an observation ─────────────────────────
--
-- `execution` distinguishes the two kinds of row, and the distinction is
-- load-bearing:
--
--   'computed'  the check actually ran. `invariant_check_id` points at
--               the `invariant_checks` row that run wrote.
--   'reused'    the check did NOT run. `reused_from` points at the
--               'computed' row whose verdict was carried forward, and
--               `invariant_check_id` is deliberately NULL.
--
-- A 'reused' row must never create an `invariant_checks` row, because
-- nothing was observed. The whole epistemic point of the claims layer is
-- that an observation is a thing that happened at a time on a host; a
-- verifier that minted fresh observations out of cache hits would be
-- manufacturing exactly the unearned evidence CLAIMS_AND_WARRANTS.md
-- exists to prevent. `verify` reports a reused verdict with the original
-- run's `ran_at`, and asserts no claim.
--
-- ── Why not extend invariant_checks ─────────────────────────────────
--
-- Because a reuse decision is not a check result and putting it in the
-- same table would corrupt every existing reader. `doctor history`,
-- `summary`'s invariant pane and `_check_baseline_rows_still_describe_
-- reality` all count rows in `invariant_checks` as observations. Adding
-- cache hits there would inflate every one of those counts, and the
-- first thing anyone would do is add `WHERE execution='computed'` to
-- each reader — i.e. rebuild this separation, worse, after the damage.
--
-- Applying this migration changes no behaviour on its own: nothing reads
-- the table until `templedb verify` runs, and `doctor entities` is
-- untouched.

CREATE TABLE IF NOT EXISTS verification_inputs (
    id                  INTEGER PRIMARY KEY,

    -- The check this decision was about. Matches
    -- EntityCommands.CHECK_NAMES / invariant_checks.check_name. Not a
    -- foreign key: the roster is code, not a table.
    check_name          TEXT NOT NULL,

    -- The observation this row describes, when there is one. NULL for
    -- 'reused' rows, which is the point -- see the header.
    invariant_check_id  INTEGER REFERENCES invariant_checks(id)
                          ON DELETE CASCADE,

    -- Content-addressed fingerprints.
    input_digest        TEXT NOT NULL,
    components_json     TEXT NOT NULL,
    env_digest          TEXT NOT NULL,
    code_digest         TEXT NOT NULL,
    footprint_version   INTEGER NOT NULL DEFAULT 1,

    -- The verdict these inputs produced. Mirrors invariant_checks.status
    -- so a reuse lookup needs one table, and constrained to the same
    -- three values for the same reason.
    status              TEXT NOT NULL
                          CHECK (status IN ('ok', 'violated', 'error')),
    issue_count         INTEGER NOT NULL DEFAULT 0,

    -- 'computed' = the check ran. 'reused' = it did not.
    execution           TEXT NOT NULL DEFAULT 'computed'
                          CHECK (execution IN ('computed', 'reused')),
    reused_from         INTEGER REFERENCES verification_inputs(id)
                          ON DELETE SET NULL,

    -- Wall clock for the decision itself. For a 'reused' row this is
    -- when the REUSE happened; the observation's own time is on the
    -- invariant_checks row `reused_from` points at. Keeping them apart
    -- is what stops a cache hit from looking like a fresh measurement.
    decided_at          TEXT NOT NULL DEFAULT (datetime('now')),

    -- How long computing the digest took, so the central cost claim
    -- ("the digest is cheaper than the check") stays measurable rather
    -- than asserted. NULL when not measured.
    digest_ms           INTEGER,

    -- Host, because an env-sensitive check's verdict does not travel.
    host_name           TEXT
);

-- The reuse lookup: newest computed row for this check with these
-- digests. Covers the WHERE and the ORDER BY of
-- verification_service.last_matching_observation().
CREATE INDEX IF NOT EXISTS idx_verification_inputs_lookup
    ON verification_inputs(check_name, input_digest, env_digest,
                           code_digest, execution, id DESC);

-- `claims stale` walks from an InvariantCheck evidence ref back to the
-- digest that observation was taken against.
CREATE INDEX IF NOT EXISTS idx_verification_inputs_check_row
    ON verification_inputs(invariant_check_id);
