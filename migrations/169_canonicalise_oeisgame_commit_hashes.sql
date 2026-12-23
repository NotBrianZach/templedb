-- Migration 169: canonicalise the commit hashes migration 126 could not
-- have reached, because they did not exist yet.
--
-- 126 gave `vcs_commits.commit_hash` one namespace -- uppercase native
-- ids -- and moved git SHAs to `git_commit_hash`, where a column had
-- been waiting for them all along. It cleaned 261 rows and left
-- `importer/git_history.py` writing `commit_hash=commit.hash`, which is
-- the line 126's own header names as the cause. So the data went bad
-- again the next time anybody imported history.
--
-- That happened on 2026-12-23: a `vcs import-history oeisgame` wrote 38
-- rows carrying a raw 40-char lowercase git SHA in the native-id
-- column with git_commit_hash NULL, and `commit_hash_is_canonical`
-- reported them. The writer is fixed as of commit 2420, so this is the
-- last backfill of its kind rather than the second of many.
--
-- ── Why this is a separate migration from 168 ───────────────────────
--
-- 168 rebuilt this same table two migrations ago and could have done
-- the rewrite inside its INSERT...SELECT for free. It deliberately did
-- not. Changing a constraint and changing 38 commit identities are
-- different kinds of act: the first is invisible to anyone reading
-- history, and the second rewrites values that reports, handoffs and
-- commit messages cite literally. 126 needed a mapping table to do it
-- safely; so does this. Folding it into a constraint change would have
-- buried an identity rewrite inside a schema note.
--
-- ── Measured before writing ─────────────────────────────────────────
--
-- The minted id is upper(substr(hash, 1, 16)), exactly 126's rule, so
-- the two migrations cannot disagree about what a native id derived
-- from a SHA looks like. Against live data:
--
--     38 rows to rewrite
--      0 collisions among the minted ids themselves
--      0 collisions against any existing commit_hash, in any project
--      0 collisions within oeisgame
--
-- and the hash appears by value in exactly two other places:
--
--     entities (Commit)                  38 rows  '<slug>/<hash>'
--     project_files.last_commit_hash     46 rows  (several files per commit)
--
-- nix_generations, report_implementations and sync_vcs_commits hold
-- none of these; the statements for them are kept anyway so the
-- migration is correct for any database, not just this one.
--
-- ── One table 126 did not cover ─────────────────────────────────────
--
-- `deployment_history.commit_hash` is not in 126's rewrite list. It
-- holds 52 hashes here and none of them is affected, so nothing is
-- broken today -- but the omission is latent rather than reasoned: the
-- first time a git-imported commit is deployed, 126's pattern would
-- rewrite the commit and leave the deployment pointing at a hash that
-- no longer exists. Covered here.
--
-- ── Re-runnable ─────────────────────────────────────────────────────
--
-- Every UPDATE keys off the map rather than off the live value, which
-- is 126's reason for building the map first: statement order stops
-- mattering and a second application is a no-op instead of minting an
-- id from an already-minted id (upper(substr('0E07C23CEEF8D3D7',1,16))
-- is itself, so even that would be harmless, but not for a 40-char
-- value that had already been shortened).

CREATE TABLE IF NOT EXISTS commit_hash_migration_169 (
    commit_id  INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL,
    old_hash   TEXT NOT NULL,
    new_hash   TEXT NOT NULL,
    kind       TEXT NOT NULL   -- 'git-sha', as 126 names it
);

INSERT OR IGNORE INTO commit_hash_migration_169
    (commit_id, project_id, old_hash, new_hash, kind)
SELECT id, project_id, commit_hash, upper(substr(commit_hash, 1, 16)),
       'git-sha'
  FROM vcs_commits
 WHERE length(commit_hash) = 40
   AND commit_hash <> upper(commit_hash);

-- Commit entities carry the hash inside external_ref as '<slug>/<hash>'.
UPDATE entities
   SET external_ref = (
       SELECT p.slug || '/' || m.new_hash
         FROM commit_hash_migration_169 m
         JOIN projects p ON p.id = m.project_id
        WHERE entities.external_ref = p.slug || '/' || m.old_hash)
 WHERE kind = 'Commit'
   AND EXISTS (
       SELECT 1 FROM commit_hash_migration_169 m
         JOIN projects p ON p.id = m.project_id
        WHERE entities.external_ref = p.slug || '/' || m.old_hash);

UPDATE project_files
   SET last_commit_hash = (SELECT m.new_hash FROM commit_hash_migration_169 m
                            WHERE m.old_hash = project_files.last_commit_hash)
 WHERE last_commit_hash IN (SELECT old_hash FROM commit_hash_migration_169);

UPDATE nix_generations
   SET commit_hash = (SELECT m.new_hash FROM commit_hash_migration_169 m
                       WHERE m.old_hash = nix_generations.commit_hash)
 WHERE commit_hash IN (SELECT old_hash FROM commit_hash_migration_169);

UPDATE report_implementations
   SET commit_hash = (SELECT m.new_hash FROM commit_hash_migration_169 m
                       WHERE m.old_hash = report_implementations.commit_hash)
 WHERE commit_hash IN (SELECT old_hash FROM commit_hash_migration_169);

-- The gap in 126, closed. See the note above.
UPDATE deployment_history
   SET commit_hash = (SELECT m.new_hash FROM commit_hash_migration_169 m
                       WHERE m.old_hash = deployment_history.commit_hash)
 WHERE commit_hash IN (SELECT old_hash FROM commit_hash_migration_169);

-- The CRDT shadow. vcs_commits has only an AFTER INSERT trigger, so an
-- UPDATE does not propagate and this has to be rewritten by hand.
UPDATE sync_vcs_commits
   SET commit_hash = (SELECT m.new_hash FROM commit_hash_migration_169 m
                       WHERE m.old_hash = sync_vcs_commits.commit_hash)
 WHERE commit_hash IN (SELECT old_hash FROM commit_hash_migration_169);

-- Last, the table itself. The raw SHA is not discarded -- it moves to
-- the column that exists for it, and `get_commit_by_hash` matches
-- EITHER column, so every reference to a lowercase SHA in a report,
-- handoff or commit message still resolves after this.
UPDATE vcs_commits
   SET git_commit_hash = (SELECT m.old_hash FROM commit_hash_migration_169 m
                           WHERE m.commit_id = vcs_commits.id
                             AND m.kind = 'git-sha'),
       commit_hash     = (SELECT m.new_hash FROM commit_hash_migration_169 m
                           WHERE m.commit_id = vcs_commits.id)
 WHERE id IN (SELECT commit_id FROM commit_hash_migration_169);
