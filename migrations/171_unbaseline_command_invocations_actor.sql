-- Migration 171: command_invocations.actor is no longer constant
--
-- Reported by baseline_rows_still_describe_reality. Migration 163
-- baselined the column as 'constant' at 37,801 rows, with the reason:
--
--     "constant because one person has ever run the CLI -- varies the
--      day a second actor does"
--
-- That day was 2026-12-26, though the second value is not a second
-- person. Four rows (var.export and env.var.get, two each) carry
-- 'unknown', the last fallback in invocation_log._actor(): they ran
-- with none of TEMPLEDB_AUTHOR, TEMPLEDB_ACTOR or USER set. So the
-- column now separates runs with a user environment from runs without
-- one, which is information.
--
-- Dropped rather than re-baselined: a column holding two values is not
-- a different shape of unmaintained. Nothing prunes this table, so the
-- 'unknown' rows stay and no_new_unmaintained_columns will not report
-- the column as constant again.
--
-- The sibling row for command_invocations.host is left alone. Every
-- invocation is still from one host, so it remains accurate.

DELETE FROM unmaintained_columns_baseline
 WHERE table_name = 'command_invocations'
   AND column_name = 'actor';
