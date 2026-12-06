"""The WAL-size invariant.

On 2026-09-25 templedb.sqlite-wal reached 9.1 GB and every read was
~100x slower than it should have been. Nothing reported it, because
nothing anywhere looked at the file size. The check exists so that the
next time a reader pins checkpoints, the number shows up on its own.

Sparse files keep these tests honest: a 9.1 GB case costs no disk.
"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


GB = 1024 ** 3


@pytest.fixture
def wal_case(tmp_path):
    """Build a fake DB + -wal of a given size, return the checker."""
    db = tmp_path / "templedb.sqlite"
    db.write_bytes(b"")

    def _make(wal_bytes):
        wal = tmp_path / "templedb.sqlite-wal"
        if wal_bytes is None:
            if wal.exists():
                wal.unlink()
        else:
            # Sparse: seek + truncate, so 9.1 GB costs nothing.
            with open(wal, "wb") as fh:
                fh.truncate(wal_bytes)

        from cli.commands.entity import EntityCommands
        cmd = EntityCommands()
        with patch("config.DB_PATH", str(db)):
            return cmd._check_wal_within_size_budget()

    return _make


def test_healthy_steady_state_is_silent(wal_case):
    """~4 MB is the designed ceiling: wal_autocheckpoint is 1000 pages
    at a 4096-byte page. Flagging it would make the check noise."""
    assert wal_case(4 * 1024 * 1024) == []


def test_the_real_9gb_incident_is_reported(wal_case):
    issues = wal_case(9093210832)
    assert len(issues) == 1
    assert "9.09 GB" in issues[0]
    assert "TRUNCATE" in issues[0]


def test_missing_wal_is_healthy(wal_case):
    """No -wal means either not in WAL mode or fully checkpointed.
    Both are the best possible answer, not a fault."""
    assert wal_case(None) == []


def test_boundary_is_inclusive(wal_case):
    from cli.commands.entity import EntityCommands

    budget = EntityCommands.WAL_BUDGET_BYTES
    assert wal_case(budget) == [], "exactly at budget must not fire"
    assert len(wal_case(budget + 1)) == 1, "one byte over must fire"


def test_check_does_not_checkpoint_the_database():
    """The check must not run a checkpoint to measure.

    A checkpoint here would drain the WAL and then report healthy --
    self-defeating on exactly the condition it exists to catch. Assert
    the property directly: the check opens no connection to the database
    it is measuring.
    """
    import sqlite3

    from cli.commands.entity import EntityCommands

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "templedb.sqlite"
        db.write_bytes(b"")
        with open(f"{db}-wal", "wb") as fh:
            fh.truncate(9 * GB)

        opened = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            opened.append(args[0] if args else None)
            return real_connect(*args, **kwargs)

        cmd = EntityCommands()
        with patch("config.DB_PATH", str(db)), \
                patch("sqlite3.connect", spy):
            issues = cmd._check_wal_within_size_budget()

        assert len(issues) == 1, "should still have reported the 9 GB"

        # Scoped to the database under test rather than asserting
        # `opened == []`.
        #
        # `sqlite3.connect` is patched process-globally, so the raw list
        # catches every connection anything in this interpreter opens
        # inside the `with` block -- and something routinely does. A test
        # under tests/agent/ leaves agent.service's `_ask_poll_loop`
        # running; it is a daemon thread that never exits and which
        # opens and closes a connection per poll boundary BY DESIGN (see
        # the comment there about bounding a WAL read snapshot). One of
        # its ticks landing inside this block failed the assertion with
        # `templedb-agent-tests-*.sqlite` -- a path this test has
        # nothing to do with.
        #
        # Pre-existing, and NOT a parallelism bug: tests/agent sorts
        # before tests/unit, so that thread is already polling during
        # this test in a serial run. Measured 2026-12-06 -- 1 failure in
        # 20 serial reps, and 2 in 6 under `-n 8`, which only widens the
        # window by changing timing. The suite's clean baseline was
        # luck.
        #
        # The property that actually matters is preserved: a connection
        # to THIS database is the only one that could checkpoint it, and
        # the -wal size assertion below independently proves none did.
        ours = [p for p in opened if p == str(db)]
        assert ours == [], f"opened the database under test: {ours}"

        assert os.path.getsize(f"{db}-wal") == 9 * GB, \
            "the -wal was modified by a read-only check"
