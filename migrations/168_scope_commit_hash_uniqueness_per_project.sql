-- Migration 168: commit_hash uniqueness is per PROJECT, not global.
--
-- `vcs_commits` carried BOTH constraints at once:
--
--     commit_hash TEXT NOT NULL UNIQUE          -- column-level, GLOBAL
--     ...
--     UNIQUE(project_id, commit_hash)           -- table-level, per project
--
-- The second is the one the design wants and it has been there all
-- along. The first is strictly stronger, so it is the one that fires,
-- and it makes a commit identity global across every project in the
-- database. Two projects may therefore never hold the same commit id.
--
-- ── What that cost ──────────────────────────────────────────────────
--
-- For git-imported history the id IS the git SHA (see the write-path
-- note below), so the constraint says: no two projects may share a git
-- commit. That is false in general -- a fork, a vendored subtree, a
-- clone used to verify an import -- and it fails in the least useful
-- way, as `UNIQUE constraint failed: vcs_commits.commit_hash` once per
-- commit, from inside the per-commit handler that only logs and
-- continues.
--
-- Measured 2026-12-23: importing a clone of `oeisgame` into a separate
-- slug, to check the import path without touching the real project,
-- gave 38 errors and 1 commit imported out of 39. Every failure was
-- this constraint colliding with the ORIGINAL oeisgame's rows. So the
-- global uniqueness did not protect anything; it removed the ability to
-- verify an importer against a repository already in the database,
-- which is exactly when verifying matters.
--
-- It also makes `vcs import-history` non-idempotent for a reason
-- unrelated to imports: a second run collides with the rows the first
-- run wrote. Per-project scoping does not fix that by itself -- the
-- rows are in the same project -- but it stops the failure mode where
-- a DIFFERENT project is the thing in the way.
--
-- ── What this does NOT do ───────────────────────────────────────────
--
-- It does not canonicalise anything. `oeisgame` holds 38 rows whose
-- commit_hash is a raw 40-char lowercase git SHA with git_commit_hash
-- NULL, which migration 126 declared wrong and
-- `commit_hash_is_canonical` reports. Those rows are left exactly as
-- they are. Rewriting them changes commit identities that reports,
-- handoffs and commit messages already cite by value, which is why 126
-- needed a mapping table to do it; that is a separate decision with a
-- separate audit trail, not a side effect of a constraint change.
--
-- Measured so the decision is ready when someone takes it: of those 38,
-- the minted native id upper(substr(hash,1,16)) gives 0 collisions
-- among themselves, 0 against existing commit_hash values anywhere, and
-- 0 within the same project.
--
-- The accompanying code change DOES fix the write path, so no NEW
-- non-canonical rows are produced. 126 cleaned the data and left
-- importer/git_history.py writing `commit_hash=commit.hash`, which is
-- the line 126's own header names as the cause -- so the data went bad
-- again the next time anyone imported history. oeisgame's 38 rows were
-- all written after 126 was applied.
--
-- ── Why a table rebuild ─────────────────────────────────────────────
--
-- A column-level UNIQUE is an implicit unique index that SQLite will
-- not let you drop; `DROP INDEX sqlite_autoindex_vcs_commits_1` is an
-- error. So this is the standard 12-step rebuild, and it carries the
-- hazards migration 165 documented for `claims`:
--
--   * foreign_keys MUST be off. THIRTEEN tables reference
--     vcs_commits(id) across 19 foreign keys, six of them ON DELETE
--     CASCADE -- vcs_file_states, vcs_commit_metadata,
--     vcs_commit_parents (twice), vcs_commit_tags,
--     vcs_file_change_metadata and vcs_tags. With enforcement on,
--     DROP TABLE performs an implicit DELETE FROM that cascades and
--     destroys every one of them. vcs_file_states alone is the entire
--     per-commit file history.
--
--   * legacy_alter_table MUST be on, or the final RENAME rewrites the
--     FK clauses in all thirteen children to point at
--     `vcs_commits_new`.
--
--   * `id` is copied explicitly. Every child's commit_id, and
--     vcs_branches.head_commit_id, and the two self-references
--     parent_commit_id / merge_parent_commit_id, are row ids -- they
--     stay correct only because the ids do.
--
-- The migrator applies files with `conn.executescript`, which commits
-- any open transaction first, so these pragmas take effect. A PRAGMA
-- inside an open transaction is a silent no-op, which is the failure
-- this note exists to flag.
--
-- ── Things DROP TABLE takes with it ─────────────────────────────────
--
-- Seven named indexes and one trigger, all recreated below. The trigger
-- is the one to notice: `update_branch_head_on_commit` is
-- AFTER INSERT ON vcs_commits and sets vcs_branches.head_commit_id =
-- NEW.id. It does NOT fire during this migration, because the rows are
-- inserted into `vcs_commits_new` while the trigger still belongs to
-- the old table -- and it is recreated only after the RENAME, so no
-- insert here can move a branch head. That ordering is deliberate: the
-- reverse would walk every branch head to whichever row was copied last.
--
-- Verified on a byte copy of the live database before landing: 2,385
-- rows in and out, all child row counts unchanged, branch heads
-- unchanged, and the per-project constraint still rejecting a duplicate
-- while the same hash is accepted under a second project.

