-- 162: finish what 161 started -- backfill base_commit_id wherever it names
-- a commit the session itself made, not only where base == head.
--
-- 161 targeted `base_commit_id = head_commit_id`, the shape the F2 defect
-- produced for single-commit sessions, and took 87 rows to 6. But
-- `_check_session_bases_are_not_self_owned` asks a broader question: is
-- the base a commit THIS session made? A multi-commit session whose base
-- points at one of its own earlier (non-head) commits fails that test and
-- was left untouched -- 26 rows, measured after 161.
--
-- Same derivation: the fork point is the parent of the session's earliest
-- commit on the branch, which is by construction not the session's work.
--
-- On the source. The check's docstring argues the honest reconstruction
-- comes from vcs_commit_parents and is available only for sessions that
-- published. `vcs_commits.parent_commit_id` is the same fact: the two
-- agree on 1996 of 1996 rows where both are populated, zero
-- disagreements, measured 2026-12-15. It is additionally available for
-- unpublished sessions, which is the set 161 and this migration act on.
-- Not a looser source read optimistically -- the same source read from
-- the column instead of the table.
--
-- Rows whose earliest commit has no recorded parent are left alone and
-- keep failing the check. A fork point that cannot be derived should stay
-- visibly missing rather than be invented.

UPDATE vcs_session_heads AS sh
   SET base_commit_id = (
         SELECT vc.parent_commit_id
           FROM vcs_commits vc
          WHERE vc.id = (
                SELECT MIN(c.id)
                  FROM vcs_commits c
                 WHERE c.session_id = sh.session_id
                   AND c.branch_id  = sh.branch_id))
 WHERE EXISTS (
         SELECT 1 FROM vcs_commits bc
          WHERE bc.id = sh.base_commit_id
            AND bc.session_id = sh.session_id)
   AND (
         SELECT vc.parent_commit_id
           FROM vcs_commits vc
          WHERE vc.id = (
                SELECT MIN(c.id)
                  FROM vcs_commits c
                 WHERE c.session_id = sh.session_id
                   AND c.branch_id  = sh.branch_id)
       ) IS NOT NULL;
