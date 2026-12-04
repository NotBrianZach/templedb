-- 147_blob_refcount_rebackfill.sql
--
-- content_blobs.reference_count drifted high again, on 2 blobs, and the
-- route it took is one migration 127 did not close.
--
-- Measured 2026-12-04 (blob_refcount_is_accurate):
--     8e391a6a39f2  declared=2  actual=1   (file_contents row 37339)
--     8c880b1401ef  declared=2  actual=1   (file_contents row 37533)
-- Both over by exactly one, i.e. one file_contents row per blob was
-- removed without decrement_blob_reference firing.
--
-- 127 fixed the UPDATE hole (in-place content_hash rewrites, which the
-- INSERT/DELETE triggers never saw). What is left is removal by
-- referential action rather than by statement:
--
--     file_contents.file_id REFERENCES project_files(id) ON DELETE CASCADE
--
-- SQLite does not fire row triggers for rows deleted by a foreign-key
-- action unless `PRAGMA recursive_triggers` is ON, and that pragma
-- appears nowhere in this codebase, so it is at SQLite's default of
-- OFF. Deleting a project_files row therefore takes its file_contents
-- row with it and leaves the blob's counter one too high. Nothing in
-- src/ issues a bare `DELETE FROM file_contents` -- both that and
-- `INSERT OR REPLACE INTO file_contents` appear only under tests/ --
-- so the cascade is the only way a production row goes away, which is
-- why this shows up as a slow drip of two rows rather than a rout.
--
-- This migration only puts the counts back. Enabling recursive_triggers
-- would change trigger semantics for every table in the database and is
-- not a thing to do as a side effect of a counter repair; closing the
-- hole properly means either that pragma, chosen deliberately, or
-- decrementing explicitly wherever project_files rows are deleted.
-- Until then blob_refcount_is_accurate is the detector and this is the
-- repair, which is the arrangement 127 already documented for a column
-- it calls a cache.
--
-- Idempotent: recomputed from scratch, so re-running converges.
-- Deliberately the same statement as 127's backfill, verbatim, so a
-- grep for one finds the other.

UPDATE content_blobs
   SET reference_count = (
       SELECT COUNT(*) FROM file_contents fc
        WHERE fc.content_hash = content_blobs.hash_sha256
   );
