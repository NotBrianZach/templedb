-- Migration 157: drop two baseline rows the defeater work made obsolete
--
-- Found by baseline_rows_still_describe_reality immediately after the
-- claims fixes landed, which is that check working as designed: a
-- baseline row is a ratchet telling no_new_unmaintained_columns to stop
-- reporting a column, and it holds exactly as long as the row stays
-- accurate. Both of these stopped being accurate the moment the columns
-- acquired writers.
--
--   claim_evidence.evidence_hash  baselined 'all_null' on 2026-12-04,
--     reason "the 5th column of the evidence insert, filled from
--     ev.get(\"hash\") -- documented default None, and every caller takes
--     it". Doctor now passes a fingerprint of (status, issue_count,
--     sampled issues) with every InvariantCheck row, so phase 2 has a
--     baseline to detect evidence drift against. 91 rows carry one.
--
--   claim_evidence.role  baselined 'constant' on 2026-12-04, reason "no
--     caller passes a refuting role". undercut_claim is that caller. The
--     column now holds both of its CHECK-constrained values, which is
--     the first time since the table was created in migration 116.
--
-- Dropping the rows rather than re-baselining them with a new shape:
-- there is nothing left to accept. Both columns are maintained, so
-- no_new_unmaintained_columns should see them again and say nothing —
-- and if a future change silences either one, that is a regression this
-- ratchet should catch rather than something a stale row should hide.

DELETE FROM unmaintained_columns_baseline
 WHERE table_name = 'claim_evidence'
   AND column_name IN ('evidence_hash', 'role');
