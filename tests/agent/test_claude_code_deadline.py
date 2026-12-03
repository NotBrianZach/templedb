"""A run's wall clock has to be enforceable while the run is silent.

Before this guard, `max_runtime_sec` was checked in two places and
neither was a timer:

  * cli/commands/agent.py checks it inside `for event in
    service.send_message(...)`, so the check only runs when an event
    arrives. No events, no check.
  * the provider's idle kill (IDLE_TIMEOUT_SEC) additionally requires
    `self._active_tools` to be non-empty — it is specifically for a
    wedged tool, and says so.

A run that goes quiet with no tool open satisfies neither: a long model
turn, a provider retrying a request, a stalled stream. The overrun is
then bounded only by whenever the next event happens to arrive.

Measured 2026-12-02: task bza-concept-promote (id 6, max_runtime_sec
3600) was recorded as `timeout in 6237s` over 126 events — the cap fired
~44 minutes late. notification id 183.

The read loop already wakes every second via `select.select(..., 1.0)`
whether or not there is traffic, which makes it the one place in the
stack where a wall clock can actually be enforced.
"""
import os
import select
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from agent.events import RUN_FAILED
from agent.providers.claude_code import ClaudeCodeProvider


class _SilentPopen:
    """A live child that never writes to stdout.

    This is the shape the old guards both miss: alive (so the
    child-exited branch does not fire) and quiet (so no event ever
    reaches the caller's check).
    """

    last = None

    def __init__(self, cmd, **kwargs):
        self.stdout = object()
        self.stderr = _EmptyStream()
        self.returncode = None
        self.terminated = False
        _SilentPopen.last = self

    def poll(self):
        # None until terminate() — a child that is still running.
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.terminated = True
        self.returncode = -9


class _EmptyStream:
    def read(self):
        return ""


class _PollBudget(Exception):
    """Raised to end an unbounded poll loop with a legible failure."""


def _never_ready(rlist, wlist, xlist, timeout):
    """select() that always times out, so the loop only ever polls."""
    return ([], [], [])


def _bounded_never_ready(budget):
    """_never_ready, but refuses to be called more than `budget` times.

    Against an unfixed tree the silent-child tests have nothing to
    terminate them — the loop polls at 1Hz forever and the suite hangs
    instead of failing. A hang reads as infrastructure trouble and gets
    retried; a raise names the missing guard. The budget also keeps the
    real (fixed) path honest: the deadline check runs before the poll,
    so a correct tree never spends more than one.
    """
    state = {"calls": 0}

    def stub(rlist, wlist, xlist, timeout):
        state["calls"] += 1
        if state["calls"] > budget:
            raise _PollBudget(
                f"loop polled {state['calls']} times past an expired "
                f"deadline — the wall-clock guard did not fire"
            )
        return ([], [], [])

    return stub


def _provider(monkeypatch, poll_budget=5):
    monkeypatch.setattr(subprocess, "Popen", _SilentPopen)
    monkeypatch.setattr(select, "select", _bounded_never_ready(poll_budget))
    return ClaudeCodeProvider(config={"executable": "/fake/claude"})


MESSAGES = [{"role": "user", "content_text": "hello"}]


def _failure(events):
    """The RUN_FAILED event, or None. send() leads with run.started, so
    position is not something to assert on."""
    for event in events:
        if event["type"] == RUN_FAILED:
            return event
    return None


def test_past_deadline_kills_a_silent_run_with_no_open_tools(monkeypatch):
    provider = _provider(monkeypatch)

    events = list(provider.send(
        MESSAGES, context={"deadline_at": time.time() - 30}))

    assert events, "a past deadline must terminate the run, not hang"
    failed = _failure(events)
    assert failed is not None, f"no RUN_FAILED in {[e['type'] for e in events]}"
    assert "deadline_exceeded" in failed["data"]["error"]
    # No tool was ever opened — this is precisely the case the idle
    # timeout declines to act on.
    assert provider._active_tools == {}


def test_deadline_kill_terminates_the_child(monkeypatch):
    provider = _provider(monkeypatch)
    _drain(provider.send(MESSAGES,
                         context={"deadline_at": time.time() - 1}))
    # send() clears self._process in its finally block, so assert on the
    # instance the fake handed out rather than through the provider.
    assert _SilentPopen.last.terminated, \
        "a deadline kill that leaves the child running has bounded nothing"


def test_overrun_is_reported_in_seconds(monkeypatch):
    provider = _provider(monkeypatch)
    events = list(provider.send(
        MESSAGES, context={"deadline_at": time.time() - 90}))
    error = _failure(events)["data"]["error"]
    # The number is the point: "late" is not actionable, "late by 2637s"
    # says the enforcement path is the problem rather than the budget.
    assert "over_by=" in error
    over = int(error.split("over_by=")[1].rstrip("s").split()[0])
    assert over >= 89, f"expected ~90s overrun, got {over}"


class _ExitingPopen(_SilentPopen):
    """A child that is gone by the first poll, exiting cleanly."""

    def __init__(self, cmd, **kwargs):
        super().__init__(cmd, **kwargs)
        self.stdout = _EmptyStream()
        self.returncode = 0

    def terminate(self):
        self.terminated = True


def test_no_deadline_leaves_the_normal_exit_path_alone(monkeypatch):
    """Absent deadline_at, nothing about the loop may change.

    Interactive sessions pass no deadline — only unattended task runs
    do — so a missing key must not read as "already expired". A falsy
    guard is easy to get wrong here: `time.time() > None` raises, and
    treating None as 0 would expire every interactive run instantly.
    """
    monkeypatch.setattr(subprocess, "Popen", _ExitingPopen)
    monkeypatch.setattr(select, "select", _never_ready)
    provider = ClaudeCodeProvider(config={"executable": "/fake/claude"})

    events = list(provider.send(MESSAGES, context={}))

    assert all("deadline_exceeded" not in str(e.get("data", {}) or {})
               for e in events)
    assert not _ExitingPopen.last.terminated, \
        "a clean exit must not be killed"


def test_future_deadline_does_not_fire_early(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _ExitingPopen)
    monkeypatch.setattr(select, "select", _never_ready)
    provider = ClaudeCodeProvider(config={"executable": "/fake/claude"})

    events = list(provider.send(
        MESSAGES, context={"deadline_at": time.time() + 3600}))

    assert all("deadline_exceeded" not in str(e.get("data", {}) or {})
               for e in events)


def _drain(gen):
    for _ in gen:
        pass
