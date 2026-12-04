-- 148_baseline_unmaintained_columns_1204.sql
--
-- no_new_unmaintained_columns was 30 issues red, which is the state
-- migration 123 exists to prevent: a wall that trains people to skip
-- the whole surface. Each of these was traced to the code that does or
-- does not write it, and 29 are accepted here with that finding as the
-- reason. The 30th is deliberately NOT baselined -- see the end.
--
-- Nothing is dropped. Every one of these columns is reachable from a
-- function signature that accepts it; the gap is callers, not schema,
-- and dropping them would mean changing those signatures too. That is a
-- separate decision from "stop reporting a known shape", which is all
-- the baseline is for.
--
-- ---------------------------------------------------------------
-- vcs_commit_metadata (19 of the 30), 712 rows
-- ---------------------------------------------------------------
--
-- One cause for all nineteen. VcsRepository.create_commit_metadata()
-- takes every one of these as an optional kwarg defaulting to None,
-- builds its INSERT from `if value is not None`, and no caller has ever
-- passed one. So the columns are addressable API surface for a
-- conventional-commits/review workflow that was never adopted: of the
-- table's 28 columns exactly three carry information (commit_id,
-- impact_level with 3 distinct values, ai_assisted with 2), three more
-- are sparse at 1 of 712 (change_type, scope, ai_tool -- which the
-- invariant correctly ignores), and the rest are these.

INSERT OR IGNORE INTO unmaintained_columns_baseline
    (table_name, column_name, shape, row_count_at_baseline, reason)
VALUES
 ('vcs_commit_metadata','intent','all_null',712,'create_commit_metadata() accepts it as an optional kwarg and inserts only non-None fields; no caller has ever passed one'),
 ('vcs_commit_metadata','breaking_change_description','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','migration_notes','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','related_issues','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','related_commits','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','related_prs','all_null',712,'not even in create_commit_metadata()''s field_map; reachable only through its **kwargs passthrough'),
 ('vcs_commit_metadata','affected_systems','all_null',712,'not in field_map; reachable only through **kwargs'),
 ('vcs_commit_metadata','risk_level','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','confidence_level','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','review_status','all_null',712,'as intent: optional kwarg, no caller passes it; no review workflow writes this table'),
 ('vcs_commit_metadata','reviewed_by','all_null',712,'no review workflow writes this table'),
 ('vcs_commit_metadata','reviewed_at','all_null',712,'no review workflow writes this table'),
 ('vcs_commit_metadata','test_coverage_change','all_null',712,'not in field_map; reachable only through **kwargs'),
 ('vcs_commit_metadata','refactor_reason','all_null',712,'not in field_map; reachable only through **kwargs'),
 ('vcs_commit_metadata','performance_impact','all_null',712,'not in field_map; reachable only through **kwargs'),
 ('vcs_commit_metadata','security_impact','all_null',712,'not in field_map; reachable only through **kwargs'),
 ('vcs_commit_metadata','tags','all_null',712,'as intent: optional kwarg, no caller passes it'),
 ('vcs_commit_metadata','categories','all_null',712,'not in field_map; reachable only through **kwargs'),
 -- The one constant in the group, and it is constant for a reason worth
 -- stating separately: the column carries a DEFAULT, and because
 -- create_commit_metadata omits None fields from the INSERT entirely,
 -- the default wins on every row. Nothing can ever write 1 without a
 -- caller passing is_breaking=True, so a diffstat or release-note
 -- reader trusting this column is confidently told "no breaking
 -- changes, 712 commits running".
 ('vcs_commit_metadata','is_breaking','constant',712,'DEFAULT 0 wins on every row: create_commit_metadata omits None fields, so the column is only ever written by the default'),

-- ---------------------------------------------------------------
-- claims / claim_evidence (6), 1859 and 7059 rows
-- ---------------------------------------------------------------
 -- project_id is the one here that is RIGHT rather than neglected: it
 -- is constant because one project has ever asserted a claim. Recorded
 -- as constant so that the day a second project does, the shape change
 -- resurfaces rather than being silently absorbed.
 ('claims','project_id','constant',1859,'constant 5 (templedb) because only one project has ever asserted a claim; correct, and will vary when a second does'),
 ('claims','host_name','all_null',1859,'claims_service.upsert accepts host_name but every caller omits it -- claims so far are project-scoped, not host-scoped'),
 ('claims','inputs_json','all_null',1859,'accepted by upsert and refreshed on conflict, never supplied by a caller'),
 ('claims','report_ref','all_null',1859,'COALESCE-preserved on upsert precisely so a later run cannot blank it, but no caller has ever set it'),
 ('claim_evidence','role','constant',7059,'the evidence API''s own default: claims_service documents {"role": "supports"} and reads ev.get("role", "supports"), and no caller passes a refuting role'),
 ('claim_evidence','evidence_hash','all_null',7059,'the 5th column of the evidence insert, filled from ev.get("hash") -- documented default None, and every caller takes it'),

-- ---------------------------------------------------------------
-- deployment_history (2), 502 rows
-- ---------------------------------------------------------------
 ('deployment_history','cathedral_checksum','all_null',502,'start_deployment() passes its deployment_hash argument straight into this column; every caller leaves it None because no deploy has gone through a cathedral package'),
 ('deployment_history','triggered_by','constant',502,'added later as `triggered_by TEXT DEFAULT ''manual''` and not named in start_deployment()''s INSERT, so every row takes the default'),

-- ---------------------------------------------------------------
-- file_dependencies (2 of 3), 576 rows
-- ---------------------------------------------------------------
 -- is_hard_dependency is constant by construction, not by neglect: the
 -- importer only inserts a dependency it resolved to an internal target
 -- file, and writes a literal 1 with the comment "Internal dependencies
 -- are hard dependencies". No code path can write 0, so a reader
 -- filtering on it is filtering on nothing.
 ('file_dependencies','is_hard_dependency','constant',576,'constant by construction: the importer inserts only dependencies resolved to an internal target and writes a literal 1; no path can write 0'),
 ('file_dependencies','notes','all_null',576,'not named in the importer''s INSERT and written by no other path');

-- ---------------------------------------------------------------
-- NOT baselined: file_dependencies.usage_context
-- ---------------------------------------------------------------
--
-- Left red on purpose. This one is not an accepted gap, it is a write
-- that does not land, and baselining it would retire the only thing
-- that noticed.
--
-- The importer is the single production writer of file_dependencies
-- (`graph who-uses "INSERT INTO file_dependencies"` finds only
-- src/importer/__init__.py and tests/), it names usage_context as the
-- 5th column, and it computes a value for every row it inserts:
--
--     usage_context = f"module: {dep.imported_module}"
--
-- Yet all 576 rows are NULL. The obvious explanation -- that the line
-- is newer than the rows -- does not hold: the rows are dated 2026-06
-- (125) and 2026-10 (451), and the snapshot of the importer from
-- 2026-10-07, before the October batch, already contains the
-- assignment. So the writer was in place and the column still came out
-- empty.
--
-- Unresolved without re-running an import against a scratch project,
-- which is the next step rather than a baseline row.
