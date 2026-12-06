-- Blob liveness as a relation: blob_references and blob_liveness.
--
-- Item I of reports/templedb-rust/dolt-insights-for-templedb-deep-dive.
-- Its §5 is right that `content_blobs.reference_count` is not a
-- liveness count -- the three refcount triggers count references from
-- `file_contents` only, one row per file, the current version -- so
-- `reference_count = 0` means "not the current content of any file",
-- not "unreferenced". 5,067 of 7,517 blobs sit at zero while thousands
-- of them are the content of committed file states.
--
-- Two corrections to how that section framed the risk, both from
-- measuring rather than reading:
--
--   1. The GC it treats as a future hazard ALREADY EXISTS and has
--      already run. `storage blob gc` (cli/commands/blob.py) deleted
--      23 blobs on 2026-10-16, audited in `blob_deletions`. It does
--      NOT trust reference_count -- it has its own BLOB_REFERENTS list
--      of nine (table, column) pairs and a test that re-derives hash
--      columns from the live schema. Checked every one of those 23
--      deletions against vcs_file_states, checkout_snapshots and
--      edit_intents: all zero. It ate nothing.
--
--   2. The real gap was narrower and more specific. That coverage test
--      derived columns by the literal substring 'content_hash', so
--      eight blob-referencing columns whose names do not contain it
--      were invisible to the guard AND absent from the gc's list:
--      deploy_stage_runs.{input,output}_hash (1,883 and 2,222 real
--      blob hashes), deployment_cache.{deps,files}_hash,
--      nix_flake_metadata.flake_lock_hash, and
--      vcs_merge_files.{base,ours,theirs}_hash. Exposure at the time
--      was 1 blob / 59 bytes reachable only through an unseen column
--      and already past the 7-day age gate. Fixed in the same commit
--      as this migration.
--
-- Which leaves the thing §5 actually asked for, and what this
-- migration adds: "the right name for a liveness check is not
-- reference_count but a view that unions every referencing column."
-- The gc's list lives in Python, so `summary`, doctor, the GUI and any
-- ad-hoc query cannot see it, and anyone reasoning about blob safety
-- from SQL reaches for reference_count and gets the wrong answer.
--
-- Keeping the two in step is a test's job, not a comment's:
-- tests/test_blob_gc.py asserts the view's table/column set equals
-- BlobCommands.BLOB_REFERENTS, so adding a referent to one and not the
-- other fails.

-- Column names are declared on the view rather than aliased in the
-- first SELECT, so that EVERY branch has the identical shape
-- `SELECT <col>, '<table>', '<column>'`. That makes the view's own SQL
-- text machine-readable: tests/test_blob_gc.py extracts the
-- (table, column) pairs from sqlite_master with one regex and asserts
-- they equal BlobCommands.BLOB_REFERENTS. Reading the pairs out of the
-- view's *rows* instead would silently miss any referent whose table
-- is currently empty -- which is exactly vcs_merge_files, the referent
-- this work exists to protect.
DROP VIEW IF EXISTS blob_references;
CREATE VIEW blob_references (hash_sha256, source_table, source_column) AS
    SELECT content_hash, 'file_contents', 'content_hash'
      FROM file_contents            WHERE content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'vcs_file_states', 'content_hash'
      FROM vcs_file_states          WHERE content_hash IS NOT NULL
UNION ALL
    SELECT old_content_hash, 'vcs_file_states', 'old_content_hash'
      FROM vcs_file_states          WHERE old_content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'vcs_working_state', 'content_hash'
      FROM vcs_working_state        WHERE content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'checkout_snapshots', 'content_hash'
      FROM checkout_snapshots       WHERE content_hash IS NOT NULL
UNION ALL
    SELECT new_content_hash, 'edit_intents', 'new_content_hash'
      FROM edit_intents             WHERE new_content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'sync_cache', 'content_hash'
      FROM sync_cache               WHERE content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'deployment_snapshots', 'content_hash'
      FROM deployment_snapshots     WHERE content_hash IS NOT NULL
UNION ALL
    SELECT content_hash, 'code_symbols', 'content_hash'
      FROM code_symbols             WHERE content_hash IS NOT NULL
