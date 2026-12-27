"""Tool results arrive in `user` messages, and must close their tool.

The normalizer looked for them only in `assistant` messages, so no tool
ever completed: 55,567 tool.started against 0 tool.completed in the event
log on 2026-12-26. Every tool a run had used stayed in `_active_tools`,
and the idle guard, which fires on silence *with a tool open*, killed
healthy runs that were only quiet.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from agent.events import TOOL_COMPLETED, TOOL_FAILED, TOOL_STARTED
from agent.providers.claude_code import ClaudeCodeProvider


def _provider():
    p = ClaudeCodeProvider()
    p._active_tools = {}
    return p


def _feed(provider, role, content):
    event = {"type": role, "message": {"role": role, "content": content}}
    return list(provider._normalize_claude_event(event, False, []))


def _start(provider, tool_id):
    return _feed(provider, "assistant", [
        {"type": "tool_use", "id": tool_id, "name": "Bash",
         "input": {"command": "ls"}}])


def test_a_result_completes_its_tool():
    p = _provider()
    assert _start(p, "t1")[0]["type"] == TOOL_STARTED
    out = _feed(p, "user", [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}])
    assert [e["type"] for e in out] == [TOOL_COMPLETED]
    assert out[0]["data"]["tool_output"] == "ok"
    assert p._active_tools == {}


def test_only_the_unanswered_tool_stays_open():
    """The idle guard still has to catch a tool that really is wedged."""
    p = _provider()
    _start(p, "t1")
    _start(p, "t2")
    out = _feed(p, "user", [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
         "content": [{"type": "text", "text": "boom"}]}])
    assert [e["type"] for e in out] == [TOOL_FAILED]
    assert list(p._active_tools) == ["t2"]


def test_user_text_is_not_echoed_as_the_reply():
    p = _provider()
    assert _feed(p, "user", "plain prompt") == []
    assert _feed(p, "user", [{"type": "text", "text": "skill body"}]) == []


def test_a_command_says_when_it_will_be_stopped():
    """The Emacs status line draws the wait against this."""
    def limit(name, tool_input):
        started, = _feed(_provider(), "assistant", [
            {"type": "tool_use", "id": "x", "name": name, "input": tool_input}])
        assert started["type"] == TOOL_STARTED
        return started["data"]["tool_limit"]

    assert limit("Bash", {"command": "sleep 1", "timeout": 290000}) == 290
    assert limit("Bash", {"command": "ls"}) == 120
    assert limit("Bash", {"command": "ls", "run_in_background": True}) is None
    assert limit("Bash", {"command": "ls", "timeout": "soon"}) is None
    assert limit("Read", {"file_path": "/x"}) is None
