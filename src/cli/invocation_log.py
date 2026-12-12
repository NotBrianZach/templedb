"""Record what the CLI actually ran, so the CLI can see itself.

One function, called from exactly one place: the `handler(args)` site in
cli/core.py's execute(). Rationale for the table, and for what is
deliberately absent from it, is in migrations/154_command_invocations.sql.

Three properties this module exists to guarantee, in priority order.
Every design choice below is downstream of one of them.

1. It can never break a command. A diagnostic log that can fail the
   thing it is observing is worse than no log: it converts "I have no
   usage data" into "nothing works". Hence the bare `except Exception:
   pass` -- normally a smell, correct here, and load-bearing enough that
   a test asserts it.

2. It can never make a command wait. This hook fires on reads too --
   `file cat`, `summary`, `graph who-uses` -- so it adds a write to
   commands that previously took none. TempleDB has a history of
   long-lived WAL readers (see CLAUDE.md on wal_checkpoint probing), and
   a logger that inherits db_utils' default 5s busy_timeout would hang
   every read behind an unrelated writer for five seconds. _TIMEOUT_S is
   250ms and the failure mode is a dropped row.

3. It can never record a secret. `env secret set` passes the secret as
   an argument. `file set --content` passes a whole file. The deny list
   is matched against the argparse DEST, not the value, because dest
   names are a closed set we control and values are not.

Opt out with TEMPLEDB_NO_COMMAND_LOG=1. Honoured for the obvious reason
(someone may not want it) and a less obvious one: the unattended
agent-tick timer invokes the CLI on a schedule, and its rows are not
usage -- they are the machine talking to itself, and left mixed in they
would dominate any frecency ranking derived from this table.
"""
import json
import os
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

# Short enough that a busy writer costs a dropped row rather than a
# visible stall. See property 2 above.
_TIMEOUT_S = 0.25

# Per-value cap. Long enough for a slug, a path, or a rev; short enough
# that no single argument can bloat the row.
_MAX_VALUE_LEN = 120

# Whole-blob cap, applied after serialisation.
_MAX_JSON_LEN = 2048

# Matched as substrings against the argparse dest, lowercased.
#
# `content`, `body` and `message` are here for size as much as secrecy:
# `file set --content` can carry an entire file, and a commit message is
# already recorded in vcs_commits, so copying it here duplicates data
# while widening the blast radius of a leaked DB.
#
# `value` is the broadest entry and the most important: it is the dest
# `env var set` and `var set` use, so it is the one that would actually
# leak today.
_REDACT_DESTS = (
    'secret', 'password', 'passwd', 'token', 'apikey', 'api_key',
    'credential', 'private', 'passphrase', 'content', 'body',
    'message', 'value',
)

# Never worth recording: argparse plumbing and the global flags that say
# nothing about intent.
_SKIP_DESTS = frozenset({
    'command', 'func', 'handler', 'json', 'project_dir',
})


def _redact(dest: str, value: Any) -> Any:
    """Return a value safe to persist for `dest`, or the redaction marker."""
    low = dest.lower()
    if any(token in low for token in _REDACT_DESTS):
        # Record that the argument was PRESENT without its content --
        # "did they pass --content?" is a question worth answering.
        return '<redacted>'
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    text = str(value)
    if len(text) > _MAX_VALUE_LEN:
        return text[:_MAX_VALUE_LEN] + '…'
    return text


def _shape(args) -> Optional[str]:
    """Serialise the non-default arguments of `args` as redacted JSON.

    Only non-None, non-False values are kept. argparse namespaces carry
    every registered dest for the whole parser chain, most of them unset,
    and recording those would make every row the same size as the parser
    rather than the size of what the user typed.
    """
    try:
        raw = vars(args)
    except TypeError:
        return None

    shaped: Dict[str, Any] = {}
    for dest, value in sorted(raw.items()):
        if dest in _SKIP_DESTS or dest.endswith(('_subcommand', '_command')):
            continue
        if value is None or value is False:
            continue
        shaped[dest] = _redact(dest, value)

    if not shaped:
        return None
    blob = json.dumps(shaped, default=str, separators=(',', ':'))
    if len(blob) > _MAX_JSON_LEN:
        # Truncating JSON produces invalid JSON, so say so structurally
        # rather than emitting something a reader has to guess about.
        return json.dumps({'_truncated': True, '_keys': sorted(shaped)},
                          separators=(',', ':'))
    return blob


def _actor() -> str:
    return (os.environ.get('TEMPLEDB_AUTHOR')
            or os.environ.get('TEMPLEDB_ACTOR')
            or os.environ.get('USER')
            or 'unknown')


def log_invocation(
    command: str,
    args: Any = None,
    exit_code: Optional[int] = None,
    error_kind: Optional[str] = None,
    duration_ms: Optional[int] = None,
) -> None:
    """Append one row to command_invocations. Best-effort — never raises.

    `command` is the dotted key the dispatcher resolved, not the user's
    argv; see the migration on why the alias spellings collapse.
    """
    if os.environ.get('TEMPLEDB_NO_COMMAND_LOG'):
        return

    try:
        from db_utils import DB_PATH

        # Session identity is resolved the read-only way, on purpose.
        # The staging-path resolver CREATES a session for an unknown
        # name (CLAUDE.md, "Agent workflows"), and a logger that can
        # bring a vcs_sessions row into existence as a side effect of
        # observing a command would be inventing the thing it records.
        sid_raw = os.environ.get('TEMPLEDB_SESSION_ID')
        try:
            session_id = int(sid_raw) if sid_raw else None
        except ValueError:
            session_id = None
        session_name = os.environ.get('TEMPLEDB_SESSION') or None

        project_slug = None
        for attr in ('project', 'slug', 'project_slug'):
            candidate = getattr(args, attr, None)
            if isinstance(candidate, str) and candidate:
                project_slug = candidate[:_MAX_VALUE_LEN]
                break

        conn = sqlite3.connect(DB_PATH, timeout=_TIMEOUT_S)
        try:
            # The session-name lookup is a correlated subquery rather
            # than a second round trip: one statement, one lock
            # acquisition, nothing held across a Python frame.
            conn.execute(
                """INSERT INTO command_invocations
                       (command, args_json, project_slug, exit_code,
                        error_kind, duration_ms, actor, host, session_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                           COALESCE(?, (SELECT id FROM vcs_sessions
                                         WHERE name = ?
                                           AND ended_at IS NULL
                                      ORDER BY id DESC LIMIT 1)))""",
                (command, _shape(args), project_slug, exit_code,
                 error_kind, duration_ms, _actor(), socket.gethostname(),
                 session_id, session_name),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # Property 1. A dropped row is the designed failure mode.
        pass
