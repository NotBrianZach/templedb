-- Migration 158: execution identity for test runs.
--
-- `test_runs.commit_id` answers "which revision did this run observe?"
-- and until now nothing could answer it honestly. The column was filled
-- by test_runner.resolve_head_commit_id, which returns
--
--     SELECT id FROM vcs_commits WHERE project_id = ?
--      ORDER BY commit_timestamp DESC, id DESC LIMIT 1
--
-- -- the newest commit by timestamp, project-wide and visibility-blind.
-- That is a guess, and it is wrong in every way that matters:
--
--   * It never looked at the tree the tests actually ran against. The
--     runner is handed a `project_path` by `templedb test`, which picks
--     from an FHS deployment dir, `repo_url`, or the published checkout
--     -- three different trees that can hold three different contents --
--     and the pin was computed without reference to any of them.
--   * It is project-wide, so a commit on any branch, by any session,
--     becomes the revision an unrelated branch's tree is attributed to.
--   * It is visibility-blind, so a session-private commit with the
--     newest timestamp wins (measured 2026-12-13: two projects' branch
--     head was a private commit of a session that ended months earlier).
--   * A clean run asserts a `tests-all-passed` claim at that commit, so
--     the guess is not merely recorded -- it is the scope of a
--     proposition the system stands behind.
--
-- The fix is not a better guess. It is to capture what the tree *is*,
-- before execution, and to pin a revision only when the bytes under
-- test are verified to correspond to it. When they cannot be, the run
-- is still recorded -- it is a real observation -- with `commit_id`
-- NULL and a resolution saying why. See docs/EXECUTION_IDENTITY.md.
--
-- Legacy rows are untouched. A pre-158 test_runs row has no identity
-- row, and the `test_run_evidence` view reports its confidence as
-- 'legacy' rather than 'unresolved': "nobody captured an identity" and
-- "an identity was captured and came out unresolved" are different
-- facts, and collapsing them would be the same mistake in a new place.

CREATE TABLE IF NOT EXISTS test_run_identity (
    -- One identity per run. PK rather than a surrogate id: a run has
    -- exactly one execution, and a second row would be a second claim
    -- about the same event.
    test_run_id       INTEGER PRIMARY KEY
                        REFERENCES test_runs(id) ON DELETE CASCADE,
    project_id        INTEGER NOT NULL
                        REFERENCES projects(id) ON DELETE CASCADE,

    -- ---- The tree, content-addressed ------------------------------
    -- tree_path is where it was; tree_digest is what it was. The digest
    -- is the identity -- two byte-identical trees in different
    -- directories are the same revision-identity, deliberately.
    tree_path         TEXT NOT NULL,
    tree_kind         TEXT,          -- 'edit' | 'published' | 'snapshot'
                                     -- | 'external' | 'unknown'
    tree_digest       TEXT,          -- sha256 over the sorted manifest
    tree_digest_after TEXT,          -- recomputed after execution
    file_count        INTEGER,
    -- Full path->hash manifest, so an identity stays reconstructible
    -- after the tree is gone. NULL when it exceeded the size cap, which
    -- manifest_truncated records rather than leaving the reader to infer
    -- "no manifest" from "no manifest column".
    manifest_json     TEXT,
    manifest_truncated INTEGER NOT NULL DEFAULT 0,

    -- ---- Who owned the tree ---------------------------------------
    checkout_id       INTEGER REFERENCES checkouts(id) ON DELETE SET NULL,
    session_id        INTEGER REFERENCES vcs_sessions(id) ON DELETE SET NULL,
    branch_id         INTEGER REFERENCES vcs_branches(id) ON DELETE SET NULL,
    branch_name       TEXT,

    -- ---- The rest of the execution conditions ---------------------
    host_name         TEXT NOT NULL,
    env_digest        TEXT,
    env_json          TEXT,          -- the inputs the digest is over
    deps_json         TEXT,          -- resolved project_test_deps binaries

    -- ---- The verdict ----------------------------------------------
    -- Open enumeration is a trap here: an unconstrained TEXT column
    -- invites a typo that reads as a new kind of certainty. Every value
    -- below is documented in docs/EXECUTION_IDENTITY.md.
    resolution        TEXT NOT NULL CHECK (resolution IN (
                          'matched-commit',    -- verified; commit pinned
                          'dirty',             -- tree != recorded snapshot
                          'mutated',           -- tree changed during the run
                          'head-not-snapshot', -- candidate commit and the
                                               -- snapshot disagree
                          'untracked-tree',    -- no checkouts row: detached
                          'no-commits',        -- nothing to name
                          'unresolved')),      -- could not be determined
    resolution_detail TEXT,
    dirty_file_count  INTEGER NOT NULL DEFAULT 0,
    sample_dirty_json TEXT,

    -- Commits that landed in this project between capture and verify.
    -- Diagnostic, not a verdict: a mid-run commit by another session
    -- changes the database, not the bytes under test, so it must not
    -- invalidate the pin -- but a reader asking "could anything have
    -- moved?" should not have to reconstruct the window by hand.
    concurrent_commits INTEGER NOT NULL DEFAULT 0,

    captured_at       TEXT NOT NULL DEFAULT (datetime('now')),
    verified_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_test_run_identity_digest
    ON test_run_identity (tree_digest);
CREATE INDEX IF NOT EXISTS idx_test_run_identity_resolution
    ON test_run_identity (resolution, captured_at DESC);

-- The read surface. `revision_confidence` is the column worth having:
-- it makes "this run names a revision because the bytes were checked"
-- and "this run names a revision because nobody looked" distinguishable
-- in a single SELECT, which is the distinction the old schema could not
-- express at all.
DROP VIEW IF EXISTS test_run_evidence;
CREATE VIEW test_run_evidence AS
SELECT tr.id                            AS test_run_id,
       p.slug                           AS project_slug,
       tr.total_tests                   AS total_tests,
       tr.passed                        AS passed,
       tr.failed                        AS failed,
       tr.duration_ms                   AS duration_ms,
       tr.created_at                    AS created_at,
       tr.commit_id                     AS commit_id,
       substr(vc.commit_hash, 1, 12)    AS revision,
       COALESCE(ti.resolution, 'legacy') AS revision_confidence,
       ti.tree_path                     AS tree_path,
       ti.tree_kind                     AS tree_kind,
       ti.tree_digest                   AS tree_digest,
       ti.env_digest                    AS env_digest,
       ti.host_name                     AS host_name,
       ti.session_id                    AS session_id,
       ti.branch_name                   AS branch_name,
       ti.dirty_file_count              AS dirty_file_count,
       ti.concurrent_commits            AS concurrent_commits,
       ti.resolution_detail             AS resolution_detail
  FROM test_runs tr
  JOIN projects p           ON p.id = tr.project_id
  LEFT JOIN vcs_commits vc  ON vc.id = tr.commit_id
  LEFT JOIN test_run_identity ti ON ti.test_run_id = tr.id;