UNION ALL
    -- Polymorphic: a vcs_commit stage stores a commit hash here, a
    -- file-set stage stores a content hash. Included because
    -- over-sparing a blob is harmless and under-sparing is not, and
    -- because migration 104 exists so a chain can be followed by hash.
    SELECT input_hash, 'deploy_stage_runs', 'input_hash'
      FROM deploy_stage_runs        WHERE input_hash IS NOT NULL
UNION ALL
    SELECT output_hash, 'deploy_stage_runs', 'output_hash'
      FROM deploy_stage_runs        WHERE output_hash IS NOT NULL
UNION ALL
    SELECT deps_hash, 'deployment_cache', 'deps_hash'
      FROM deployment_cache         WHERE deps_hash IS NOT NULL
UNION ALL
    SELECT files_hash, 'deployment_cache', 'files_hash'
      FROM deployment_cache         WHERE files_hash IS NOT NULL
UNION ALL
    SELECT flake_lock_hash, 'nix_flake_metadata', 'flake_lock_hash'
      FROM nix_flake_metadata       WHERE flake_lock_hash IS NOT NULL
UNION ALL
    -- The three sides of a conflict. Empty until the conflict-episode
    -- work writes them, and a base_hash is frequently an UNCOMMITTED
    -- materialise-point blob -- nothing else references it, so the age
    -- gate would collect it a week later.
    SELECT base_hash, 'vcs_merge_files', 'base_hash'
      FROM vcs_merge_files          WHERE base_hash IS NOT NULL
UNION ALL
    SELECT ours_hash, 'vcs_merge_files', 'ours_hash'
      FROM vcs_merge_files          WHERE ours_hash IS NOT NULL
UNION ALL
    SELECT theirs_hash, 'vcs_merge_files', 'theirs_hash'
      FROM vcs_merge_files          WHERE theirs_hash IS NOT NULL;

-- One row per blob, with the answer `reference_count` only looks like
-- it gives. `is_orphan = 1` is the gc's deletion candidate set, modulo
-- its age gate.
--
-- `refcount_disagrees` is the trap made visible: the blob is not the
-- current content of any file (so reference_count is 0) but something
-- else still points at it. 4,499+ rows today. Anyone who writes
-- `DELETE FROM content_blobs WHERE reference_count = 0` is deleting
-- exactly these.
DROP VIEW IF EXISTS blob_liveness;
CREATE VIEW blob_liveness AS
SELECT cb.hash_sha256                      AS hash_sha256,
       cb.file_size_bytes                  AS file_size_bytes,
       cb.content_type                     AS content_type,
       cb.created_at                       AS created_at,
       cb.reference_count                  AS file_contents_refcount,
       COALESCE(r.n, 0)                    AS reference_rows,
       COALESCE(r.tables, '')              AS referenced_by,
       CASE WHEN COALESCE(r.n, 0) = 0 THEN 1 ELSE 0 END AS is_orphan,
       CASE WHEN cb.reference_count = 0 AND COALESCE(r.n, 0) > 0
            THEN 1 ELSE 0 END              AS refcount_disagrees
  FROM content_blobs cb
  LEFT JOIN (
        SELECT hash_sha256,
               COUNT(*) AS n,
               GROUP_CONCAT(DISTINCT source_table) AS tables
          FROM blob_references
         GROUP BY hash_sha256
  ) r ON r.hash_sha256 = cb.hash_sha256;

-- The indexes that make blob_references cheap enough to be a view
-- rather than a report. checkout_snapshots alone contributes 178,334
-- rows, so without one the grouped subquery above scans it in full on
-- every lookup.
--
-- Only the columns with no usable index already: file_contents and
-- vcs_working_state reach content_hash via their own keys, and
-- vcs_merge_files is tiny.
CREATE INDEX IF NOT EXISTS idx_checkout_snapshots_content_hash
    ON checkout_snapshots (content_hash);
CREATE INDEX IF NOT EXISTS idx_vcs_file_states_content_hash
    ON vcs_file_states (content_hash);
CREATE INDEX IF NOT EXISTS idx_vcs_file_states_old_content_hash
    ON vcs_file_states (old_content_hash);
CREATE INDEX IF NOT EXISTS idx_edit_intents_new_content_hash
    ON edit_intents (new_content_hash);
CREATE INDEX IF NOT EXISTS idx_deploy_stage_runs_input_hash
    ON deploy_stage_runs (input_hash);
CREATE INDEX IF NOT EXISTS idx_deploy_stage_runs_output_hash
    ON deploy_stage_runs (output_hash);
