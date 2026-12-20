-- Per-run Temple Agent capabilities.
--
-- The provider hook is useful UX and catches direct shell actions, but it
-- lives in the model's process.  This table lets TempleDB enforce authority
-- at its own CLI boundary for commands invoked by an agent run.
--
-- Only a SHA-256 hash is stored.  The bearer token exists only in the
-- provider process environment for the lifetime of one run.

CREATE TABLE IF NOT EXISTS agent_run_capabilities (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL UNIQUE
        REFERENCES agent_runs(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    policy TEXT NOT NULL
        CHECK (policy IN ('readonly', 'commit', 'publish', 'trusted')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_agent_run_capabilities_live
    ON agent_run_capabilities(token_hash, expires_at)
    WHERE revoked_at IS NULL;
