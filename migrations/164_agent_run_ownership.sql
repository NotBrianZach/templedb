-- Migration 164: run ownership — who is actually driving this run.
--
-- `recover_interrupted_sessions` has always answered "was this run
-- orphaned by process death?" with `status = 'running'` and nothing
-- else. That inference is only sound when exactly one process can ever
-- own a run, which was true for as long as `ai agent serve` was stdio
-- and a session's owner was whoever had the pipe. Under the broker
-- (src/agent/broker.py) it is false: one AgentService outlives many
-- client connections, so a second client attaching to a genuinely
-- running session is indistinguishable from a crash — and
-- `AgentService.open_session` acted on that confusion, marking the
-- session and its newest run `interrupted` while the provider
-- subprocess carried on streaming into them.
--
-- The broker author saw half of this: ProtocolServer takes
-- `recover_on_start=False` precisely so that "recovering on every
-- client attach would incorrectly mark a live run interrupted" (its
-- own comment). But the recovery inside `open_session` runs on every
-- attach regardless of that flag, so the guard never bit. Measured on
-- an isolated store: DB session running -> interrupted, DB run running
-- -> interrupted, while the in-memory run stayed running. Two readers
-- of the same session then disagree about whether it is live, and the
-- one that loses is the DB — which is what the roster, `fleet` and
-- every out-of-process tool read.
--
-- So ownership stops being inferred and starts being recorded.
--
-- ── Why identity, not a lease ────────────────────────────────────────
--
-- The obvious shape is a lease: an expiry the owner renews on a timer,
-- and recovery takes anything expired. It is the wrong trade here. A
-- renewal timer is a second liveness mechanism that can disagree with
-- the first (the process either exists or it does not), and when they
-- disagree the lease loses — a provider blocked for 90s on a slow model
-- turn is alive, not dead, and a lease short enough to detect a crash
-- promptly is short enough to expire under that turn. The failure mode
-- is exactly the one being fixed: a live run marked interrupted.
--
-- Process identity needs no heartbeat and cannot expire under load:
--
--   owner_host       which machine. A broker must not recover another
--                    host's runs — it cannot see that host's /proc, and
--                    that host's own broker will recover them.
--   owner_pid        the process.
--   owner_pid_start  field 22 of /proc/<pid>/stat, the process's start
--                    time in clock ticks since boot. This is what makes
--                    the pid trustworthy: pids recycle, and a recycled
--                    pid would otherwise read as "owner still alive"
--                    forever, stranding the run as unrecoverable. Same
--                    reasoning as the note in
--                    project_db_holder_since_column_is_not_process_start
--                    — a bare pid is not an identity.
--
-- All three are written together at run creation, by `create_run`, so
-- none of them is a column waiting for a writer (which is what
-- no_new_unmaintained_columns would otherwise report, correctly).
--
-- ── Legacy rows ──────────────────────────────────────────────────────
--
-- Existing `agent_runs` rows keep NULL in all three, and NULL is read
-- as "unowned" — i.e. recoverable, the pre-migration behaviour. That is
-- deliberate: a run written before ownership existed genuinely has no
-- owner to probe, and the conservative answer for a stale `running` row
-- from a dead stdio server is still "interrupt it". No backfill, for
-- the reason migration 159 gives: inventing an owner for 1,100-odd
-- historical runs would assert something nobody observed.

ALTER TABLE agent_runs ADD COLUMN owner_host TEXT;
ALTER TABLE agent_runs ADD COLUMN owner_pid INTEGER;
ALTER TABLE agent_runs ADD COLUMN owner_pid_start TEXT;

-- Recovery's query is "running runs owned by this host", and the roster
-- joins runs per session constantly. Partial index: only live runs are
-- ever probed for ownership, and they are a tiny fraction of the table.
CREATE INDEX IF NOT EXISTS idx_agent_runs_owner
    ON agent_runs(owner_host, status)
    WHERE status = 'running';
