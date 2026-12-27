-- Migration 172: tool_calls.finished_at is maintained now
--
-- Reported by baseline_rows_still_describe_reality. Migration 123
-- baselined the column as 'all_null' at 8,453 rows, "pre-existing at
-- baseline; not triaged".
--
-- The writer existed all along: agent.store._record_tool_call_completed
-- sets status and finished_at on tool.completed / tool.failed. Those
-- events were not arriving, because the backend did not read tool
-- results out of Claude's user messages. Commit 44449F17314ECA3D
-- (2026-12-27) fixed that, and the first finished_at was written the
-- same day at 17:36:37 UTC. Every 'completed' and 'failed' row has one.
--
-- Dropped rather than re-baselined: the column is maintained, so there
-- is nothing left to accept. no_new_unmaintained_columns will not report
-- it in exchange, since that check only considers all-NULL columns and
-- fully populated constant ones.
--
-- Rows from before the fix keep status 'running' and a NULL finished_at.
-- They are not backfilled here: their finish time was never recorded.
--
-- The sibling rows for args_hash and result_hash are left alone. Both
-- columns are still all NULL, so those rows remain accurate.

DELETE FROM unmaintained_columns_baseline
 WHERE table_name = 'tool_calls'
   AND column_name = 'finished_at';
