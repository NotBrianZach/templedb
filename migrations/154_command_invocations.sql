-- command_invocations: make the CLI visible to itself.
--
-- Measured 2026-12-11: of the 463 commands `admin schema` enumerates,
-- fewer than 20 leave any trace that they ran.
--
--   * graph_query_log  1,065 rows but only 9 distinct commands
--                      (graph.who-uses 889, graph.search 155, and the
--                      one stowaway graph.changes sibling
--                      deploy.changes). Added by migration 081 for
--                      frecency ranking, not for usage history, which
--                      is why it only covers the commands that needed
--                      ranking.
--   * audit_log        2,860 rows, 2,702 of them `get-secret`. The
--                      only non-secret actions in the whole table are
--                      two `edit-nix` and one `set-flake`, all from
--                      February. It is a secrets audit trail that got
--                      a generic name.
--   * tool_calls       88,298 rows, but those are AGENT tool names
--                      arriving from agent_events. args_hash is still
--                      the NULL placeholder its own comment describes.
--
-- So ~96% of the surface is invisible, and every usage-derived feature
-- is blocked on that rather than on the feature itself: you cannot
-- decay a hint for someone who has demonstrated competence, order help
-- by what they actually run, or find the messages that aren't working,
-- without first knowing what ran.
--
-- The point of writing it down is the DERIVED queries, not the log.
-- Two in particular motivated the column list:
--
--   repeat failures    same command + same error_kind, 3+ times, by
--                      actor. A message that keeps being hit is a
--                      message that isn't working. Needs error_kind
--                      separate from exit_code, because `exit 1` is
--                      the house style for every expected refusal and
--                      says nothing about which refusal.
--
--   corrective pairs   command X followed within ~60s by a known
--                      corrective Y -- `file set` -> `publish run`,
--                      `vcs commit` -> `vcs reset`, a system-switch
--                      re-run. Those are missing next-steps, and they
--                      are only findable if ordering within a session
--                      survives, hence session_id + started_at.
--
-- Deliberately NOT a span table. There is no finished_at: duration_ms
-- is recorded once, after the handler returns, by the one hook in
-- cli/core.py. A command that is killed mid-flight (OOM, SIGKILL)
-- therefore leaves no row at all rather than a half-open one. That is
-- the right trade here -- an open span would have to be reaped, and a
-- reaper for diagnostic telemetry is more moving parts than the
-- telemetry is worth. The known loss is bounded and named.

CREATE TABLE IF NOT EXISTS command_invocations (
    id           INTEGER PRIMARY KEY,

    -- Dotted path as the dispatcher resolved it, e.g. 'vcs.commit',
    -- 'deploy.fleet.network.list'. This is the RESOLVED key, not the
    -- user's argv: `nixos system-switch` and `nixos system switch` are
    -- different spellings of one handler (see docs/CLI_SURFACE.md on
    -- the 19 flat aliases) and recording the resolved key is what makes
    -- them aggregate. The cost is that the log cannot tell you which
    -- spelling someone typed; nothing needs that.
    command      TEXT NOT NULL,

    -- Non-default arguments as {dest: value}, REDACTED. See
    -- cli/invocation_log.py for the deny list -- secret values, file
    -- bodies and commit messages never land here. Values are truncated
    -- and the whole blob is capped, so this is a shape record ("was
    -- --force passed?", "which slug?") and not an argv archive.
    args_json    TEXT,

    project_slug TEXT,

    -- 0 on success. Handlers signal failure three different ways --
    -- returning non-zero, raising, and sys.exit() from deep inside
    -- get_project_or_exit -- and all three normalise to a number here.
    exit_code    INTEGER,

    -- Exception class name when the command raised, else NULL. The
    -- discriminator exit_code cannot be: every refusal is exit 1.
    error_kind   TEXT,

    duration_ms  INTEGER,

    actor        TEXT,
    host         TEXT,

    -- The vcs_sessions row, when one is resolvable. Nullable on
    -- purpose: most invocations have no session, and demanding one
    -- would make this table lie about who ran what (see CLAUDE.md on
    -- unowned edit trees).
    session_id   INTEGER,

    started_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- "what does this actor run, and how recently" -- the frecency shape
-- graph_frecency.py already uses against graph_query_log.
CREATE INDEX IF NOT EXISTS idx_command_invocations_command
    ON command_invocations(command, started_at);

-- Partial, because the failure queries are the point and successes are
-- ~99% of rows. Keeps the repeat-failure scan off the hot path.
CREATE INDEX IF NOT EXISTS idx_command_invocations_failures
    ON command_invocations(command, error_kind, started_at)
    WHERE exit_code IS NOT 0;

-- Ordering within a session, for the corrective-pair query.
CREATE INDEX IF NOT EXISTS idx_command_invocations_session
    ON command_invocations(session_id, started_at)
    WHERE session_id IS NOT NULL;
