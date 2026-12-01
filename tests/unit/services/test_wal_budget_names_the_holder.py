"""The WAL invariant must name the process that actually pins the file.

It used to guess, from "the oldest process with the database open is
probably the pin". That is wrong whenever the oldest holder is long-lived
but idle, which on this machine it always was: the check named pid 2175
(`ai mcp daemon`), which held nothing but the lock byte every connection
holds, while the real pin sat in two `ai agent serve --stdio` processes
further down the list. Meanwhile `admin db check` -- reading the -shm
read marks joined to /proc/locks -- named the right ones. Two tools
disagreeing about one fact, with only one of them right, and the wrong
one was the tool that runs nightly.

An operator sent at the wrong pid restarts the wrong thing, watches the
WAL keep growing, and concludes the remediation does not work. The pin
behind that advice ran to eight sightings and ~1 GB before anyone
identified its holder.
"""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def oversized_wal(tmp_path):
    """A -wal over budget, with wal_pin_holders returning what we say."""
    db = tmp_path / "templedb.sqlite"
    db.write_bytes(b"")

    def _run(marks):
        from cli.commands.entity import EntityCommands
        cmd = EntityCommands()
        wal = tmp_path / "templedb.sqlite-wal"
        with open(wal, "wb") as fh:
            fh.truncate(EntityCommands.WAL_BUDGET_BYTES + 1)
        with patch("config.DB_PATH", str(db)), \
             patch("db_utils.wal_pin_holders", return_value=marks):
            return cmd._check_wal_within_size_budget()

    return _run


def test_the_holder_is_named_by_frame_and_pid(oversized_wal):
    issues = oversized_wal([
        (195, "51137", "ai agent serve --stdio"),
        (243356, "1572664", "ai agent serve --stdio"),
    ])
    assert len(issues) == 1
    detail = issues[0]
    assert "pid 51137" in detail
    assert "frame 195" in detail
    assert "ai agent serve --stdio" in detail


def test_the_lowest_frame_is_identified_as_the_one_holding_the_line(
        oversized_wal):
    """Releasing a higher mark only moves the limit to the next one.

    The old message said "the oldest is the likely pin", which is a
    different and unrelated claim -- and told the operator to restart a
    process whose exit would have changed nothing.
    """
    detail = oversized_wal([
        (195, "51137", "ai agent serve --stdio"),
        (243356, "1572664", "ai agent serve --stdio"),
    ])[0]
    assert "LOWEST" in detail
    assert "oldest" not in detail.lower(), \
        "start order is not evidence of read-mark ownership"


def test_no_read_mark_says_so_rather_than_blaming_a_process(oversized_wal):
    """An oversized WAL with nothing pinning it is a real state.

    It means un-truncated, not un-checkpointable. Falling back to the
    open-handle list here would reintroduce the wrong-pid advice, so the
    check must name no one.
    """
    detail = oversized_wal([])[0]
    assert "No process holds a read mark" in detail
    assert "pid" not in detail.split("read mark")[1], \
        "must not name a pid when no mark is held"


def test_the_invariant_asks_db_utils_rather_than_sweeping_proc_itself(
        tmp_path):
    """Shared implementation, not a second parallel one.

    The two drifted precisely because each had its own. Asserting the
    call means a later fix to the measurement cannot land in one tool and
    leave the other guessing.
    """
    from cli.commands.entity import EntityCommands

    db = tmp_path / "templedb.sqlite"
    db.write_bytes(b"")
    with open(tmp_path / "templedb.sqlite-wal", "wb") as fh:
        fh.truncate(EntityCommands.WAL_BUDGET_BYTES + 1)

    with patch("config.DB_PATH", str(db)), \
         patch("db_utils.wal_pin_holders", return_value=[]) as spy:
        EntityCommands()._check_wal_within_size_budget()

    assert spy.called, "the invariant did not use db_utils.wal_pin_holders"


def test_admin_db_check_delegates_to_the_same_helper():
    """`admin db check`'s own helper must delegate, not duplicate."""
    from cli.commands.db import DBCommands

    with patch("db_utils.wal_pin_holders",
               return_value=[(7, "99", "x")]) as spy:
        got = DBCommands()._pin_holders("/nonexistent/db.sqlite")

    assert spy.called
    assert got == [(7, "99", "x")]
