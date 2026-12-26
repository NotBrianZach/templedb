-- Migration 170: a reachable machine with nothing to compare against is
-- not an error.
--
-- `reconcile machine` diffs a probed host against its newest
-- nix_generations row. Generation scanning is local-only, so remote
-- hosts have no such row, and the probe recorded status='error' for a
-- machine that had answered over SSH and was perfectly healthy. The
-- daily run therefore reported zMothership3, and every row that is
-- merely another name for this host, as broken every day -- which is how
-- a real failure in the same list (vultr-woofs refusing the key) went
-- unread.
--
-- SQLite cannot alter a CHECK constraint, so the table is rebuilt.
-- Nothing holds a foreign key to it. The old rows that carry the exact
-- note this case wrote are reclassified: same event, right name. Every
-- other 'error' row is left alone.

PRAGMA foreign_keys=OFF;

CREATE TABLE reconcile_runs_new (
    id                INTEGER PRIMARY KEY,

    -- Which machine was probed
    machine_name      TEXT NOT NULL,

    -- Lifecycle timestamps
    ran_at            TEXT NOT NULL DEFAULT (datetime('now')),
    duration_ms       INTEGER,

    -- Outcome
    status            TEXT NOT NULL DEFAULT 'ok'
                        CHECK (status IN
                            ('ok', 'drift', 'unreachable', 'error',
                             'no_baseline')),

    -- SSH exit code if we got one (NULL = SSH didn't run or failed
    -- before returning). Handy for triaging "keys wrong" vs
    -- "host down" vs "unexpected exit".
    ssh_exit_code     INTEGER,

    -- If status='drift', the details as JSON: which of {toplevel,
    -- nixos_version, boot_id} disagreed and what the DB vs machine
    -- values were.
    drift_details_json TEXT,

    -- Who invoked the reconcile — TEMPLEDB_AUTHOR/USER env, or NULL
    -- for scheduled runs.
    ran_by            TEXT
);

INSERT INTO reconcile_runs_new
    (id, machine_name, ran_at, duration_ms, status, ssh_exit_code,
     drift_details_json, ran_by)
SELECT id, machine_name, ran_at, duration_ms,
       CASE WHEN status = 'error'
             AND drift_details_json =
                 '{"note": "no DB record for this machine"}'
            THEN 'no_baseline' ELSE status END,
       ssh_exit_code, drift_details_json, ran_by
  FROM reconcile_runs;

DROP TABLE reconcile_runs;
ALTER TABLE reconcile_runs_new RENAME TO reconcile_runs;

CREATE INDEX IF NOT EXISTS idx_reconcile_runs_machine_time
    ON reconcile_runs(machine_name, ran_at DESC);
CREATE INDEX IF NOT EXISTS idx_reconcile_runs_status
    ON reconcile_runs(status, ran_at DESC)
    WHERE status IN ('drift', 'unreachable', 'error');

PRAGMA foreign_keys=ON;
