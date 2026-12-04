-- 149_clear_leaked_credential_note.sql
--
-- agent_session_notes.scratch_org for session 282, written 2026-09-19,
-- held a plaintext credential: three lines reading "bza password for",
-- the e2e account address, and a 16-character password. It surfaced on
-- 2026-12-04 during the no_new_unmaintained_columns triage, because
-- that row is the only non-null value of scratch_org across all 119
-- rows -- which is to say a column nobody maintains was the only thing
-- holding it, and a constant-column audit was what found it.
--
-- The leaked value is already dead, confirmed before clearing rather
-- than assumed: the live BZA_TEST_PASSWORD secret is 22 characters and
-- hashes differently from the note's 16, and a single auth attempt
-- against the project's /auth/v1/token endpoint with the note's value
-- returned HTTP 400 invalid_credentials. So this is not a rotation,
-- it is removing a dead credential that still reads as a live one.
--
-- Scope of the exposure, for the record: agent_session_notes is
-- DB-only, so it was never in the published git mirrors. It IS in
-- every local backup under backups/ and in the offsite GCS copies, and
-- clearing the row here does not reach those. That is acceptable only
-- because the value no longer authenticates; a live credential would
-- have needed rotation first and this statement second.
--
-- The scratch field is cleared rather than the row deleted: session
-- 282's goal_org is real session history, and scratch_org is by
-- definition the throwaway half.

UPDATE agent_session_notes
   SET scratch_org = NULL,
       updated_at  = datetime('now')
 WHERE session_id = 282;
