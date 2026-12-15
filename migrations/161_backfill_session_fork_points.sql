-- 161: backfill vcs_session_heads.base_commit_id where it names the
-- session's own first commit instead of the commit it forked from.
--
-- The F2 defect (see the 2026-12-13 epistemic integrity audit) was that
-- `base_commit_id` was written from the branch head *after* the session's
-- first commit had already advanced it, so base == head == our own commit.
-- 87 of 115 rows still carry that value. Its consequence is not cosmetic:
-- publish_session_head's compare-and-swap reads base_commit_id, so a
-- session whose base is its own tip compares the shared head against
-- itself and the "has anyone else advanced?" guard never fires.
--
-- The true fork point is recoverable: it is the parent of the session's
-- earliest commit on that branch. Verified against the six sessions of the
-- 2026-12-14 self-improvement run, whose ordering is independently known
-- from their handoffs -- the recovered chain (2265 -> 2266 -> 2267 ->
-- 2269 -> 2273) reproduces the stage execution order exactly.
--
-- LIMITATION, deliberately not worked around: the derivation joins
-- vcs_commits.session_id, which `publish_session_head` clears on publish.
-- A session whose commits were already published therefore has no
-- recoverable fork point here and is left untouched rather than guessed
-- at. Rows this migration cannot derive keep base == head and remain
-- honestly wrong instead of being confidently fabricated.

UPDATE vcs_session_heads AS sh
   SET base_commit_id = (
         SELECT vc.parent_commit_id
           FROM vcs_commits vc
          WHERE vc.id = (
                SELECT MIN(c.id)
                  FROM vcs_commits c
                 WHERE c.session_id = sh.session_id
                   AND c.branch_id  = sh.branch_id))
 WHERE sh.base_commit_id = sh.head_commit_id
   AND (
         SELECT vc.parent_commit_id
           FROM vcs_commits vc
          WHERE vc.id = (
                SELECT MIN(c.id)
                  FROM vcs_commits c
                 WHERE c.session_id = sh.session_id
                   AND c.branch_id  = sh.branch_id)
       ) IS NOT NULL;
