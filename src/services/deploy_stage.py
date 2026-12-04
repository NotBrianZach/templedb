"""
Deploy-stage recording — every deploy-chain stage writes an input/output
hash pair to `deploy_stage_runs` (migration 104).

Substrate for:
  - Doctor invariant #12 (adjacent stages must chain by hash)
  - Provenance queries ("why is this binary this way?")
  - Loud detection of silent no-op stages (input_hash == output_hash
    is a declared fact, not a missing print)

Usage:

    from services.deploy_stage import record

    with record(kind="file_set", slug=slug, input_hash=prev_db_hash,
                session_id=session_id, metadata={"path": file_path}) as h:
        # ... do the stage work ...
        h.output_hash = new_hash
        # optional:
        h.extra_metadata = {"lines_written": n}
        # optional:
        h.outcome = "noop"  # default is "success"; set to "noop" when
                            # input==output so the fact is legible.

Failures are auto-recorded — an uncaught exception inside the block
sets outcome='failed' and re-raises.
"""

from __future__ import annotations
import json
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from db_utils import execute, query_one


def record_start(
    kind: str,
    slug: str,
    *,
    input_hash: Optional[str] = None,
    session_id: Optional[int] = None,
    prev_stage_run_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> int:
    """Insert a deploy_stage_runs row with ended_at NULL. Returns run id."""
    execute(
        """INSERT INTO deploy_stage_runs
             (stage_kind, slug, session_id, input_hash,
              prev_stage_run_id, metadata_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            kind, slug, session_id, input_hash, prev_stage_run_id,
            json.dumps(metadata) if metadata else None,
        ),
    )
    row = query_one("SELECT last_insert_rowid() AS id")
    return int(row["id"])


def record_end(
    run_id: int,
    *,
    output_hash: Optional[str] = None,
    outcome: str = "success",
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Close a stage-run row.

    outcome: 'success' | 'noop' | 'failed'. Callers should set 'noop'
    when input_hash == output_hash so downstream queries can filter.
    """
    if extra_metadata:
        row = query_one(
            "SELECT metadata_json FROM deploy_stage_runs WHERE id = ?",
            (run_id,),
        )
        merged = {}
        if row and row["metadata_json"]:
            try:
                merged = json.loads(row["metadata_json"])
            except (TypeError, ValueError):
                merged = {}
        merged.update(extra_metadata)
        execute(
            """UPDATE deploy_stage_runs
                  SET output_hash = ?, outcome = ?,
                      ended_at = datetime('now'),
                      metadata_json = ?
                WHERE id = ?""",
            (output_hash, outcome, json.dumps(merged), run_id),
        )
    else:
        execute(
            """UPDATE deploy_stage_runs
                  SET output_hash = ?, outcome = ?,
                      ended_at = datetime('now')
                WHERE id = ?""",
            (output_hash, outcome, run_id),
        )


class _Handle:
    """Mutable handle yielded by the `record` context manager."""

    __slots__ = ("run_id", "output_hash", "outcome", "extra_metadata")

    def __init__(self, run_id: int):
        self.run_id: int = run_id
        self.output_hash: Optional[str] = None
        self.outcome: str = "success"
        self.extra_metadata: Optional[Dict[str, Any]] = None


@contextmanager
def record(
    kind: str,
    slug: str,
    *,
    input_hash: Optional[str] = None,
    session_id: Optional[int] = None,
    prev_stage_run_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Iterator[_Handle]:
    """Context manager: opens a stage-run row, closes on exit.

    Auto-classifies outcome:
      - Exception raised inside → outcome='failed', re-raises.
      - handle.outcome explicitly set → uses that.
      - Otherwise if input_hash == output_hash and both non-null →
        outcome='noop'.
      - Otherwise → outcome='success'.
    """
    run_id = record_start(
        kind, slug,
        input_hash=input_hash,
        session_id=session_id,
        prev_stage_run_id=prev_stage_run_id,
        metadata=metadata,
    )
    handle = _Handle(run_id)
    try:
        yield handle
    except Exception:
        record_end(run_id, output_hash=None, outcome="failed")
        raise

    # Successful exit. Classify noop vs success if caller didn't override.
    outcome = handle.outcome
    if (
        outcome == "success"
        and input_hash is not None
        and handle.output_hash is not None
        and input_hash == handle.output_hash
    ):
        outcome = "noop"

    record_end(
        run_id,
        output_hash=handle.output_hash,
        outcome=outcome,
        extra_metadata=handle.extra_metadata,
    )


def boot_time() -> Optional[str]:
    """This boot's start time as a UTC 'YYYY-MM-DD HH:MM:SS' string.

    Read from /proc/stat's `btime` field, which is the epoch second the
    kernel booted. Returns None off Linux or if the field is absent,
    which callers must treat as "cannot tell" rather than "no boot".
    """
    import datetime
    try:
        with open("/proc/stat") as fh:
            for line in fh:
                if line.startswith("btime "):
                    secs = int(line.split()[1])
                    return datetime.datetime.utcfromtimestamp(secs).strftime(
                        "%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, IndexError):
        return None
    return None


def sweep_boot_orphans(dry_run: bool = False) -> Dict[str, Any]:
    """Close stage runs left open by a process that did not survive the boot.

    `record` closes its row on both exits, so an open row means the
    wrapping process died without unwinding -- and that is what
    `deploy_stages_have_no_stale_runs` reports. Session end already
    closes the in-flight rows it owns (vcs_service, outcome='orphaned'),
    but a row with session_id NULL is owned by nobody and was reachable
    by no command at all: it stayed open, and the invariant stayed red,
    permanently.

    zMothership2 2026-12-04 is the case that motivated this: the lid
    closed 11 seconds into a bza materialize, the box suspended and then
    rebooted, and run #3779 sat open with no way to close it while the
    two materializes after it both completed in ~40s.

    The rule is the only one that needs no guesswork about pids: a run
    that *started before this boot* cannot still be running, because
    nothing that started before the boot is still running. Rows from
    this boot are left alone however old they look -- a genuinely wedged
    process is a live problem and closing its row would hide it. That
    makes the sweep safe to run unattended, and deliberately not a
    replacement for the invariant.

    Returns {'boot_time': str|None, 'closed': int, 'runs': [...]}, with
    `closed` 0 and `runs` the candidates when dry_run is set.
    """
    from db_utils import query_all

    boot = boot_time()
    if boot is None:
        return {'boot_time': None, 'closed': 0, 'runs': []}

    rows = query_all(
        """SELECT id, stage_kind, slug, session_id, started_at
             FROM deploy_stage_runs
            WHERE ended_at IS NULL
              AND started_at < ?
            ORDER BY started_at ASC""",
        (boot,),
    )
    runs = [dict(r) for r in rows]
    if dry_run or not runs:
        return {'boot_time': boot, 'closed': 0, 'runs': runs}

    execute(
        """UPDATE deploy_stage_runs
              SET ended_at = datetime('now'), outcome = 'orphaned'
            WHERE ended_at IS NULL
              AND started_at < ?""",
        (boot,),
    )
    return {'boot_time': boot, 'closed': len(runs), 'runs': runs}


def most_recent(slug: str, kind: str) -> Optional[Dict[str, Any]]:
    """Return the most recent completed stage run for (slug, kind)."""
    row = query_one(
        """SELECT * FROM deploy_stage_runs
            WHERE slug = ? AND stage_kind = ? AND ended_at IS NOT NULL
            ORDER BY started_at DESC LIMIT 1""",
        (slug, kind),
    )
    return dict(row) if row else None
