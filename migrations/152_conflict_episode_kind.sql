-- Conflict episodes: generalise vcs_merges beyond branch merges.
--
-- Item D of reports/templedb-rust/dolt-insights-for-templedb-deep-dive,
-- and the schema half of its Insight 1. The §1.7 argument is to NOT add
-- the `vcs_conflicts` table the 2026-12-03 report proposed, because
-- that table already shipped on 2026-10-16 under another name:
-- `vcs_merges` + `vcs_merge_files` already carry the base/ours/theirs
-- triple, the resolution vocabulary (auto_merged / fast_forward /
-- conflict / resolved / taken_ours / taken_theirs / skipped), the
-- episode-level lifecycle (in_progress -> conflicted -> completed |
-- abandoned), and a plan_md for agent testimony. A second enum for
-- "settled" is how you get two spellings of it.
--
-- What is missing is only that the table assumes the episode is a
-- BRANCH merge. TempleDB's conflicts overwhelmingly are not: 0 branch
-- merges have ever happened, while `templedb commit <dir>`'s
-- _detect_conflicts has fired across 2,300+ edit intents and thrown
-- every one away -- the dict list it builds dies with the process, so
-- a retry loop re-detects, re-prints and re-aborts forever with no
-- record that anyone ever looked.
--
-- Three additions, and deliberately nothing else.

-- 1. What KIND of episode this is.
--
-- On the episode and not the file, because a file-set conflict and a
-- version skew are different episodes, whereas one episode's files can
-- legitimately mix dispositions.
--
-- source_branch / target_branch stay NOT NULL. For a non-merge episode
-- both are the current branch, which is true rather than a convenient
-- lie: an intent-ahead conflict really is between two writes to the
-- same branch.
ALTER TABLE vcs_merges ADD COLUMN kind TEXT NOT NULL
    DEFAULT 'branch_merge';

-- 2. The two values check 1 reports and has nowhere to put.
--
-- TEXT, not INTEGER, and that is not laziness. `_detect_conflicts`
-- builds two differently-shaped dicts: the version-skew branch puts
-- integers in (file_contents.version vs checkout_snapshots.version),
-- and the intent-ahead branch puts prose in ("workspace (stale)",
-- "DB (via intent #2318)"). Every caller only prints it. An INTEGER
-- column would force the intent-ahead branch to invent a number it
-- does not have.
ALTER TABLE vcs_merge_files ADD COLUMN your_version TEXT;
ALTER TABLE vcs_merge_files ADD COLUMN current_version TEXT;

-- 3. The index the "is anything unresolved?" gate wants.
--
-- Partial, on resolved_at IS NULL, because that is the only question
-- asked of it and the resolved rows accumulate forever. The commit
-- gate added in 3AB7A16553FB4406 currently answers this from
-- vcs_working_state; once _detect_conflicts opens episodes, the
-- authoritative answer is per-episode and this is the index for it.
CREATE INDEX IF NOT EXISTS vcs_merge_files_unresolved
    ON vcs_merge_files (merge_id) WHERE resolved_at IS NULL;

-- `detected_at` from the proposal is `created_at`, already present and
-- already defaulted. No column needed.
--
-- Not done here, deliberately: the report's §8 asks whether vcs_merges
-- should be renamed (vcs_conflict_episodes is more honest). Leaning no
-- for the reason §8 gives -- the table's own comments already
-- generalise -- and a rename costs a migration plus five command
-- names for no behavioural gain. Revisit if `kind != 'branch_merge'`
-- becomes the common case.
--
-- Also not done: a FK from vcs_merge_files.{base,ours,theirs}_hash to
-- content_blobs. §5 asks for "either a real FK with ON DELETE RESTRICT
-- or an explicit note that a GC must consult this table", and
-- 2D9FFF0F9E206782 did the second and better thing -- the three
-- columns are now in BlobCommands.BLOB_REFERENTS, in the
-- blob_references view, and covered by the classification test. A
-- RESTRICT FK would additionally make blob gc fail loudly instead of
-- skipping, which is worse: gc that refuses to run is gc nobody runs.
