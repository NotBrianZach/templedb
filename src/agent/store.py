"""AgentStore - database layer for Temple Agent.

Single writer pattern: all agent table mutations go through this module.
Uses db_utils for connection pooling and transactions.
"""
import json
import logging
import os
import re
import socket
import sqlite3
import time
import uuid
from datetime import datetime

from db_utils import (
    query_one, query_all, execute, execute_rowcount, transaction,
)
from agent.events import (
    SESSION_CREATED, RUN_STATUS_RUNNING, RUN_STATUS_COMPLETED,
    RUN_STATUS_INTERRUPTED, RUN_STATUS_FAILED, RUN_STATUS_CANCELLED,
)

_logger = logging.getLogger(__name__)


def _now():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


# --- Run ownership (migration 164) ---------------------------------
#
# A run's owner is a process identity, not a lease. See
# migrations/164_agent_run_ownership.sql for why a renewal timer is the
# wrong mechanism (it expires under a slow model turn and marks a live
# run dead, which is the bug being fixed).


def _pid_start_ticks(pid):
    """Return field 22 of /proc/PID/stat as a string, or None.

    The process's start time in clock ticks since boot. Pids recycle, so
    (pid, start) is an identity where a bare pid is only a guess — and a
    recycled pid reading as "owner still alive" would strand its run as
    permanently unrecoverable.

    `/proc` is the authority rather than `os.kill(pid, 0)`, matching the
    convention in entity.py's active_sessions_have_live_processes: kill
    raises EPERM for a live process owned by another user, which reads
    as "dead" for the wrong reason.

    The field is read by splitting on the LAST ')' because comm (field
    2) is parenthesised and may itself contain spaces or parens —
    splitting the line naively mis-indexes every field after it.
    """
    try:
        with open(f"/proc/{int(pid)}/stat", "r") as fh:
            raw = fh.read()
        fields = raw[raw.rindex(")") + 2:].split()
        # stat field 22 == index 19 after comm and state are consumed.
        return fields[19]
    except (OSError, ValueError, IndexError):
        return None


def current_owner():
    """Identity of this process, as stamped onto runs it starts."""
    pid = os.getpid()
    return {
        "owner_host": socket.gethostname(),
        "owner_pid": pid,
        "owner_pid_start": _pid_start_ticks(pid),
    }


def run_owner_is_live(run):
    """Is the process that started RUN still running?

    Three answers, and the distinction between the last two is the whole
    point:

      True   the owning process exists on this host with the same start
             time — the run is genuinely in flight and must not be
             touched.
      False  this host owns the row and the process is gone, or the row
             predates migration 164 and has no owner at all. Recoverable.
      False  ...but NOT for another host's runs: see below.

    A run owned by a DIFFERENT host returns True ("not mine to recover").
    This process cannot see that host's /proc, so it has no evidence of
    death, and the honest reading of no-evidence is "leave it alone" —
    that host's own broker recovers it on its next start. Guessing the
    other way lets any machine sharing this DB interrupt every other
    machine's live runs.
    """
    if not run:
        return False
    host = run["owner_host"] if "owner_host" in run.keys() else None
    pid = run["owner_pid"] if "owner_pid" in run.keys() else None
    start = run["owner_pid_start"] if "owner_pid_start" in run.keys() else None

    if not host or not pid:
        return False  # unowned / pre-164: recoverable
    if host != socket.gethostname():
        return True   # not ours to judge, so not ours to interrupt
    observed = _pid_start_ticks(pid)
    if observed is None:
        return False  # process gone
    if start and observed != start:
        return False  # pid recycled: a different process wears it now
    return True


def _retry_on_lock(fn, max_retries=3, base_delay=0.5):
    """Retry a DB operation on OperationalError (database locked).

    Uses exponential backoff. Prevents agent sessions from dying
    when the GUI or a parallel templedb process holds a brief write lock.
    """
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or attempt == max_retries:
                raise
            delay = base_delay * (2 ** attempt)
            _logger.warning(f"DB locked (attempt {attempt + 1}/{max_retries + 1}), retrying in {delay:.1f}s")
            time.sleep(delay)


# --- Providers ---

def get_provider(name):
    """Get provider by name."""
    return query_one("SELECT * FROM agent_providers WHERE name = ?", (name,))


def get_provider_by_id(provider_id):
    """Get provider by ID."""
    return query_one("SELECT * FROM agent_providers WHERE id = ?", (provider_id,))


def list_providers(enabled_only=True):
    """List all providers."""
    if enabled_only:
        return query_all("SELECT * FROM agent_providers WHERE enabled = 1 ORDER BY name")
    return query_all("SELECT * FROM agent_providers ORDER BY name")


# --- Sessions ---

