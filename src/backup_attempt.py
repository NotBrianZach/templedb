"""The state of the latest off-machine backup attempt.

`backup_history` gets a row only when an upload succeeds, so on its own a
failed run shows up as a gap, and `offsite_backup_is_recent` tolerates 48
hours of gap. Five uploads failed that way between 2026-11-29 and
2026-12-23 without anything but the journal saying so.

A record is written when an attempt starts and removed when it succeeds.
Whatever is left describes a problem, including a run that was killed
before it could report one.

It is a file beside the database because the readers are passive, and
because a failure to write to the database is one of the failures to
report.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from logger import get_logger

logger = get_logger(__name__)

#: An attempt with no outcome after this long was killed. A real run takes
#: minutes, and up to ten of them on a slow link.
UNFINISHED_AFTER_SECONDS = 2 * 3600


def _path() -> Path:
    # Read at call time: tests point config.DB_PATH at their own database.
    import config
    return Path(config.DB_PATH).parent / "backups" / "last_offsite_attempt.json"


def _write(record: dict) -> None:
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record))
        os.replace(tmp, path)
    except OSError as e:
        # Reporting on a backup must never be what stops the backup.
        logger.warning(f"Could not record backup attempt: {e}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def started() -> None:
    _write({"started_at": _now()})


def failed(reason: str) -> None:
    reason = " ".join(reason.split()) or "no reason given"
    _write({"started_at": _now(), "error": reason[:300]})


def succeeded() -> None:
    try:
        _path().unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Could not clear backup attempt record: {e}")


def problem() -> Optional[str]:
    """One line describing the latest attempt if it did not succeed."""
    try:
        record = json.loads(_path().read_text())
        at = datetime.fromisoformat(record["started_at"])
        age = (datetime.now(timezone.utc) - at).total_seconds()
        error = record.get("error")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return f"cannot read the last backup attempt from {_path()}: {e}"
    when = at.strftime("%Y-%m-%d %H:%M UTC")
    if error:
        return f"the last off-machine backup failed at {when}: {error}"
    if age > UNFINISHED_AFTER_SECONDS:
        return f"the off-machine backup started at {when} never finished"
    return None
