"""What a client and the DB are left with around a run's edges."""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from tests.agent.conftest import setup_test_db
from agent.events import (RUN_COMPLETED, RUN_INTERRUPTED, RUN_STARTED,
                          make_event)
from agent.providers.base import BaseProvider


class GatedProvider(BaseProvider):
    """Runs until released or cancelled; records what it was given."""

    def __init__(self, closes=True):
        self.gate = threading.Event()
        self.stopped = False
        self.closes = closes
        self.got, self.contexts = [], []
        self.live = self.peak = 0

    def doctor(self):
        return {"ok": True, "details": []}

    def start(self, session_external_id=None, model=None):
        return {"external_session_id": session_external_id}

    def external_session_id(self):
        return "claude-abc" if self.got else None

    def send(self, messages, context=None):
        self.live += 1
        self.peak = max(self.peak, self.live)
        self.got.append([m["content_text"] for m in messages])
        self.contexts.append(context)
        try:
            yield make_event(RUN_STARTED, summary="go")
            while not self.gate.wait(0.01):
                if self.stopped:
                    if self.closes:
                        yield make_event(RUN_INTERRUPTED, summary="x")
                    return
            yield make_event(RUN_COMPLETED, summary="done")
        finally:
            self.live -= 1

    def cancel(self):
        self.stopped = True


@pytest.fixture
def rig():
    setup_test_db()
    from agent import store
    from agent.service import AgentService

    def make(**kw):
        service = AgentService()
        sid = store.create_session("fake")["id"]
        provider = service._providers[sid] = GatedProvider(**kw)
        heard = []
        service.add_event_callback(lambda s, r, e: heard.append(e["type"]))
        return service, sid, provider, heard
    return make


def _send(service, sid, text, context=None):
    def go():
        from db_utils import close_connection
        try:
            list(service.send_message(sid, text, context))
        finally:
            close_connection()
    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread


def _until(predicate):
    end = time.time() + 5
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_the_claude_session_id_is_stored_mid_run(rig):
    """Before the run ends: a process killed mid-run must be resumable."""
    from agent import store
    service, sid, provider, _ = rig()
    thread = _send(service, sid, "hi")
    assert _until(lambda: store.get_session(sid)["external_session_id"]
                  == "claude-abc")
    provider.gate.set()
    thread.join(5)


@pytest.mark.parametrize("closes", [True, False])
def test_cancelling_is_announced(rig, closes):
    from agent import store
    service, sid, provider, heard = rig(closes=closes)
    thread = _send(service, sid, "hi")
    assert _until(lambda: heard)
    service.cancel_run(sid)
    thread.join(5)
    assert heard == [RUN_STARTED, RUN_INTERRUPTED]
    assert store.get_session(sid)["status"] == "cancelled"


def test_messages_queued_together_are_all_delivered(rig):
    service, sid, provider, heard = rig()
    thread = _send(service, sid, "A", {"policy": "commit"})
    assert _until(lambda: heard)
    service.queue_message(sid, "B")
    service.queue_message(sid, "C", {"permission_mode": "plan"})
    provider.gate.set()
    thread.join(5)
    assert len(provider.got) == 2
    assert provider.got[1][-2:] == ["B", "C"]
    # The newer mode applies, and the run's own restrictions survive.
    assert provider.contexts[1]["permission_mode"] == "plan"
    assert provider.contexts[1]["policy"] == "commit"


def test_simultaneous_sends_share_one_run_and_lose_nothing(rig):
    from agent import store
    for _ in range(10):
        service, sid, provider, _ = rig()
        provider.gate.set()
        threads = [_send(service, sid, t) for t in "ABC"]
        for thread in threads:
            thread.join(5)
        assert provider.peak == 1
        users = [m["content_text"] for m in store.get_messages(sid)
                 if m["role"] == "user"]
        assert sorted(users) == ["A", "B", "C"]
        assert set("ABC") <= set(provider.got[-1])
        assert sid not in service._active_run
