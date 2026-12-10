-- 153: backfill report_implementations.report_id (and the project_slug
-- copy that is supposed to track the report's owner).
--
-- WHY THERE IS A SECOND BACKFILL. Migration 143 moved reports into the
-- `reports` table and populated `report_implementations.report_id` for
-- every row that existed at the time -- 87 of 87, which is the figure
-- `report_impls_reference_valid_reports` still quotes in its docstring.
-- What 143 did not do is teach the WRITERS to set the column. Both
-- inserts in src/cli/commands/entity.py omitted it, so the invariant was
-- green only for as long as nobody made a new link, and every link made
-- afterwards arrived already violating it.
--
-- Rows #88-#91 are the proof and the whole population of the problem:
-- four `confirmed` links written 2026-12-07, all four naming
-- `bza/the-triad-as-information-architecture-compression-search-pat`,
-- which has been `reports.id = 85` the entire time. Nothing was missing
-- except the write.
--
-- `entity.py` now resolves the report before inserting and refuses when
-- it cannot, so this file is the one-off repair rather than a recurring
-- sweep. It is still written to be idempotent and to be a no-op on a
-- database where the writer fix has always been present.
--
-- THE THREE report_path FORMS are all matched on purpose:
--   * `<project>/<slug>` -- what `reports list` prints and what every
--     row written since 143 carries.
--   * a bare `<slug>` -- what a person types.
--   * `reports/<date>-<name>.html` -- the historical on-disk path, which
--     is still the `report_path` on the rows 143 backfilled. Leaving it
--     out would make this migration unable to re-resolve exactly the
--     rows that demonstrate the column can be filled.
-- This mirrors `EntityCommands._resolve_report` deliberately; if one
-- gains a form the other should too.

UPDATE report_implementations
   SET report_id = (
           SELECT r.id
             FROM reports r
             JOIN projects p ON p.id = r.project_id
            WHERE p.slug || '/' || r.slug = report_implementations.report_path
               OR r.slug = report_implementations.report_path
               OR r.legacy_path = report_implementations.report_path
            LIMIT 1
       )
 WHERE report_id IS NULL
   AND EXISTS (
           SELECT 1
             FROM reports r
             JOIN projects p ON p.id = r.project_id
            WHERE p.slug || '/' || r.slug = report_implementations.report_path
               OR r.slug = report_implementations.report_path
               OR r.legacy_path = report_implementations.report_path
       );

-- Second half of the same check. `project_slug` is a denormalised copy of
-- the report's owning project, and the old writer filled it from the
-- COMMIT's project instead -- indistinguishable while a report only cites
-- its own project's commits, wrong the first time one does not. Only rows
-- that actually disagree are touched, so this is a no-op on a clean DB.
--
-- `IS NOT` rather than `<>` on purpose: a NULL project_slug must count as
-- disagreeing, and `<>` would silently skip it.
UPDATE report_implementations
   SET project_slug = (
           SELECT p.slug
             FROM reports r
             JOIN projects p ON p.id = r.project_id
            WHERE r.id = report_implementations.report_id
       )
 WHERE report_id IS NOT NULL
   AND project_slug IS NOT (
           SELECT p.slug
             FROM reports r
             JOIN projects p ON p.id = r.project_id
            WHERE r.id = report_implementations.report_id
       );