PRAGMA foreign_keys=OFF;
PRAGMA legacy_alter_table=ON;

CREATE TABLE vcs_commits_new (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    branch_id INTEGER NOT NULL REFERENCES vcs_branches(id) ON DELETE CASCADE,

    -- Commit identity. Unique WITHIN a project: the same upstream commit
    -- may legitimately appear in two projects (a fork, a vendored
    -- subtree, a clone imported to verify against).
    commit_hash TEXT NOT NULL,
    parent_commit_id INTEGER REFERENCES vcs_commits(id),
    merge_parent_commit_id INTEGER REFERENCES vcs_commits(id),  -- for merges

    -- Commit metadata
    author TEXT NOT NULL,
    author_email TEXT,
    committer TEXT,
    committer_email TEXT,

    commit_message TEXT NOT NULL,
    commit_timestamp TEXT NOT NULL DEFAULT (datetime('now')),

    -- Statistics
    files_changed INTEGER DEFAULT 0,
    lines_added INTEGER DEFAULT 0,
    lines_removed INTEGER DEFAULT 0,

    -- Git import mapping
    git_commit_hash TEXT,  -- if imported from git
    git_branch TEXT,
    session_id INTEGER REFERENCES vcs_sessions(id),

    UNIQUE(project_id, commit_hash)
);

INSERT INTO vcs_commits_new
    (id, project_id, branch_id, commit_hash, parent_commit_id,
     merge_parent_commit_id, author, author_email, committer,
     committer_email, commit_message, commit_timestamp, files_changed,
     lines_added, lines_removed, git_commit_hash, git_branch, session_id)
SELECT
     id, project_id, branch_id, commit_hash, parent_commit_id,
     merge_parent_commit_id, author, author_email, committer,
     committer_email, commit_message, commit_timestamp, files_changed,
     lines_added, lines_removed, git_commit_hash, git_branch, session_id
FROM vcs_commits;

DROP TABLE vcs_commits;
ALTER TABLE vcs_commits_new RENAME TO vcs_commits;

-- DROP TABLE took these with it.
CREATE INDEX IF NOT EXISTS idx_vcs_commits_branch
    ON vcs_commits(branch_id);
CREATE INDEX IF NOT EXISTS idx_vcs_commits_git_hash
    ON vcs_commits(git_commit_hash);
CREATE INDEX IF NOT EXISTS idx_vcs_commits_hash
    ON vcs_commits(commit_hash);
CREATE INDEX IF NOT EXISTS idx_vcs_commits_parent
    ON vcs_commits(parent_commit_id);
CREATE INDEX IF NOT EXISTS idx_vcs_commits_project
    ON vcs_commits(project_id);
CREATE INDEX IF NOT EXISTS idx_vcs_commits_session
    ON vcs_commits(session_id)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_vcs_commits_timestamp
    ON vcs_commits(commit_timestamp);

-- Recreated only now, after the RENAME, so that the INSERT above could
-- not fire it. Byte-identical to the definition it replaces.
CREATE TRIGGER IF NOT EXISTS update_branch_head_on_commit
AFTER INSERT ON vcs_commits
FOR EACH ROW
BEGIN
    UPDATE vcs_branches
    SET head_commit_id = NEW.id
    WHERE id = NEW.branch_id;
END;

PRAGMA legacy_alter_table=OFF;
PRAGMA foreign_keys=ON;
