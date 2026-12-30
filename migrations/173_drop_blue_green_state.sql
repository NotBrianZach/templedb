-- Migration 173: drop blue_green_state
--
-- Removed with `deploy bg` (docs/RELEASE_SPEC.md). The table held 0 rows on
-- 2026-12-29 and could not hold any: record_deploy(), the only writer that
-- inserted, had no caller.

DROP TABLE IF EXISTS blue_green_state;