def create_session(provider_name, project_id=None, title=None, model=None):
    """Create a new agent session. Returns the full session row."""
    provider = get_provider(provider_name)
    if not provider:
        raise ValueError(f"Unknown provider: {provider_name}")

    session_uuid = str(uuid.uuid4())
    now = _now()

    session_id = execute(
        """INSERT INTO agent_sessions
           (session_uuid, project_id, provider_id, title, status, model, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (session_uuid, project_id, provider["id"], title, SESSION_CREATED, model, now, now),
    )
    return get_session(session_id)


def get_session(session_id):
    """Get session by ID with provider info and project slug.

    project_slug is a LEFT JOIN because project_id is nullable (ON DELETE
    SET NULL, see migration 141). It is what `session.open` hands Emacs to
    label the session with, so a session opened by id alone can still say
    which project it is on.
    """
    return query_one(
        """SELECT s.*, p.name as provider_name, p.provider_kind, p.executable,
                  pr.slug AS project_slug
           FROM agent_sessions s
           JOIN agent_providers p ON s.provider_id = p.id
           LEFT JOIN projects pr ON s.project_id = pr.id
           WHERE s.id = ?""",
        (session_id,),
    )


def get_session_by_uuid(session_uuid):
    """Get session by UUID. Same columns as `get_session`."""
    return query_one(
        """SELECT s.*, p.name as provider_name, p.provider_kind, p.executable,
                  pr.slug AS project_slug
           FROM agent_sessions s
           JOIN agent_providers p ON s.provider_id = p.id
           LEFT JOIN projects pr ON s.project_id = pr.id
           WHERE s.session_uuid = ?""",
        (session_uuid,),
    )


def list_sessions(project_id=None, status=None, limit=50,
                  provider_id=None, min_msgs=0, newer_than_days=None):
    """List sessions with optional filters.

    Each result row includes msg_count and pending_asks (computed
    via LEFT JOINs). Filters:
      - project_id / status / provider_id: exact match
      - min_msgs: only rows with COALESCE(msg_count,0) >= N
      - newer_than_days: only rows with updated_at within last N days
    """
    sql = """SELECT s.*, p.name as provider_name,
                    COALESCE(m.msg_count, 0) as msg_count,
                    COALESCE(a.pending_asks, 0) as pending_asks
             FROM agent_sessions s
             JOIN agent_providers p ON s.provider_id = p.id
             LEFT JOIN (SELECT session_id, COUNT(*) as msg_count
                          FROM agent_messages GROUP BY session_id) m
                    ON m.session_id = s.id
             LEFT JOIN (SELECT session_id, COUNT(*) as pending_asks
                          FROM agent_pending_asks WHERE status='pending'
                          GROUP BY session_id) a
                    ON a.session_id = s.id
             WHERE 1=1"""
    params = []
    if project_id is not None:
        sql += " AND s.project_id = ?"
        params.append(project_id)
    if status:
        sql += " AND s.status = ?"
        params.append(status)
    if provider_id is not None:
        sql += " AND s.provider_id = ?"
        params.append(provider_id)
    if min_msgs and min_msgs > 0:
        sql += " AND COALESCE(m.msg_count, 0) >= ?"
        params.append(min_msgs)
    if newer_than_days and newer_than_days > 0:
        sql += " AND datetime(s.updated_at) >= datetime('now', ?)"
        params.append(f"-{int(newer_than_days)} days")
    sql += " ORDER BY s.updated_at DESC LIMIT ?"
    params.append(limit)
    return query_all(sql, tuple(params))


def update_session_status(session_id, status):
    """Update session status. Retries on lock to avoid losing state transitions."""
    _retry_on_lock(lambda: execute(
        "UPDATE agent_sessions SET status = ?, updated_at = ? WHERE id = ?",
        (status, _now(), session_id),
    ))


def update_session_external_id(session_id, external_session_id):
    """Store the provider's external session ID."""
    execute(
        "UPDATE agent_sessions SET external_session_id = ?, updated_at = ? WHERE id = ?",
        (external_session_id, _now(), session_id),
    )


def update_session_model(session_id, model):
    """Record the model a session is actually running on.

    `agent_sessions.model` is written at create time only when a caller
    passes one, which nothing did — the column was all-NULL across 560
    rows. It matters for a provider like `openrouter`, where "which model
    is this session?" has 469 possible answers and the provider's default
    can change under a config edit; without this, reopening a session
    would silently move it to a different model.
    """
    execute(
        "UPDATE agent_sessions SET model = ?, updated_at = ? WHERE id = ?",
        (model, _now(), session_id),
    )


def update_session_title(session_id, title):
    """Update session title (e.g., auto-generated from first message)."""
    execute(
        "UPDATE agent_sessions SET title = ?, updated_at = ? WHERE id = ?",
        (title, _now(), session_id),
    )


# --- Runs ---

def create_run(session_id):
    """Create a new run within a session. Returns the full run row.

    Stamps this process as the run's owner. A run that does not name its
    owner can only be recovered by guessing from `status`, and under the
    broker that guess marks live runs interrupted (migration 164).
    """
    now = _now()
    owner = current_owner()
    run_id = execute(
        """INSERT INTO agent_runs (session_id, status, started_at,
                                   owner_host, owner_pid, owner_pid_start)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (session_id, RUN_STATUS_RUNNING, now,
         owner["owner_host"], owner["owner_pid"], owner["owner_pid_start"]),
    )
    return query_one("SELECT * FROM agent_runs WHERE id = ?", (run_id,))


def complete_run(run_id, status=RUN_STATUS_COMPLETED, error_text=None):
    """Mark a run as completed/failed/interrupted. Retries on lock."""
    _retry_on_lock(lambda: execute(
        "UPDATE agent_runs SET status = ?, completed_at = ?, error_text = ? WHERE id = ?",
        (status, _now(), error_text, run_id),
    ))


def get_run(run_id):
    """Get run by ID."""
    return query_one("SELECT * FROM agent_runs WHERE id = ?", (run_id,))


def get_latest_run(session_id):
    """Get the most recent run for a session."""
    return query_one(
        "SELECT * FROM agent_runs WHERE session_id = ? ORDER BY id DESC LIMIT 1",
        (session_id,),
    )


def list_runs(session_id):
    """List all runs for a session."""
    return query_all(
        "SELECT * FROM agent_runs WHERE session_id = ? ORDER BY id",
        (session_id,),
    )


# --- Messages ---

def add_message(session_id, role, content_text, run_id=None, content_format="org"):
    """Add a message to a session. Auto-assigns sequence number. Returns message row."""
    now = _now()
    # Numbered inside the INSERT: reading the maximum first let two
    # threads take the same number, and one message was refused.
    msg_id = execute(
        """INSERT INTO agent_messages
           (session_id, run_id, sequence_number, role, content_text, content_format, created_at, updated_at)
           SELECT ?, ?, COALESCE(MAX(sequence_number), 0) + 1, ?, ?, ?, ?, ?
             FROM agent_messages WHERE session_id = ?""",
        (session_id, run_id, role, content_text, content_format, now, now,
         session_id),
    )
    return query_one("SELECT * FROM agent_messages WHERE id = ?", (msg_id,))


def update_message_content(message_id, content_text):
    """Update message content (for streaming accumulation).

    Retries on DB lock since this is called frequently during streaming
    and is most likely to collide with GUI or parallel templedb writes.
    """
    _retry_on_lock(lambda: execute(
        "UPDATE agent_messages SET content_text = ?, updated_at = ? WHERE id = ?",
        (content_text, _now(), message_id),
    ))


def get_messages(session_id, limit=200):
    """Get messages for a session in order."""
    return query_all(
        """SELECT * FROM agent_messages
           WHERE session_id = ?
           ORDER BY sequence_number
           LIMIT ?""",
        (session_id, limit),
    )


def get_message(message_id):
    """Get a single message by ID."""
    return query_one("SELECT * FROM agent_messages WHERE id = ?", (message_id,))


def discard_incomplete_assistant_tail(session_id):
    """Drop a trailing assistant row left behind by a run that never
    finished — empty placeholder or truncated mid-sentence reply.

    `send_message` inserts an empty assistant placeholder *before* calling
    the provider, then streams text into it. So a dead run leaves one of
    two wrecks as the tail:

      - no content at all, if the provider died before emitting (expired
        OAuth, killed process);
      - a partial sentence, if it was killed mid-stream.

    Both have to go before a resume rather than merely being tolerated:
    the history handed to the provider is built from `get_messages`, so
    either would be replayed as a malformed final assistant turn.
    Removing it restores the pending-user-turn tail that `resume_run`
    already knows how to handle.

    This does delete content in the truncated case. That is the intent —
    a half-written reply from a process that no longer exists has no
    reader and no value, and keeping it is what made sessions 308 and 286
    look answered when they were not. The run row and its events survive,
    so the attempt is still in the history.

    Deliberately narrow: only the tail, only an assistant row, and only
    when its run did not reach `completed`. It cannot touch a finished
    answer. Returns the number of rows removed (0 or 1).
    """
    return execute_rowcount(
        """DELETE FROM agent_messages
            WHERE id = (SELECT id FROM agent_messages
                         WHERE session_id = ?
                         ORDER BY sequence_number DESC LIMIT 1)
              AND role = 'assistant'
              -- Mirrors `_row_resumable` exactly, including its treatment
              -- of a NULL run_id as "trust the text": a tail with content
              -- and no run attached is pre-run_id history, not a wreck.
              AND (COALESCE(TRIM(content_text), '') = ''
                   OR (run_id IS NOT NULL
                       AND COALESCE((SELECT r.status FROM agent_runs r
                                      WHERE r.id = agent_messages.run_id),
                                    '') <> ?))""",
        (session_id, RUN_STATUS_COMPLETED),
    )


# --- Events ---

def add_event(run_id, event_type, summary=None, payload=None, raw_payload=None):
    """Add an event to a run. Auto-assigns sequence number. Returns event row.

    Retries on DB lock since events stream in rapidly during agent runs.

    Phase 3 side effect: for tool.* events, also updates the tool_calls
    table (migration 094). Previously tool_calls was populated only via
    the migration's one-time backfill; this closes the extraction loop
    so new tool invocations become first-class span rows without a
    periodic re-ingest. See docs/ENTITY_GRAPH_DESIGN.md for the
    span-as-first-class-relation framing.

    Failures inside the tool_calls path are swallowed — they must not
    break event ingestion. The graph will just be missing a row until
    the next `templedb ingest agent` sweep.
    """
    def _do():
        row = query_one("SELECT last_event_sequence FROM agent_runs WHERE id = ?", (run_id,))
        if not row:
            raise ValueError(f"Run {run_id} not found")

        seq = row["last_event_sequence"] + 1

        payload_json = json.dumps(payload) if payload else None
        raw_json = json.dumps(raw_payload) if raw_payload else None

        event_id = execute(
            """INSERT INTO agent_events
               (run_id, sequence_number, event_type, summary, payload_json, raw_payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_id, seq, event_type, summary, payload_json, raw_json, _now()),
        )

        # Update run's sequence counter. Must commit: nothing below does
        # for a non-tool event, and an uncommitted UPDATE holds the
        # database's one write lock. After run.started that lasted until
        # Claude's first output, blocking every other agent's writes.
        execute(
            "UPDATE agent_runs SET last_event_sequence = ? WHERE id = ?",
            (seq, run_id),
        )

        # Best-effort tool_calls integration.
        try:
            if event_type == 'tool.started':
                _record_tool_call_started(run_id, event_id, payload)
            elif event_type == 'tool.completed':
                _record_tool_call_completed(run_id)
            elif event_type == 'tool.failed':
                _record_tool_call_completed(run_id, failed=True)
        except Exception:
            # Non-fatal — event write is the primary op.
            pass

        return query_one("SELECT * FROM agent_events WHERE id = ?", (event_id,))

    return _retry_on_lock(_do)


def _record_tool_call_started(run_id, event_id, payload):
    """Insert a tool_calls row with status='running' when tool.started
    fires. Called from add_event as a side effect."""
    tool_name = (payload or {}).get('tool_name', 'unknown')
    run = query_one(
        "SELECT session_id FROM agent_runs WHERE id = ?", (run_id,),
    )
    session_id = run['session_id'] if run else None
    execute(
        """INSERT INTO tool_calls
               (run_id, session_id, tool_name, started_at,
                status, source_event_id)
             VALUES (?, ?, ?, datetime('now'), 'running', ?)""",
        (run_id, session_id, tool_name, event_id),
    )


def _record_tool_call_completed(run_id, failed=False):
    """Close out the most recent 'running' tool_call for this run.

    Heuristic: tool.completed doesn't carry which specific tool.started
    it closes (payload is minimal per the observed live data), so
    'most recent running in this run' is the honest approximation.
    Correct in practice for sequential tool invocations, which is
    what Claude Code produces."""
    execute(
        """UPDATE tool_calls
              SET status = ?,
                  finished_at = datetime('now')
            WHERE id = (SELECT id FROM tool_calls
                         WHERE run_id = ? AND status = 'running'
                         ORDER BY started_at DESC LIMIT 1)""",
        ('failed' if failed else 'completed', run_id),
    )


def get_events_since(run_id, since_sequence=0, limit=500):
    """Get events for a run after a given sequence number."""
    return query_all(
        """SELECT * FROM agent_events
           WHERE run_id = ? AND sequence_number > ?
           ORDER BY sequence_number
           LIMIT ?""",
        (run_id, since_sequence, limit),
    )


def get_all_run_events(run_id):
    """Get all events for a run."""
    return query_all(
        "SELECT * FROM agent_events WHERE run_id = ? ORDER BY sequence_number",
        (run_id,),
    )


# --- Session Notes ---

def get_notes(session_id):
    """Get session notes."""
    return query_one("SELECT * FROM agent_session_notes WHERE session_id = ?", (session_id,))


def set_notes(session_id, goal_org=None, notes_org=None, scratch_org=None):
    """Create or update session notes."""
    existing = get_notes(session_id)
    now = _now()
    if existing:
        parts = []
        params = []
        if goal_org is not None:
            parts.append("goal_org = ?")
            params.append(goal_org)
        if notes_org is not None:
            parts.append("notes_org = ?")
            params.append(notes_org)
        if scratch_org is not None:
            parts.append("scratch_org = ?")
            params.append(scratch_org)
        if parts:
            parts.append("updated_at = ?")
            params.append(now)
            params.append(session_id)
            execute(f"UPDATE agent_session_notes SET {', '.join(parts)} WHERE session_id = ?",
                    tuple(params))
    else:
        execute(
            """INSERT INTO agent_session_notes (session_id, goal_org, notes_org, scratch_org, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (session_id, goal_org, notes_org, scratch_org, now),
        )
    return get_notes(session_id)


# --- Session Sections (Phase D: agent-writable sections) ---
# Entries are stored one row per (session, section, entry_id) with the
# entry body as a JSON blob. get_sections rehydrates the whole graph
# into a dict keyed by section name → list of entry dicts, ordered by
# creation time. This matches the shape Emacs expects on session.open.

def get_sections(session_id):
    """Return sections state as {section_name: [entry_dict, ...]}.
    Entries are ordered by insertion time (created_at, then id)."""
    rows = query_all(
        """SELECT section, entry_id, entry_json, created_at
             FROM agent_session_sections
            WHERE session_id = ?
            ORDER BY created_at, id""",
        (session_id,),
    )
    out = {}
    for row in rows:
        try:
            entry = json.loads(row["entry_json"])
        except (ValueError, TypeError):
            entry = {}
        entry.setdefault("id", row["entry_id"])
        out.setdefault(row["section"], []).append(entry)
    return out


def search_sections_across_sessions(query, section=None,
                                    project_slug=None, limit=50):
    """Substring-search across every session's agent_session_sections.
    Returns a list of {session_id, project_slug, section, entry_id,
    entry, created_at, session_created_at}, oldest-first.

    QUERY: substring matched against the entry's JSON text
        (case-insensitive). Empty QUERY returns most-recent entries.
    SECTION: if provided, restricts to that section id
        (findings/todo/open-questions/dynamic:NAME).
    PROJECT_SLUG: if provided, restricts to sessions whose project
        matches this slug. When None, includes every session.
    LIMIT: cap on rows returned.

    Backs `templedb_agent_search_findings` and friends. Read-only;
    no retry-on-lock needed."""
    where = ["1=1"]
    params = []
    if section:
        where.append("s.section = ?")
        params.append(section)
    if query:
        where.append("LOWER(s.entry_json) LIKE ?")
        params.append("%" + query.lower() + "%")
    if project_slug:
        where.append("p.slug = ?")
        params.append(project_slug)
    params.append(int(limit))
    rows = query_all(
        f"""SELECT s.session_id       AS session_id,
                   p.slug             AS project_slug,
                   s.section          AS section,
                   s.entry_id         AS entry_id,
                   s.entry_json       AS entry_json,
                   s.created_at       AS created_at,
                   sess.created_at    AS session_created_at
              FROM agent_session_sections s
              JOIN agent_sessions sess ON sess.id = s.session_id
              LEFT JOIN projects p ON p.id = sess.project_id
             WHERE {' AND '.join(where)}
             ORDER BY s.created_at DESC
             LIMIT ?""",
        tuple(params),
    )
    out = []
    for r in rows:
        try:
            entry = json.loads(r["entry_json"])
        except (ValueError, TypeError):
            entry = {}
        entry.setdefault("id", r["entry_id"])
        out.append({
            "session_id": r["session_id"],
            "project_slug": r["project_slug"],
            "section": r["section"],
            "entry_id": r["entry_id"],
            "entry": entry,
            "created_at": r["created_at"],
            "session_created_at": r["session_created_at"],
        })
    return out


def upsert_section_entry(session_id, section, entry_id, entry_dict):
    """Insert or replace the entry (session, section, entry_id).
    entry_dict is stored as JSON; :id is kept in the entry_id column
    for indexing but also mirrored inside the JSON payload for convenience.

    Wrapped in `_retry_on_lock` because MCP tools invoke this from
    subprocess writers that race against the agent service, the GUI, and
    any parallel templedb activity. Without retry, four rapid-fire
    `templedb_agent_*` calls from Claude reliably lose the lock race and
    return `database is locked` to the model."""
    payload = dict(entry_dict)
    payload["id"] = entry_id
    now = _now()
    _retry_on_lock(lambda: execute(
        """INSERT INTO agent_session_sections
               (session_id, section, entry_id, entry_json, created_at, updated_at)
             VALUES (?, ?, ?, ?, ?, ?)
             ON CONFLICT(session_id, section, entry_id) DO UPDATE SET
               entry_json = excluded.entry_json,
               updated_at = excluded.updated_at""",
        (session_id, section, entry_id, json.dumps(payload), now, now),
    ))
    return payload


def merge_section_entry(session_id, section, entry_id, updates):
    """Merge UPDATES (a dict) into the existing entry's JSON body.
    Creates the row if missing (with just the updates)."""
    row = query_one(
        """SELECT entry_json FROM agent_session_sections
            WHERE session_id = ? AND section = ? AND entry_id = ?""",
        (session_id, section, entry_id),
    )
    if row:
        try:
            existing = json.loads(row["entry_json"])
        except (ValueError, TypeError):
            existing = {}
    else:
        existing = {}
    existing.update(updates)
    # upsert_section_entry already retries.
    return upsert_section_entry(session_id, section, entry_id, existing)


def set_todo_done(session_id, entry_id, done=True):
    """Close (or reopen) one existing todo on the user's behalf.

    Returns 'changed', 'unchanged', or 'missing'. Unlike
    `merge_section_entry`, a wrong id is reported and never creates a
    row: the ids here are typed or read from a file, not handed out by
    the call that made the entry.

    A close is announced both ways: a pending event updates the session's
    Emacs buffer if it is open, and the user-edit log tells the agent on
    its next turn that the user did this.
    """
    row = query_one(
        """SELECT entry_json FROM agent_session_sections
            WHERE session_id = ? AND section = 'todo' AND entry_id = ?""",
        (session_id, entry_id),
    )
    if not row:
        return "missing"
    before = json.loads(row["entry_json"])
    if bool(before.get("done")) == done:
        return "unchanged"
    merge_section_entry(session_id, "todo", entry_id, {"done": done})
    if done:
        create_pending_event(session_id, "agent.section.todo.done",
                             {"id": entry_id})
        log_user_edit(session_id, "todo", entry_id, "marked_done", before)
    else:
        log_user_edit(session_id, "todo", entry_id, "edited", before)
    return "changed"


def remove_section_entry(session_id, section, entry_id):
    """Delete a single entry. Returns rows affected.

    `execute_rowcount`, not `execute`: the latter returns lastrowid, so
    the docstring above was false and a caller asking "did that entry
    exist?" got a truthy answer either way. No caller read the value
    until `templedb_agent_finding_remove` needed exactly that, to tell
    "retracted" apart from "there is no such finding, you are retracting
    a hallucinated id".

    This is also the single chokepoint for retraction: both the MCP tool
    and the Emacs "the user deleted it" path arrive here, so a finding
    that was promoted into a claim (migration 166) has its defeater
    attached from here rather than from either caller separately.

    The import is lazy and the call is best-effort, matching how
    claims_service is reached everywhere else. A store module reaching
    up into services is the wrong direction in general; the alternative
    was duplicating the hook in both callers, where the next caller
    would forget it and a retracted finding would silently keep
    supporting a claim. Promotion is rare, so the lookup costs one
    indexed hit on the normal path.
    """
    removed = _retry_on_lock(lambda: execute_rowcount(
        """DELETE FROM agent_session_sections
            WHERE session_id = ? AND section = ? AND entry_id = ?""",
        (session_id, section, entry_id),
    ))
    if removed and section == "findings":
        try:
            from services import finding_promotion
            finding_promotion.on_finding_retracted(session_id, entry_id)
        except Exception as e:
            # Louder than a debug line, for the reason test_runner gives
            # about its own defeater path: failing to attach a defeater
            # leaves a claim resting on a finding its author has just
            # withdrawn, and that failure is invisible from the outside.
            _logger.warning(
                "finding %s/%s was retracted but its promoted claim(s) were "
                "not undercut: %s", session_id, entry_id, e)
    return removed


def remove_section(session_id, section):
    """Delete every entry in SECTION. Used for dynamic-section clear."""
    return _retry_on_lock(lambda: execute(
        """DELETE FROM agent_session_sections
            WHERE session_id = ? AND section = ?""",
        (session_id, section),
    ))


# --- Pending events (MCP tool → agent-service poll → Emacs) ---
# Same transport idea as agent_pending_asks, but one-way. MCP tool
# inserts a row; the service's poll loop forwards it to Emacs and
# stamps dispatched_at. See migration 084 for the schema.

def create_pending_event(session_id, event_type, payload, summary=None):
    """Enqueue an outbound event for the agent's Emacs stdio.

    Wrapped in `_retry_on_lock` — see `upsert_section_entry` for
    rationale (MCP tools call these back-to-back from subprocess
    writers)."""
    _retry_on_lock(lambda: execute(
        """INSERT INTO agent_pending_events
               (session_id, event_type, payload_json, summary)
             VALUES (?, ?, ?, ?)""",
        (session_id, event_type, json.dumps(payload or {}), summary),
    ))


PENDING_EVENT_TTL_DAYS = 7
PENDING_EVENT_MAX_BATCH = 500


def undispatched_pending_events_for_session(session_id,
                                            ttl_days=PENDING_EVENT_TTL_DAYS,
                                            limit=PENDING_EVENT_MAX_BATCH):
    """Return not-yet-forwarded events for SESSION_ID, oldest first.

    TTL_DAYS: events older than this are treated as abandoned and
        skipped — happens when Emacs was closed for a long time and
        the poll loop would otherwise replay a week of stale
        `agent.section.*.add` events when the session reopens.
    LIMIT: cap on rows returned per call. The poll loop calls this
        repeatedly; capping the batch means one giant backlog
        doesn't stall the loop or blow memory. Newer events are
        preferred over ancient ones once the cap is reached.

    Related GC: `gc_dispatched_pending_events` (called on session
    close) hard-deletes dispatched rows; TTL only *hides* rows
    from the read path so they can be inspected in the DB for
    debugging."""
    return query_all(
        """SELECT id, event_type, payload_json, summary, created_at
             FROM agent_pending_events
            WHERE session_id = ?
              AND dispatched_at IS NULL
              AND created_at >= datetime('now', ?)
            ORDER BY id
            LIMIT ?""",
        (session_id, f"-{int(ttl_days)} days", int(limit)),
    )


def gc_dispatched_pending_events(session_id=None,
                                 older_than_days=PENDING_EVENT_TTL_DAYS):
    """Hard-delete dispatched pending events. Called on session close
    (per-session) and by admin GC (whole DB). Also sweeps
    undispatched events older than TTL — those are truly abandoned
    (Emacs never came back to consume them) and would otherwise
    bloat the table forever.

    Returns rows deleted."""
    if session_id is not None:
        return _retry_on_lock(lambda: execute(
            """DELETE FROM agent_pending_events
                WHERE session_id = ?
                  AND (dispatched_at IS NOT NULL
                       OR created_at < datetime('now', ?))""",
            (session_id, f"-{int(older_than_days)} days"),
        ))
    return _retry_on_lock(lambda: execute(
        """DELETE FROM agent_pending_events
            WHERE dispatched_at IS NOT NULL
               OR created_at < datetime('now', ?)""",
        (f"-{int(older_than_days)} days",),
    ))


def mark_pending_event_dispatched(event_id):
    """Called from the agent service poll loop after successful emit.
    Retry-wrapped because the poll loop runs continuously and would
    otherwise choke on a transient lock and re-emit the same event."""
    _retry_on_lock(lambda: execute(
        """UPDATE agent_pending_events SET dispatched_at = ?
            WHERE id = ?""",
        (_now(), event_id),
    ))


# --- User edits to agent state (reverse channel, migration 085) ---
# Logged when Emacs tells us the user removed / edited / promoted an
# agent-owned entry. Consumed on the next message.send so the agent
# sees a compact system note about what changed since its last turn.

def log_user_edit(session_id, section, entry_id, action, before=None):
    """Record one user edit to agent-owned state.
    action: 'removed' | 'marked_done' | 'edited' | 'promoted' | 'section_cleared'
    before: optional dict — snapshot of entry pre-edit, stored as JSON."""
    _retry_on_lock(lambda: execute(
        """INSERT INTO agent_user_edits
               (session_id, section, entry_id, action, before_json)
             VALUES (?, ?, ?, ?, ?)""",
        (session_id, section, entry_id, action,
         json.dumps(before) if before is not None else None),
    ))


def unconsumed_user_edits(session_id):
    """Return user edits for SESSION_ID that haven't been surfaced to
    the agent yet, oldest first."""
    return query_all(
        """SELECT id, section, entry_id, action, before_json, created_at
             FROM agent_user_edits
            WHERE session_id = ? AND consumed_at IS NULL
            ORDER BY id""",
        (session_id,),
    )


def mark_user_edits_consumed(session_id):
    """Stamp every unconsumed edit for SESSION_ID as consumed. Called
    right after we prepend the digest to a message.send content."""
    _retry_on_lock(lambda: execute(
        """UPDATE agent_user_edits SET consumed_at = ?
            WHERE session_id = ? AND consumed_at IS NULL""",
        (_now(), session_id),
    ))


# --- Work Log ---

def create_work_log_entry(session_id, run_id, status="completed", stats=None):
    """Auto-generate a work log entry from a completed run.

    Extracts the user message, tool usage summary, files touched,
    and assistant response preview from the run's events and messages.
    """
    session = get_session(session_id)
    if not session:
        return None

    stats = stats or {}
    messages = get_messages(session_id)
    events = get_all_run_events(run_id) if run_id else []

    # Find the user message that triggered this run
    user_msg = ""
    for m in reversed(messages):
        if m["role"] == "user":
            user_msg = m["content_text"]
            break

    # Find the assistant response
    assistant_text = ""
    for m in reversed(messages):
        if m["role"] == "assistant" and m.get("run_id") == run_id:
            assistant_text = m["content_text"]
            break
    if not assistant_text:
        # Fallback: last assistant message
        for m in reversed(messages):
            if m["role"] == "assistant" and m["content_text"]:
                assistant_text = m["content_text"]
                break

    # Extract tool usage from events
    tools_used = set()
    files_read = set()
    files_modified = set()
    commands_run = []

    for evt in events:
        etype = evt.get("event_type", "")
        payload = evt.get("payload_json")
        if payload:
            try:
                data = json.loads(payload) if isinstance(payload, str) else payload
            except (json.JSONDecodeError, TypeError):
                data = {}
        else:
            data = {}

        tool_name = data.get("tool_name", "")
        tool_input = data.get("tool_input", "")

        if etype in ("tool.started", "tool.completed"):
            if tool_name:
                tools_used.add(tool_name)

            if tool_name in ("Read", "read") and tool_input:
                # Extract file path from input
                for line in tool_input.split("\n"):
                    line = line.strip()
                    if line and not line.startswith("offset") and not line.startswith("limit"):
                        files_read.add(line)

            if tool_name in ("Edit", "edit", "Write", "write") and tool_input:
                path = tool_input.split("\n")[0].strip() if tool_input else ""
                if path and not path.startswith("-") and not path.startswith("+"):
                    files_modified.add(path)

            if tool_name in ("Bash", "bash") and tool_input:
                commands_run.append(tool_input[:200])

    # Build summary
    summary_parts = []
    if tools_used:
        summary_parts.append(f"Tools: {', '.join(sorted(tools_used))}")
    if files_modified:
        summary_parts.append(f"Modified: {', '.join(sorted(files_modified)[:5])}")
    if files_read:
        summary_parts.append(f"Read: {len(files_read)} files")
    summary = "; ".join(summary_parts) if summary_parts else "No tools used"

    now = _now()
    entry_id = execute(
        """INSERT INTO agent_work_log
           (session_id, run_id, project_id, user_message, summary,
            tools_used, files_read, files_modified, commands_run,
            assistant_response_preview, status,
            cost_usd, input_tokens, output_tokens, duration_ms, num_turns,
            created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (session_id, run_id, session.get("project_id"),
         user_msg[:1000], summary,
         json.dumps(sorted(tools_used)),
         json.dumps(sorted(files_read)[:20]),
         json.dumps(sorted(files_modified)[:20]),
         json.dumps(commands_run[:10]),
         assistant_text[:500], status,
         stats.get("cost_usd"), stats.get("input_tokens"),
         stats.get("output_tokens"), stats.get("duration_ms"),
         stats.get("turns"),
         now),
    )
    return entry_id


def get_work_log(project_id=None, limit=50):
    """Get work log entries, optionally filtered by project."""
    if project_id:
        return query_all(
            """SELECT wl.*, s.title as session_title, p.slug as project_slug
               FROM agent_work_log wl
               LEFT JOIN agent_sessions s ON wl.session_id = s.id
               LEFT JOIN projects p ON wl.project_id = p.id
               WHERE wl.project_id = ?
               ORDER BY wl.created_at DESC LIMIT ?""",
            (project_id, limit))
    return query_all(
        """SELECT wl.*, s.title as session_title, p.slug as project_slug
           FROM agent_work_log wl
           LEFT JOIN agent_sessions s ON wl.session_id = s.id
           LEFT JOIN projects p ON wl.project_id = p.id
           ORDER BY wl.created_at DESC LIMIT ?""",
        (limit,))


# --- Recovery ---

def recover_interrupted_sessions():
    """Find sessions that were running when their owning process died.

    Mark their runs as interrupted and sessions as interrupted. Returns
    the list of recovered session IDs.

    `status = 'running'` alone used to be the whole test, which read
    every live run as orphaned. That was sound while one stdio process
    owned every run it could see, and stopped being sound with the
    broker: recovery now has to ask whether the run's *owner* is gone,
    not whether the run looks busy. `run_owner_is_live` answers that
    from process identity, and declines to judge another host's runs at
    all (migration 164).

    Still safe to call on every process start, which is the point —
    the broker calls it once in `start()` and clients never do.
    """
    candidates = query_all(
        "SELECT * FROM agent_runs WHERE status = ?",
        (RUN_STATUS_RUNNING,),
    )
    recovered = set()
    for run in candidates:
        if run_owner_is_live(run):
            continue
        complete_run(run["id"], status=RUN_STATUS_INTERRUPTED,
                     error_text="Process terminated unexpectedly")
        update_session_status(run["session_id"], "interrupted")
        recovered.add(run["session_id"])
    return list(recovered)


# --- Fork ---

def fork_session(source_session_id, new_provider_name=None):
    """Fork a session: create a new session with copies of all messages.

    Returns the new session row.
    """
    source = get_session(source_session_id)
    if not source:
        raise ValueError(f"Session {source_session_id} not found")

    provider_name = new_provider_name or source["provider_name"]
    new_session = create_session(
        provider_name,
        project_id=source.get("project_id"),
        title=f"Fork of: {source.get('title') or source_session_id}",
        model=source.get("model"),
    )

    # Copy messages
    messages = get_messages(source_session_id)
    now = _now()
    for msg in messages:
        row = query_one(
            "SELECT COALESCE(MAX(sequence_number), 0) + 1 as next_seq FROM agent_messages WHERE session_id = ?",
            (new_session["id"],),
        )
        execute(
            """INSERT INTO agent_messages
               (session_id, run_id, sequence_number, role, content_text, content_format, created_at, updated_at)
               VALUES (?, NULL, ?, ?, ?, ?, ?, ?)""",
            (new_session["id"], row["next_seq"], msg["role"],
             msg["content_text"], msg["content_format"], now, now),
        )

    # Copy notes
    source_notes = get_notes(source_session_id)
    if source_notes:
        set_notes(new_session["id"],
                  goal_org=source_notes.get("goal_org"),
                  notes_org=source_notes.get("notes_org"),
                  scratch_org=source_notes.get("scratch_org"))

    return get_session(new_session["id"])


# ── Pending asks (MCP bridge <→ Emacs round-trip) ─────────────────
# Written by templedb_launcher MCP tool handlers (out-of-process from the
# agent service), polled by the agent service which forwards new asks as
# events to Emacs, updated by the protocol server when Emacs responds.

def create_pending_ask(ask_id, session_id, kind, payload):
    """Insert a new pending ask. `payload` is a JSON-serializable dict."""
    execute(
        """INSERT INTO agent_pending_asks
           (ask_id, session_id, kind, payload, status, created_at)
           VALUES (?, ?, ?, ?, 'pending', ?)""",
        (ask_id, session_id, kind, json.dumps(payload), _now()),
    )


def get_pending_ask(ask_id):
    return query_one(
        "SELECT * FROM agent_pending_asks WHERE ask_id = ?", (ask_id,)
    )


def undispatched_asks_for_session(session_id):
    """Rows the agent service hasn't yet forwarded as events."""
    return query_all(
        """SELECT * FROM agent_pending_asks
           WHERE session_id = ? AND status = 'pending' AND dispatched_at IS NULL
           ORDER BY created_at""",
        (session_id,),
    )


def mark_ask_dispatched(ask_id):
    execute(
        "UPDATE agent_pending_asks SET dispatched_at = ? WHERE ask_id = ?",
        (_now(), ask_id),
    )


def record_ask_response(ask_id, response, force=False,
                        ask_deadline_seconds=None):
    """A human replied — MCP-side poller will see status='responded'.

    Returns True if the answer was recorded, False if it was refused or
    there was no pending ask under that id.

    The refusal is the point. `tool_ask_user` polls its own row for
    `FLEET_ASK_DEADLINE_SECONDS` and then returns an error to the model;
    nothing has watched the row since. Writing `status='responded'` after
    that records an answer no reader will ever collect, and the row then
    *looks* answered while the agent in fact carried on without it. Nine
    such rows existed when this guard was written, answered 751-2262s
    after being asked — the human typed them, the UI took them, and they
    went nowhere.

    `cli/commands/agent.py` checked the deadline before calling, but the
    `ask.respond` protocol handler — the path the Emacs buffer and the
    roster both use — did not, so the only guard sat on the path humans
    use least. Enforcing it here covers every caller by construction, and
    is why `ask_deadline_seconds` is resolved at call time rather than as
    a default argument: `FLEET_ASK_DEADLINE_SECONDS` is defined further
    down this module and would not exist yet at def time.

    A refused ask is flipped to 'expired' on the way out, so `status`
    stops claiming an answer was delivered without waiting for a sweep to
    come round — which matters because nothing schedules one.

    `force` therefore has to accept an 'expired' row as well as a pending
    one. Refusing and expiring in one step would otherwise make the
    documented next move impossible: the first attempt expires the row and
    the `--force` retry finds nothing pending. 'responded' is never
    revivable at any force level — that would overwrite a real answer.
    """
    if ask_deadline_seconds is None:
        ask_deadline_seconds = FLEET_ASK_DEADLINE_SECONDS
    row = get_pending_ask(ask_id)
    if row is None:
        return False
    answerable = ("pending", "expired") if force else ("pending",)
    if row["status"] not in answerable:
        return False
    age = _age_seconds(row["created_at"])
    if not force and age is not None and age > ask_deadline_seconds:
        execute(
            """UPDATE agent_pending_asks SET status = 'expired'
                WHERE ask_id = ? AND status = 'pending'""",
            (ask_id,),
        )
        _logger.info(
            f"refused answer to ask {ask_id[:12]}: {_humanize_age(age)} old, "
            f"past the {ask_deadline_seconds}s handler deadline"
        )
        return False
    placeholders = ", ".join("?" * len(answerable))
    return execute_rowcount(
        f"""UPDATE agent_pending_asks
            SET status = 'responded', response = ?, responded_at = ?
            WHERE ask_id = ? AND status IN ({placeholders})""",
        (json.dumps(response), _now(), ask_id) + answerable,
    ) > 0


# ---------------------------------------------------------------------------
# agent_notifications — outbound check-in queue (migration 106).
# ---------------------------------------------------------------------------

def create_notification(session_id, kind, subject, body_md,
                        pending_until=None, decision_default=None):
    """Insert a notification row. Returns the new id."""
    return _retry_on_lock(lambda: execute(
        """INSERT INTO agent_notifications
             (session_id, kind, subject, body_md,
              pending_until, decision_default)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (session_id, kind, subject, body_md or "",
         pending_until, decision_default),
    ))


def get_notification(notification_id):
    return query_one(
        "SELECT * FROM agent_notifications WHERE id = ?", (notification_id,)
    )


def list_notifications(limit=50, unsent_only=False):
    where = "WHERE sent_at IS NULL" if unsent_only else ""
    return query_all(
        f"""SELECT * FROM agent_notifications
            {where}
            ORDER BY id DESC LIMIT ?""",
        (limit,),
    )


def list_notifications_to_send(limit=50):
    """Unsent rows, least tried first and then newest first.

    Oldest first let the 50 oldest failures use up every drain, so
    nothing newer was ever tried.
    """
    return query_all(
        """SELECT * FROM agent_notifications
           WHERE sent_at IS NULL
           ORDER BY send_attempts ASC, id DESC LIMIT ?""",
        (limit,),
    )


def list_old_notifications_to_send():
    """Unsent rows written more than a day ago, oldest first."""
    return query_all(
        """SELECT * FROM agent_notifications
           WHERE sent_at IS NULL
             AND datetime(created_at) < datetime('now', '-1 day')
           ORDER BY id"""
    )


def note_notifications_unsent(error):
    """Say why nothing was sent, without charging any row an attempt."""
    execute(
        "UPDATE agent_notifications SET send_error = ? WHERE sent_at IS NULL",
        (str(error)[:2000],),
    )


def mark_notification_sent(notification_id):
    execute(
        """UPDATE agent_notifications
             SET sent_at = ?, send_error = NULL
           WHERE id = ?""",
        (_now(), notification_id),
    )


def mark_notification_send_failed(notification_id, error):
    execute(
        """UPDATE agent_notifications
             SET send_attempts = send_attempts + 1,
                 send_error = ?
           WHERE id = ?""",
        (str(error)[:2000], notification_id),
    )


def decide_notification(notification_id, decision):
    """Record a user decision on a decision-point row. Returns row count."""
    if decision not in ("approve", "deny", "timeout"):
        raise ValueError(f"invalid decision: {decision!r}")
    return execute(
        """UPDATE agent_notifications
             SET decision = ?, decided_at = ?
           WHERE id = ?
             AND pending_until IS NOT NULL
             AND decided_at IS NULL""",
        (decision, _now(), notification_id),
    )


# ---------------------------------------------------------------------------
# Fleet roster — one triage row per session, bucketed by who is blocked.
# ---------------------------------------------------------------------------

BUCKET_NEEDS_INPUT = "needs_input"
BUCKET_WORKING = "working"
BUCKET_ATTENTION = "attention"
BUCKET_DONE = "done"
BUCKET_IDLE = "idle"

# Render order. needs_input first because it is the only bucket where a
# session is literally stopped waiting on the human.
FLEET_BUCKET_ORDER = (
    BUCKET_NEEDS_INPUT,
    BUCKET_WORKING,
    BUCKET_ATTENTION,
    BUCKET_DONE,
    BUCKET_IDLE,
)

# A session whose row says 'running' but whose newest event is older than
# this has almost certainly lost its provider: the Emacs buffer was killed,
# `stop-stale` reaped the serve process, or `claude` died without emitting a
# terminal event. Nothing rewrites the status in those cases, so without a
# heartbeat the roster would report work that nobody is doing.
FLEET_STALL_SECONDS = 180

# How long a finished session stays in `done` before it drops to `idle`.
FLEET_IDLE_DAYS = 2

# `tool_ask_user` in mcp_server.py polls its own `agent_pending_asks` row for
# this long and then returns an error to Claude. Nothing marks the row
# afterwards, so a `status='pending'` ask older than this has no reader left:
# answering it writes into a table nobody is watching (16 such rows, 8-27 days
# old, existed when this was written).
#
# This is now the single source for that deadline: mcp_server.py imports it
# for both the poll loop and the tool description it advertises, rather than
# repeating the number. It used to appear in three places and the comment here
# asked the next person to keep them in sync by hand.
#
# Raised 600 -> 3600 on 2026-11-15. 600s was chosen when the only way to see
# an ask was Emacs, already in front of you. The delivery surface is now also
# the GUI over the tailnet — answerable from a phone — and that is a PULL
# surface: nothing pushes, so the window has to be wide enough that noticing
# on your own initiative still lands inside it. Ten minutes effectively
# guarantees a missed ask; an hour matches the default `max_runtime_sec`, so
# an ask still cannot outlive the run that asked it.
FLEET_ASK_DEADLINE_SECONDS = 3600

# Provider kinds whose sessions are test leavings, not fleet work. The
# `fake` provider writes into this same database from `tests/agent/`, and
# nothing cleans up after it: 257 of 345 sessions were `fake` when this
# was written, against 88 real ones. Ordering by updated_at and taking
# the newest 200 then put 126 fake rows in the roster and pushed ~14 real
# sessions off the bottom with nothing to say so.
#
# Filtered on `provider_kind`, not `name`: the kind is what makes a
# provider a stub, while the name is free text a second test provider
# would not share.
FLEET_TEST_PROVIDER_KINDS = ('fake',)


def fleet_rows(project_id=None, newer_than_days=None, limit=200,
               ask_deadline_seconds=FLEET_ASK_DEADLINE_SECONDS,
               include_test_providers=False):
    """Return one triage row per session, newest activity first.

    Each row is `agent_sessions.*` plus the counts a roster view needs:
    message/ask/decision/section totals, the latest run, and
    `last_event_at` — the real heartbeat, since `updated_at` only moves on
    status transitions and so looks frozen for the whole of a long run.

    Classification is deliberately *not* done here: see
    `classify_fleet_row`, which is pure and therefore testable without a DB.
    """
    sql = """
        SELECT s.*,
               p.name  AS provider_name,
               pr.slug AS project_slug,
               COALESCE(m.msg_count, 0)       AS msg_count,
               COALESCE(a.pending_asks, 0)    AS pending_asks,
               COALESCE(a.live_asks, 0)       AS live_asks,
               COALESCE(a.dead_asks, 0)       AS dead_asks,
               COALESCE(a.pending_msgs, 0)    AS pending_msgs,
               COALESCE(n.pending_decisions, 0) AS pending_decisions,
               COALESCE(sec.findings, 0)      AS findings,
               COALESCE(sec.todos_open, 0)    AS todos_open,
               COALESCE(sec.questions_open, 0) AS questions_open,
               COALESCE(w.cost_usd, 0.0)      AS cost_usd,
               r.id        AS run_id,
               r.status    AS run_status,
               r.started_at AS run_started_at,
               r.error_text AS run_error,
               (SELECT MAX(e.created_at) FROM agent_events e
                 WHERE e.run_id = r.id) AS last_event_at,
               -- Whether a resume would actually be accepted: see
               -- `AgentService.resume_run`, which needs a pending user turn
               -- at the tail. Classifying from `status` alone labelled 93
               -- of 108 interrupted/failed rows "resumable" when resume
               -- would raise, which is what pushed people into opening a
               -- fresh session instead.
               lm.role AS last_msg_role,
               CASE WHEN COALESCE(TRIM(lm.content_text), '') = ''
                    THEN 1 ELSE 0 END AS last_msg_empty,
               -- The run that produced the tail. A streamed assistant
               -- message is only a real answer if its run finished;
               -- anything else is a reply cut off mid-sentence.
               lmr.status AS last_msg_run_status
          FROM agent_sessions s
          JOIN agent_providers p ON s.provider_id = p.id
          LEFT JOIN projects pr ON pr.id = s.project_id
          LEFT JOIN (SELECT session_id, COUNT(*) AS msg_count
                       FROM agent_messages GROUP BY session_id) m
                 ON m.session_id = s.id
          LEFT JOIN (SELECT session_id,
                            SUM(kind = 'question') AS pending_asks,
                            SUM(kind = 'question'
                                AND datetime(created_at) >= datetime('now', ?))
                              AS live_asks,
                            SUM(kind = 'question'
                                AND datetime(created_at) < datetime('now', ?))
                              AS dead_asks,
                            -- messages are one-way: nothing ever flips them
                            -- to 'responded', so delivery is the only
                            -- meaningful notion of outstanding.
                            SUM(kind = 'message' AND dispatched_at IS NULL)
                              AS pending_msgs
                       FROM agent_pending_asks
                      WHERE status = 'pending'
                      GROUP BY session_id) a
                 ON a.session_id = s.id
          LEFT JOIN (SELECT session_id, COUNT(*) AS pending_decisions
                       FROM agent_notifications
                      WHERE kind = 'decision' AND decided_at IS NULL
                      GROUP BY session_id) n
                 ON n.session_id = s.id
          LEFT JOIN (SELECT session_id,
                            SUM(section = 'findings') AS findings,
                            SUM(section = 'todo'
                                AND COALESCE(json_extract(entry_json, '$.done'), 0) = 0)
                              AS todos_open,
                            SUM(section = 'open-questions'
                                AND COALESCE(json_extract(entry_json, '$.answered'), 0) = 0)
                              AS questions_open
                       FROM agent_session_sections GROUP BY session_id) sec
                 ON sec.session_id = s.id
          LEFT JOIN (SELECT session_id, SUM(COALESCE(cost_usd, 0)) AS cost_usd
                       FROM agent_work_log GROUP BY session_id) w
                 ON w.session_id = s.id
          LEFT JOIN agent_runs r
                 ON r.id = (SELECT r2.id FROM agent_runs r2
                             WHERE r2.session_id = s.id
                             ORDER BY r2.id DESC LIMIT 1)
          LEFT JOIN agent_messages lm
                 ON lm.id = (SELECT m2.id FROM agent_messages m2
                              WHERE m2.session_id = s.id
                              ORDER BY m2.id DESC LIMIT 1)
          LEFT JOIN agent_runs lmr ON lmr.id = lm.run_id
         WHERE 1=1"""
    # The two leading params belong to the live/dead ask split inside the
    # LEFT JOIN, which is textually ahead of this WHERE clause.
    cutoff = f"-{int(ask_deadline_seconds)} seconds"
    params = [cutoff, cutoff]
    if project_id is not None:
        sql += " AND s.project_id = ?"
        params.append(project_id)
    if newer_than_days and newer_than_days > 0:
        sql += " AND datetime(s.updated_at) >= datetime('now', ?)"
        params.append(f"-{int(newer_than_days)} days")
    if not include_test_providers and FLEET_TEST_PROVIDER_KINDS:
        sql += (" AND p.provider_kind NOT IN ("
                + ','.join('?' * len(FLEET_TEST_PROVIDER_KINDS)) + ")")
        params.extend(FLEET_TEST_PROVIDER_KINDS)
    sql += " ORDER BY datetime(s.updated_at) DESC LIMIT ?"
    params.append(limit)
    return query_all(sql, tuple(params))


# How far back to look for a tool that has started and not finished. A step
# older than this many events has been overtaken by everything since.
STEP_EVENT_WINDOW = 200


def open_step(run_id, now=None):
    """What a running turn is doing, read from its events.

    From the database rather than from an Emacs buffer, so it is the same for
    a session running in another process, and the CLI, Emacs and GUI agree.
    Returns `describe_step`'s dict, or None when the run has no events.
    """
    events = query_all(
        """SELECT event_type, summary, created_at,
                  json_extract(payload_json, '$.tool_id')    AS tool_id,
                  json_extract(payload_json, '$.tool_name')  AS tool_name,
                  json_extract(payload_json, '$.tool_limit') AS tool_limit
             FROM (SELECT * FROM agent_events WHERE run_id = ?
                    ORDER BY sequence_number DESC LIMIT ?)
            ORDER BY sequence_number""",
        (run_id, STEP_EVENT_WINDOW))
    return describe_step(events, now)


def describe_step(events, now=None):
    """The step in progress, from EVENTS oldest first. Pure.

    Keys: `text` (for display, no timing), `seconds` so far, `limit` in
    seconds or None. Worded like the status line in templedb-agent.el, which
    knows a little more: text being written is not stored as events, so here
    everything between tools is "Thinking".
    """
    running, last = {}, None
    for event in events:
        kind, last = event["event_type"], event["created_at"]
        if kind == "tool.started":
            running[event["tool_id"]] = event
        elif kind in ("tool.completed", "tool.failed"):
            running.pop(event["tool_id"], None)
    if last is None:
        return None
    if not running:
        return {"text": "Thinking", "seconds": _age_seconds(last, now),
                "limit": None}
    tool = next(iter(running.values()))
    name = tool["tool_name"] or "tool"
    label = (tool["summary"] or name).split("\n")[0]
    # "Bash(Run the tests)" is written for the tool log, which may also cut a
    # long one short of its closing bracket.
    label = re.sub(r"^[A-Za-z]+\((.*?)\)?$", r"\1", label) or name
    if len(label) > 44:
        label = label[:43] + "…"
    if name.endswith("ask_user"):
        text = "Waiting for your answer"
    elif label.lower().startswith("wait"):
        text = label
    else:
        text = f"Running: {label}"
    if len(running) > 1:
        text += f" (+{len(running) - 1} more)"
    return {"text": text, "seconds": _age_seconds(tool["created_at"], now),
            "limit": tool["tool_limit"]}


def _duration(seconds):
    """`72` -> `'1m 12s'`. The status line's format, finer than `_humanize_age`."""
    s = int(seconds or 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def _step_label(step, turn_seconds=None):
    """One line for a step: what, how long, how long it may take, whole turn."""
    parts = [step["text"], _duration(step["seconds"])]
    limit = step.get("limit")
    if limit and (step["seconds"] or 0) >= 5:
        # A limit, not a forecast, so it is named as one.
        full = min(10, int(10 * step["seconds"] / limit))
        parts[1] += (f" {'█' * full}{'░' * (10 - full)}"
                     f" of {_duration(limit)} allowed")
    if turn_seconds is not None:
        parts.append(f"turn {_duration(turn_seconds)}")
    return " · ".join(parts)


def _age_seconds(stamp, now=None):
    """Seconds since a `YYYY-MM-DD HH:MM:SS` UTC stamp, or None."""
    if not stamp:
        return None
    try:
        then = datetime.strptime(str(stamp)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return max(0.0, ((now or datetime.utcnow()) - then).total_seconds())


def classify_fleet_row(row, stall_seconds=FLEET_STALL_SECONDS,
                       idle_days=FLEET_IDLE_DAYS, now=None):
    """Classify one `fleet_rows` row into a bucket.

    Returns a dict of derived fields to merge into the row: `bucket`,
    `reason` (why it landed there, for display), `stalled`, `heartbeat_age`
    and `age_seconds`. Pure — no DB access — so the bucket rules can be
    tested directly.

    The rules in priority order:
      1. a *live* ask or undecided decision outranks everything, because the
         agent is blocked on you and burning its 600s deadline. An ask past
         that deadline is not blocking anything — see
         `FLEET_ASK_DEADLINE_SECONDS` — so it only annotates the row;
      2. 'running' with a dead heartbeat is `working` but flagged stalled,
         never silently dropped into `done`. A command still inside its
         own time limit is expected to be quiet, so it is not stalled;
      3. failed/cancelled/interrupted is `attention`, not `done` — an
         interrupted run may be resumable and should not look finished.
         Whether it *actually* is comes from `_row_resumable`, not from
         the status: see there for why guessing was worse than useless;
      4. 'waiting' means the agent finished its turn, which is `done`
         *and* your move; it ages out to `idle`.
    """
    now = now or datetime.utcnow()
    status = (row.get("status") or "").strip()
    age = _age_seconds(row.get("updated_at"), now)
    beat = _age_seconds(row.get("last_event_at") or row.get("updated_at"), now)
    # Fall back to the raw count when the caller handed us a row from
    # `list_sessions` rather than `fleet_rows` (no live/dead split).
    live = int(row.get("live_asks") if row.get("live_asks") is not None
               else row.get("pending_asks") or 0)
    dead = int(row.get("dead_asks") or 0)
    decisions = int(row.get("pending_decisions") or 0)
    msgs = int(row.get("pending_msgs") or 0)
    resumable = _row_resumable(row)
    stalled = False

    if live or decisions:
        parts = []
        if live:
            parts.append(f"{live} question{'s' if live > 1 else ''} pending")
        if decisions:
            parts.append(f"{decisions} decision{'s' if decisions > 1 else ''} to approve")
        bucket, reason = BUCKET_NEEDS_INPUT, ", ".join(parts)
    elif status == "running":
        bucket = BUCKET_WORKING
        step = row.get("step")
        # Half a minute's grace: the result arrives after the limit runs out.
        in_limit = bool(step and step.get("limit")
                        and (step["seconds"] or 0) <= step["limit"] + 30)
        if beat is not None and beat > stall_seconds and not in_limit:
            stalled = True
            reason = f"no event for {_humanize_age(beat)} — provider may be gone"
            if step and step["text"] != "Thinking":
                reason += f" · last seen {step['text']}"
        elif step:
            reason = _step_label(step,
                                 _age_seconds(row.get("run_started_at"), now))
        else:
            reason = "working"
    elif status in ("failed", "cancelled"):
        bucket = BUCKET_ATTENTION
        reason = f"{status}: {_error_gist(row.get('run_error'))}" \
            if row.get("run_error") else status
    elif status == "interrupted":
        bucket = BUCKET_ATTENTION
        reason = ("interrupted — resumable" if resumable is not False
                  else "interrupted — already answered, send a new message")
    elif status == "created" and not int(row.get("msg_count") or 0):
        bucket, reason = BUCKET_IDLE, "never started"
    else:
        bucket = BUCKET_DONE
        reason = "your turn"
        if int(row.get("questions_open") or 0):
            reason = f"{row['questions_open']} open question(s)"
        if age is not None and age > idle_days * 86400:
            bucket, reason = BUCKET_IDLE, f"idle {_humanize_age(age)}"

    # `attention` ages out too, for the same reason `done` does: a bucket
    # with no aging rule is an archive, not a queue. Without this, every
    # failure and every lost process accumulates there permanently — 15 of
    # them had, going back 13 days, which is what made the bucket unusable.
    # Aging is also the only honest way to "write one off": nothing is
    # destroyed, it stops claiming your attention. The reason line keeps
    # saying what happened, so an aged-out failure is still legible in
    # `--bucket idle`.
    if bucket == BUCKET_ATTENTION and age is not None \
            and age > idle_days * 86400:
        bucket = BUCKET_IDLE
        reason = f"{reason}, {_humanize_age(age)} ago"

    if msgs and bucket != BUCKET_NEEDS_INPUT:
        reason = f"{reason} · {msgs} undelivered message(s)"
    if dead:
        # Worth surfacing: the agent asked, nobody answered inside the
        # deadline, and it carried on (or died) without your input.
        reason = f"{reason} · {dead} ask(s) expired unanswered"

    return {
        "bucket": bucket,
        "reason": reason,
        "stalled": stalled,
        "heartbeat_age": beat,
        "age_seconds": age,
        "expired_asks": dead,
        "resumable": resumable,
    }


def session_resumable(session_id):
    """`_row_resumable` for one session, straight from its tail message.

    Same predicate as the roster shows, so `ai agent resume` can refuse
    before spawning a provider instead of letting `resume_run` raise after
    the process is already up. Returns True/False.
    """
    tail = query_one(
        """SELECT m.role, m.content_text, r.status AS run_status
             FROM agent_messages m
             LEFT JOIN agent_runs r ON r.id = m.run_id
            WHERE m.session_id = ?
            ORDER BY m.sequence_number DESC LIMIT 1""",
        (session_id,),
    )
    return bool(_row_resumable({
        "last_msg_role": tail["role"] if tail else None,
        "last_msg_empty": (not (tail["content_text"] or "").strip()
                           if tail else 0),
        "last_msg_run_status": tail["run_status"] if tail else None,
    }))


def _row_resumable(row):
    """Would `AgentService.resume_run` accept this session?

    Mirrors that method's precondition deliberately rather than guessing
    from `status`: a resume needs an unanswered user turn at the tail.
    Three cases:

      - tail is a user message -> True, the normal resumable shape;
      - tail is an assistant row whose run did NOT complete -> True. The
        reply never finished, so the user's question still stands. Two
        ways this happens: the run died before emitting anything (an
        empty placeholder — stranded 6 sessions including #331's "do we
        have the option of using deepseek"), or it was killed mid-stream
        and left a truncated sentence (stranded 308 and 286, whose tails
        read "I'll pick up where we left off. Let me find the current
        stat");
      - tail is an assistant message from a *completed* run -> False. That
        is a real answer; what you want is a new message, not a resume.

    Keying on the run's terminal status rather than on whether the text is
    empty is the whole point: emptiness only catches the first failure
    mode, and a half-written reply looks exactly like a finished one.

    Returns None when the caller passed a row without message columns (a
    `list_sessions` row rather than a `fleet_rows` one) — unknown, so the
    reason line stays optimistic rather than inventing a verdict.
    """
    if "last_msg_role" not in row:
        return None
    role = row.get("last_msg_role")
    if role is None:
        return False  # no messages at all — nothing to resume over
    if role == "user":
        return True
    if role == "assistant":
        if row.get("last_msg_empty"):
            return True
        # No run recorded (pre-run_id history) — fall back to trusting the
        # text, which is the old behaviour.
        status = row.get("last_msg_run_status")
        if status is None:
            return False
        return status != RUN_STATUS_COMPLETED
    return False


def fleet_rollup(newer_than_days=None, limit=1000,
                 stall_seconds=FLEET_STALL_SECONDS,
                 idle_days=FLEET_IDLE_DAYS,
                 ask_deadline_seconds=FLEET_ASK_DEADLINE_SECONDS,
                 include_test_providers=False):
    """Per-project fleet aggregate — the 1000-foot view of the roster.

    The roster answers "what is this session doing"; at 25 projects and
    300+ sessions nothing answered "which project needs me". This rolls
    `fleet` up by project so one line stands in for a whole column of
    session rows.

    Returns a list of dicts sorted most-urgent first (anything blocked on
    a human, then anything stalled, then by how long the oldest waiting
    row has waited), each carrying:

      slug, sessions, needs_you, working, stalled, attention, idle,
      resumable, todos_open, expired_asks, oldest_wait (seconds or None)

    `needs_you` deliberately merges the `needs_input` and `done` buckets:
    from a manager's altitude "an agent is blocked on a question" and
    "an agent finished and it is your turn" are the same call to action.
    Kept as a plain function over `fleet` rather than new SQL so the CLI,
    Emacs and the GUI all roll up identically.
    """
    data = fleet(newer_than_days=newer_than_days, limit=limit,
                 stall_seconds=stall_seconds, idle_days=idle_days,
                 ask_deadline_seconds=ask_deadline_seconds,
                 include_test_providers=include_test_providers)

    by_slug = {}
    for row in data["rows"]:
        slug = row.get("project_slug") or "(no project)"
        agg = by_slug.setdefault(slug, {
            "slug": slug, "sessions": 0, "needs_you": 0, "working": 0,
            "stalled": 0, "attention": 0, "idle": 0, "resumable": 0,
            "todos_open": 0, "expired_asks": 0, "oldest_wait": None,
        })
        bucket = row.get("bucket")
        agg["sessions"] += 1
        agg["todos_open"] += int(row.get("todos_open") or 0)
        agg["expired_asks"] += int(row.get("expired_asks") or 0)
        if row.get("resumable"):
            agg["resumable"] += 1
        if row.get("stalled"):
            agg["stalled"] += 1
        if bucket in (BUCKET_NEEDS_INPUT, BUCKET_DONE):
            agg["needs_you"] += 1
            age = row.get("age_seconds")
            if age is not None and (agg["oldest_wait"] is None
                                    or age > agg["oldest_wait"]):
                agg["oldest_wait"] = age
        elif bucket == BUCKET_WORKING:
            agg["working"] += 1
        elif bucket == BUCKET_ATTENTION:
            agg["attention"] += 1
        else:
            agg["idle"] += 1

    # Urgency order: blocked on a human, then stalled, then longest wait,
    # then anything needing attention, then live work, then alphabetical
    # so the quiet tail is at least predictable.
    return sorted(
        by_slug.values(),
        key=lambda a: (-(1 if a["needs_you"] else 0),
                       -(1 if a["stalled"] else 0),
                       -(a["oldest_wait"] or 0),
                       -a["attention"],
                       -a["working"],
                       a["slug"]),
    )


def _error_gist(text):
    """First meaningful clause of a provider error, for a narrow column.

    Provider failures arrive as `idle_timeout; open_tools=['toolu_01...']` —
    the clause before the semicolon is the whole diagnosis, and the tool ids
    after it just push the rest of the row off screen.
    """
    first = (text or "").strip().splitlines()
    if not first:
        return ""
    gist = first[0].split(";")[0].strip()
    return gist[:48] if gist else first[0][:48]


def _humanize_age(seconds):
    """`93847.0` -> `'1d'`. Coarse on purpose: roster columns are narrow."""
    if seconds is None:
        return "?"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def fleet_total(project_id=None, newer_than_days=None,
                include_test_providers=False):
    """How many sessions the roster's filters match, ignoring any limit.

    Deliberately a second query rather than a window function over
    `fleet_rows`: that query's cost is in its eight LEFT JOINs for the
    per-session counts, none of which a total needs.
    """
    sql = ("SELECT COUNT(*) AS n FROM agent_sessions s"
           " JOIN agent_providers p ON p.id = s.provider_id WHERE 1=1")
    params = []
    if project_id is not None:
        sql += " AND s.project_id = ?"
        params.append(project_id)
    if newer_than_days and newer_than_days > 0:
        sql += " AND datetime(s.updated_at) >= datetime('now', ?)"
        params.append(f"-{int(newer_than_days)} days")
    if not include_test_providers and FLEET_TEST_PROVIDER_KINDS:
        sql += (" AND p.provider_kind NOT IN ("
                + ','.join('?' * len(FLEET_TEST_PROVIDER_KINDS)) + ")")
        params.extend(FLEET_TEST_PROVIDER_KINDS)
    row = query_one(sql, tuple(params))
    return row['n'] if row else 0


def fleet(project_id=None, newer_than_days=None, limit=200,
          stall_seconds=FLEET_STALL_SECONDS, idle_days=FLEET_IDLE_DAYS,
          ask_deadline_seconds=FLEET_ASK_DEADLINE_SECONDS,
          include_test_providers=False):
    """`fleet_rows` + classification, grouped for display.

    Returns `{"rows", "counts", "total", "truncated"}` — rows carry the
    derived fields and are ordered by bucket priority then newest
    activity; `counts` is per bucket; `total` is every session the
    filters match; `truncated` is how many of them the limit hid.

    `truncated` exists because the roster is read as the whole fleet.
    When 126 of the newest 200 rows were `fake`-provider test leavings,
    14 real sessions sat below the cut with nothing on screen to suggest
    they existed.
    """
    now = datetime.utcnow()
    rows = []
    for row in fleet_rows(project_id=project_id,
                          newer_than_days=newer_than_days,
                          limit=limit,
                          ask_deadline_seconds=ask_deadline_seconds,
                          include_test_providers=include_test_providers):
        row = dict(row)
        if row.get("status") == "running" and row.get("run_id"):
            row["step"] = open_step(row["run_id"], now)
        row.update(classify_fleet_row(row, stall_seconds=stall_seconds,
                                      idle_days=idle_days, now=now))
        row["age_label"] = _humanize_age(row.get("age_seconds"))
        rows.append(row)

    order = {b: i for i, b in enumerate(FLEET_BUCKET_ORDER)}
    rows.sort(key=lambda r: (order.get(r["bucket"], 99),
                             r.get("age_seconds") or 0.0))
    counts = {b: 0 for b in FLEET_BUCKET_ORDER}
    for row in rows:
        counts[row["bucket"]] = counts.get(row["bucket"], 0) + 1
    total = fleet_total(project_id=project_id,
                        newer_than_days=newer_than_days,
                        include_test_providers=include_test_providers)
    return {"rows": rows, "counts": counts, "total": total,
            "truncated": max(0, total - len(rows))}


def pending_asks(session_id=None, include_messages=True, only_live=False,
                 ask_deadline_seconds=FLEET_ASK_DEADLINE_SECONDS):
    """Every unanswered ask, oldest first. The roster's needs-input inbox.

    Unlike `undispatched_asks_for_session` this ignores `dispatched_at`: an
    ask already pushed to one Emacs buffer is still unanswered, and the
    roster needs to show it so it can be answered from anywhere.

    Each row gains `age_seconds` and `live` — whether a reader is still
    polling for the answer (see `FLEET_ASK_DEADLINE_SECONDS`). Pass
    `only_live=True` for a queue of asks that can actually be delivered.
    """
    sql = """SELECT a.*, s.title AS session_title, pr.slug AS project_slug
               FROM agent_pending_asks a
               JOIN agent_sessions s ON s.id = a.session_id
               LEFT JOIN projects pr ON pr.id = s.project_id
              WHERE a.status = 'pending'"""
    params = []
    if not include_messages:
        sql += " AND a.kind = 'question'"
    if session_id is not None:
        sql += " AND a.session_id = ?"
        params.append(session_id)
    sql += " ORDER BY datetime(a.created_at)"

    now = datetime.utcnow()
    out = []
    for row in query_all(sql, tuple(params)):
        row = dict(row)
        row["age_seconds"] = _age_seconds(row.get("created_at"), now)
        row["age_label"] = _humanize_age(row["age_seconds"])
        row["live"] = (row["age_seconds"] is not None
                       and row["age_seconds"] <= ask_deadline_seconds)
        if only_live and not row["live"]:
            continue
        out.append(row)
    return out


def expire_stale_asks(ask_deadline_seconds=FLEET_ASK_DEADLINE_SECONDS):
    """Mark asks nobody is polling for any more as 'expired'.

    Housekeeping, not a behaviour change: `tool_ask_user` already gave up on
    these. Flipping the status stops them being counted as outstanding work
    forever, and keeps `status` honest about whether an answer was ever
    delivered. Returns the number of rows changed.

    `execute_rowcount`, not `execute`: the latter returns cursor.lastrowid,
    which after an UPDATE is a leftover rowid unrelated to how many rows
    moved. That made this report "Expired 0 ask(s)" while correctly
    expiring 16 — a false zero on an irreversible command, which invites
    running it again.
    """
    return execute_rowcount(
        """UPDATE agent_pending_asks
              SET status = 'expired'
            WHERE status = 'pending'
              AND kind = 'question'
              AND datetime(created_at) < datetime('now', ?)""",
        (f"-{int(ask_deadline_seconds)} seconds",),
    )


# --- Session retirement ---

# A session is retirable when it holds nothing a human could still want:
# no findings / todos / open questions, no notes, no work-log entry, no
# pending ask. Those are the only places a session's output survives the
# run that produced it, so their absence means the row is a shell.
#
# Message count is capped rather than required to be zero: a session that
# got its opening prompt and one reply has a message pair and still no
# output of any kind. That is the exact shape the `fake` provider's tests
# leave behind, and they account for most of what this sweeps.
#
# Deliberately NOT a criterion: `status`. 302 of 345 sessions sit in
# 'interrupted' because nothing ever moves them out of it, so status says
# almost nothing about whether a session is finished. Artifacts do.
RETIRE_MAX_MESSAGES = 2
RETIRE_MIN_AGE_DAYS = 7

# Status values a sweep must never touch regardless of age or artifacts —
# a live run has produced nothing *yet*, which looks identical to having
# produced nothing ever.
RETIRE_PROTECTED_STATUSES = ('running', 'waiting', 'created')

_RETIRABLE_SQL = """
    SELECT s.id, s.status, s.title, s.created_at, s.updated_at,
           p.name  AS provider_name,
           pr.slug AS project_slug,
           (SELECT COUNT(*) FROM agent_messages m
             WHERE m.session_id = s.id) AS msg_count
      FROM agent_sessions s
      JOIN agent_providers p ON p.id = s.provider_id
      LEFT JOIN projects pr ON pr.id = s.project_id
     WHERE datetime(s.updated_at) < datetime('now', ?)
       AND s.status NOT IN ({protected})
       AND (SELECT COUNT(*) FROM agent_messages m
             WHERE m.session_id = s.id) <= ?
       AND NOT EXISTS (SELECT 1 FROM agent_session_sections c
                        WHERE c.session_id = s.id)
       AND NOT EXISTS (SELECT 1 FROM agent_work_log w
                        WHERE w.session_id = s.id)
       AND NOT EXISTS (SELECT 1 FROM agent_pending_asks a
                        WHERE a.session_id = s.id AND a.status = 'pending')
       AND NOT EXISTS (SELECT 1 FROM agent_session_notes n
                        WHERE n.session_id = s.id
                          AND (COALESCE(n.goal_org, '')    != ''
                            OR COALESCE(n.notes_org, '')   != ''
                            OR COALESCE(n.scratch_org, '') != ''))
"""


def retirable_sessions(older_than_days=RETIRE_MIN_AGE_DAYS,
                       provider=None,
                       max_messages=RETIRE_MAX_MESSAGES,
                       limit=None):
    """Sessions holding no surviving output, oldest first.

    Pure read — this is what `ai agent gc` shows you before it is allowed
    to delete anything. Pass the same arguments to `retire_sessions` to
    act on exactly this set.
    """
    sql = _RETIRABLE_SQL.format(
        protected=','.join('?' * len(RETIRE_PROTECTED_STATUSES)))
    params = [f"-{int(older_than_days)} days"]
    params.extend(RETIRE_PROTECTED_STATUSES)
    params.append(int(max_messages))
    if provider:
        sql += " AND p.name = ?"
        params.append(provider)
    sql += " ORDER BY datetime(s.updated_at)"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return query_all(sql, tuple(params))


# Order matters and is not negotiable: all nine agent_* children of
# agent_sessions are declared ON DELETE NO ACTION, so the parent row
# cannot go first. agent_events, agent_messages and agent_work_log hang
# off agent_runs as well as (or instead of) the session, so runs go last
# of the children. tool_calls is the single real CASCADE (off agent_runs)
# and so is absent here on purpose.
_RETIRE_DELETES = (
    ("agent_events",
     "DELETE FROM agent_events WHERE run_id IN"
     " (SELECT id FROM agent_runs WHERE session_id IN ({ids}))"),
    ("agent_work_log",
     "DELETE FROM agent_work_log WHERE session_id IN ({ids})"),
    ("agent_messages",
     "DELETE FROM agent_messages WHERE session_id IN ({ids})"),
    ("agent_session_sections",
     "DELETE FROM agent_session_sections WHERE session_id IN ({ids})"),
    ("agent_session_notes",
     "DELETE FROM agent_session_notes WHERE session_id IN ({ids})"),
    ("agent_user_edits",
     "DELETE FROM agent_user_edits WHERE session_id IN ({ids})"),
    ("agent_pending_asks",
     "DELETE FROM agent_pending_asks WHERE session_id IN ({ids})"),
    ("agent_pending_events",
     "DELETE FROM agent_pending_events WHERE session_id IN ({ids})"),
    ("agent_notifications",
     "DELETE FROM agent_notifications WHERE session_id IN ({ids})"),
    ("agent_runs",
     "DELETE FROM agent_runs WHERE session_id IN ({ids})"),
    ("agent_sessions",
     "DELETE FROM agent_sessions WHERE id IN ({ids})"),
)

# One statement per batch holds the id list inside SQLite's default
# 999-parameter ceiling with room to spare for the predicate's own params.
_RETIRE_BATCH = 400


def retire_sessions(session_ids):
    """Hard-delete sessions and every row that hangs off them.

    Irreversible, and the caller is expected to have shown the user
    `retirable_sessions()` first. Takes explicit ids rather than
    re-running the predicate so that what you confirmed is what goes:
    re-deriving the set here would let a session that became retirable
    between the dry run and the apply get swept unseen.

    Returns {table: rows_deleted}, tables in deletion order.
    """
    ids = [int(i) for i in session_ids]
    if not ids:
        return {}
    deleted = {table: 0 for table, _ in _RETIRE_DELETES}
    with transaction():
        for start in range(0, len(ids), _RETIRE_BATCH):
            batch = ids[start:start + _RETIRE_BATCH]
            placeholders = ','.join('?' * len(batch))
            for table, sql in _RETIRE_DELETES:
                deleted[table] += execute_rowcount(
                    sql.format(ids=placeholders), tuple(batch), commit=False)
    return deleted


# ---------------------------------------------------------------------------
# agent_tasks — autonomous work queue (migration 144).
# ---------------------------------------------------------------------------

# Columns a caller may set through `update_task`. Whitelisted rather than
# interpolating whatever keys arrive: this is reached from CLI argument
# parsing, and an unknown key should be a loud KeyError at the boundary
# instead of a SQL syntax error three frames down.
_TASK_UPDATABLE = frozenset({
    "name", "project_slug", "prompt", "policy", "model", "cadence_sec",
    "enabled", "max_runtime_sec", "notify", "next_run_at", "provider",
})


def create_task(name, prompt, project_slug=None, policy="commit", model=None,
                cadence_sec=None, max_runtime_sec=3600, notify="error",
                next_run_at=None, enabled=1, provider=None):
    """Insert an agent_tasks row. Returns the new id.

    `provider` NULL means claude-code, matching `_execute_run`'s default,
    so the rows that predate the column keep behaving identically.
    """
    return _retry_on_lock(lambda: execute(
        """INSERT INTO agent_tasks
             (name, project_slug, prompt, policy, model, cadence_sec,
              enabled, max_runtime_sec, notify, next_run_at, provider)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (name, project_slug, prompt, policy, model, cadence_sec,
         1 if enabled else 0, max_runtime_sec, notify, next_run_at,
         provider),
    ))


def get_task(task_ref):
    """Look a task up by id or by name.

    Accepts either because every CLI surface here does: `task show 3` and
    `task show nightly-doctor` should both work, and a name is what a
    human actually remembers.
    """
    try:
        task_id = int(task_ref)
    except (TypeError, ValueError):
        return query_one("SELECT * FROM agent_tasks WHERE name = ?", (task_ref,))
    return query_one("SELECT * FROM agent_tasks WHERE id = ?", (task_id,))


def list_tasks(enabled_only=False, limit=100):
    """List tasks, soonest-due first. Disabled tasks sort last."""
    sql = "SELECT * FROM agent_tasks"
    if enabled_only:
        sql += " WHERE enabled = 1"
    # NULL next_run_at means "due now", so it must sort FIRST, not last
    # as SQLite's default NULL ordering would put it in DESC.
    sql += (" ORDER BY enabled DESC,"
            " CASE WHEN next_run_at IS NULL THEN 0 ELSE 1 END,"
            " next_run_at, id LIMIT ?")
    return query_all(sql, (limit,))


def update_task(task_id, **fields):
    """Update whitelisted columns on a task. Returns rows affected."""
    unknown = set(fields) - _TASK_UPDATABLE
    if unknown:
        raise KeyError(f"not updatable on agent_tasks: {sorted(unknown)}")
    if not fields:
        return 0
    sets = ", ".join(f"{col} = ?" for col in fields)
    params = tuple(fields.values()) + (_now(), int(task_id))
    return _retry_on_lock(lambda: execute_rowcount(
        f"UPDATE agent_tasks SET {sets}, updated_at = ? WHERE id = ?", params))


def delete_task(task_id):
    """Delete a task row. Returns rows affected."""
    return _retry_on_lock(lambda: execute_rowcount(
        "DELETE FROM agent_tasks WHERE id = ?", (int(task_id),)))


def due_task_ids(now=None):
    """Ids of enabled, unclaimed, due tasks — soonest first.

    Read-only; claiming is a separate conditional write so that two
    concurrent ticks reading the same list still cannot both win.
    """
    now = now or _now()
    return [r["id"] for r in query_all(
        """SELECT id FROM agent_tasks
            WHERE enabled = 1
              AND claimed_at IS NULL
              AND (next_run_at IS NULL OR next_run_at <= ?)
            ORDER BY CASE WHEN next_run_at IS NULL THEN 0 ELSE 1 END,
                     next_run_at, id""",
        (now,))]


def reclaim_stale(stale_after_sec=7200):
    """Release claims older than STALE_AFTER_SEC. Returns rows affected.

    A tick that is SIGKILLed (OOM, reboot, `systemctl stop`) leaves
    `claimed_at` set with no process behind it, and that task would never
    run again. There is no pid to check -- the claim may be from a tick
    on another host once the Windows worker exists -- so staleness is
    the only signal available. Default is deliberately well past the
    1h default `max_runtime_sec` so a long legitimate run is never
    stolen out from under itself.
    """
    cutoff = f"-{int(stale_after_sec)} seconds"
    return _retry_on_lock(lambda: execute_rowcount(
        """UPDATE agent_tasks
              SET claimed_at = NULL, claimed_by = NULL, updated_at = ?
            WHERE claimed_at IS NOT NULL
              AND claimed_at < datetime('now', ?)""",
        (_now(), cutoff)))


def claim_task(task_id, claimed_by):
    """Try to claim one task. Returns the claimed row, or None if lost.

    The claim predicate is repeated in the WHERE clause rather than
    trusting the caller's earlier read: `due_task_ids` and this call are
    separate statements, and between them another tick (or the same
    timer firing twice because the previous run overran its interval)
    can claim the row. The UPDATE is the only atomic point, so it has to
    carry the whole condition.
    """
    won = _retry_on_lock(lambda: execute_rowcount(
        """UPDATE agent_tasks
              SET claimed_at = ?, claimed_by = ?, updated_at = ?
            WHERE id = ?
              AND enabled = 1
              AND claimed_at IS NULL""",
        (_now(), claimed_by, _now(), int(task_id))))
    if not won:
        return None
    return get_task(task_id)


def finish_task(task_id, status, error=None, session_id=None,
                cadence_sec=None):
    """Record a run outcome, release the claim, and reschedule.

    Rescheduling is relative to NOW (run end) rather than to the
    previous `next_run_at`: a task whose cadence is shorter than its own
    runtime would otherwise come back due the instant it finishes, and
    then run continuously. See the cadence_sec note in migration 144.

    A one-shot task (cadence_sec NULL) is disabled rather than deleted,
    so `task list` still shows what happened.
    """
    failed = status != "completed"
    if cadence_sec:
        next_run_at = f"datetime('now', '+{int(cadence_sec)} seconds')"
        enabled_sql = "enabled"
    else:
        next_run_at = "NULL"
        enabled_sql = "0"
    sql = f"""UPDATE agent_tasks
                 SET claimed_at = NULL,
                     claimed_by = NULL,
                     last_run_at = ?,
                     last_status = ?,
                     last_error = ?,
                     last_session_id = COALESCE(?, last_session_id),
                     run_count = run_count + 1,
                     fail_count = fail_count + {1 if failed else 0},
                     next_run_at = {next_run_at},
                     enabled = {enabled_sql},
                     updated_at = ?
               WHERE id = ?"""
    return _retry_on_lock(lambda: execute_rowcount(
        sql, (_now(), status, error, session_id, _now(), int(task_id))))


def release_claim(task_id):
    """Drop a claim without recording a run. Returns rows affected.

    For `tick --dry-run`, which has to claim a task to prove it could
    (and to show the same task a real tick would pick) but must not make
    it look like it ran.
    """
    return _retry_on_lock(lambda: execute_rowcount(
        """UPDATE agent_tasks
              SET claimed_at = NULL, claimed_by = NULL, updated_at = ?
            WHERE id = ?""",
        (_now(), int(task_id))))
