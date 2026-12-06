-- History as a query surface: file_history and commit_diff.
--
-- Item C of reports/templedb-rust/dolt-insights-for-templedb-deep-dive.
-- Dolt's third insight is that history is a *relation*: `dolt_history_t`
-- is one row per row per commit, `dolt_diff_t` carries from_*/to_*
-- columns plus a diff_type, and a new question about history costs a
-- query rather than a command. TempleDB answers the same questions
-- through five hand-written commands -- `vcs log`, `vcs show`,
-- `vcs diff`, `source snapshot`, `source revisions` -- each a bespoke
-- query plus a renderer, and each one a parity target for the Rust
-- port. Every question nobody anticipated needs a sixth.
--
-- `commit_files` is already the proof that a view is the cheap way to
-- add a read: it is spelled entirely out of columns `vcs_file_states`
-- and `vcs_commits` already carry, with a CASE to null new_content_hash
-- on deletes. These two are the same move, for the two shapes that
-- actually get asked about -- one file over time, and one commit across
-- files.

-- ---------------------------------------------------------------------
-- 1. Finish migration 118's backfill.
--
-- 118 denormalised file_path onto vcs_file_states so that a file's
-- history would outlive the hard-deletion of its project_files row. It
-- wrote the column for new rows and left the existing ones NULL: 14 of
-- 9,695 rows today, all of them from before 118.
--
-- The deep-dive report proposed reading those through
-- COALESCE(vfs.file_path, pf.file_path) in the view, and that does make
-- them visible -- but it makes `file_path` a computed expression, so
-- SQLite cannot use an index on vcs_file_states(file_path) to satisfy
-- `WHERE file_path = ?`. Measured: EXPLAIN QUERY PLAN says SCAN vfs.
-- History-for-one-path is the commonest read these views add, and file
-- states are never pruned, so a scan is the wrong default forever to
-- avoid a one-time UPDATE of 14 rows.
--
-- All 14 are recoverable -- every one still has its project_files row --
-- so there is nothing to trade off here. Backfill, then index, then
-- read the column directly. A row that is still NULL afterwards has a
-- genuinely unknown path and surfaces as NULL, which is honest and
-- visible rather than silently masked by a fallback.
UPDATE vcs_file_states
   SET file_path = (SELECT pf.file_path FROM project_files pf
                     WHERE pf.id = vcs_file_states.file_id)
 WHERE file_path IS NULL
   AND EXISTS (SELECT 1 FROM project_files pf
                WHERE pf.id = vcs_file_states.file_id);

-- ---------------------------------------------------------------------
-- 2. The index the views make worth having.
--
-- On the denormalised column, not through project_files, for the same
-- reason the views read it: a hard-deleted file keeps its history and
-- has to keep its index too.
CREATE INDEX IF NOT EXISTS idx_vcs_file_states_path
    ON vcs_file_states (file_path);

-- ---------------------------------------------------------------------
-- 3. The views.
--
-- Two things in them are not cosmetic:
--
--   project_slug resolves through vcs_commits, NOT project_files. A
--   join through project_files for the project would drop the entire
--   history of any file whose row was hard-deleted -- which is the
--   exact failure 118's denormalised column exists to prevent, so
--   re-introducing the dependency in the view would undo it.
--
--   A 'deleted' row carries a NON-NULL content_hash -- observed on
--   src/merge_resolver.py, where the delete at ED5DE8B09E2469CC has old
--   and new as the same hash. Read literally that says the delete
--   produced content. commit_files masks it with `CASE WHEN
--   change_type = 'deleted' THEN NULL` and these mask it the same way,
--   because a reader who has to know the quirk to interpret the column
--   is a reader who will eventually not know it.
--
-- Both views are pure projections of tables the Postgres subset already
-- mirrors, so the port can gate them on row-count and checksum equality
-- between the SQLite and Postgres views on the same mirrored data. That
-- is weaker than a byte-diff against an upstream implementation (there
-- is none -- same position as the tree digest) and stronger than
-- nothing, and it is what commit_files already relies on.

DROP VIEW IF EXISTS file_history;
CREATE VIEW file_history AS
SELECT p.slug                 AS project_slug,
       vfs.file_path          AS file_path,
       vfs.file_id            AS file_id,
       c.commit_hash          AS revision,
       c.commit_timestamp     AS observed_at,
       c.author               AS author,
       c.commit_message       AS commit_message,
       c.branch_id            AS branch_id,
       vfs.change_type        AS change_type,
       vfs.old_content_hash   AS old_content_hash,
       CASE WHEN vfs.change_type = 'deleted' THEN NULL
            ELSE vfs.content_hash END AS content_hash,
       CASE WHEN vfs.change_type = 'deleted' THEN NULL
            ELSE vfs.line_count END   AS line_count
  FROM vcs_file_states vfs
  JOIN vcs_commits c ON c.id = vfs.commit_id
  JOIN projects    p ON p.id = c.project_id;

DROP VIEW IF EXISTS commit_diff;
CREATE VIEW commit_diff AS
SELECT p.slug                 AS project_slug,
       c.commit_hash          AS revision,
       c.commit_timestamp     AS committed_at,
       c.author               AS author,
       c.commit_message       AS commit_message,
       c.branch_id            AS branch_id,
       c.session_id           AS session_id,
       vfs.file_path          AS file_path,
       vfs.file_id            AS file_id,
       vfs.change_type        AS change_type,
       vfs.old_content_hash   AS old_content_hash,
       CASE WHEN vfs.change_type = 'deleted' THEN NULL
            ELSE vfs.content_hash END AS new_content_hash,
       CASE WHEN vfs.change_type = 'deleted' THEN NULL
            ELSE vfs.line_count END   AS line_count
  FROM vcs_commits c
  JOIN vcs_file_states vfs ON vfs.commit_id = c.id
  JOIN projects        p   ON p.id = c.project_id;
