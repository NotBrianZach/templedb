"""The provider against a real child process standing in for `claude`.

Stubbing Popen hides exactly the bugs covered here: pipes filling up,
lines waiting in a buffer, and what ends up in argv.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from agent.events import (AGENT_MESSAGE, RUN_COMPLETED, RUN_FAILED,
                          RUN_STARTED, TOOL_STARTED)
from agent.providers.claude_code import MAX_HISTORY_BYTES, ClaudeCodeProvider

PRELUDE = """#!{python}
import json, os, sys, time
with open({log!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
def out(*events):
    sys.stdout.write("".join(json.dumps(e) + "\\n" for e in events))
    sys.stdout.flush()
def tool(i):
    return {{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "id": i, "name": "Bash", "input": {{}}}}]}}}}
init = {{"type": "system", "subtype": "init", "session_id": "new-id"}}
done = {{"type": "result", "is_error": False}}
"""


@pytest.fixture
def claude(tmp_path):
    """claude(body) -> (provider, calls); calls() lists each argv."""
    log = tmp_path / "argv"

    def make(body):
        exe = tmp_path / "claude"
        exe.write_text(PRELUDE.format(python=sys.executable, log=str(log)) + body)
        exe.chmod(0o755)
        provider = ClaudeCodeProvider(config={"executable": str(exe)})
        provider._claude_path = str(exe)
        return provider, lambda: [json.loads(x) for x in
                                  log.read_text().splitlines()]
    return make


def _user(text):
    return {"role": "user", "content_text": text}


def _reply(text):
    return {"role": "assistant", "content_text": text}


def _types(events):
    return [e["type"] for e in events]


def test_heavy_stderr_does_not_hang_the_run(claude):
    provider, _ = claude('sys.stderr.write("x" * 300_000); out(init, done)')
    deadline = {"deadline_at": time.time() + 10}
    assert _types(provider.send([_user("hi")], deadline))[-1] == RUN_COMPLETED


def test_stderr_still_explains_a_failure(claude):
    provider, _ = claude('sys.stderr.write("bad flag"); sys.exit(2)')
    last = list(provider.send([_user("hi")]))[-1]
    assert last["type"] == RUN_FAILED
    assert "bad flag" in last["data"]["error"]


def test_events_written_together_arrive_together(claude):
    provider, _ = claude('out(init, tool("a"), tool("b")); time.sleep(2); out(done)')
    seen = []
    for event in provider.send([_user("hi")]):
        if event["type"] == TOOL_STARTED:
            seen.append(time.time())
    assert len(seen) == 2
    assert time.time() - seen[-1] > 1, "tool events waited for later output"


def test_last_line_without_a_newline_is_read(claude):
    provider, _ = claude('out(init); sys.stdout.write(json.dumps(tool("a")))')
    assert TOOL_STARTED in _types(provider.send([_user("hi")]))


def test_every_waiting_message_is_sent(claude):
    provider, calls = claude("out(init, done)")
    provider.start("known-id")
    list(provider.send([_user("one"), _reply("ok"), _user("two"), _user("three")]))
    assert calls()[0][-1] == "two\n\nthree"


def test_history_is_sent_only_when_there_is_nothing_to_resume(claude):
    provider, calls = claude("out(init, done)")
    messages = [_user("one"), _reply("ok"), _user("two")]
    list(provider.send(messages))
    list(provider.send(messages))
    fresh, resumed = calls()
    assert "one" in fresh[-1] and "ok" in fresh[-1]
    assert fresh[-1].endswith("two")
    assert "--resume" not in fresh
    assert resumed[resumed.index("--resume") + 1] == "new-id"
    assert resumed[-1] == "two"


def test_long_history_fits_in_one_argument(claude):
    provider, calls = claude("out(init, done)")
    messages = [_user("é" * 200_000), _reply("recent"), _user("now")]
    assert _types(provider.send(messages))[-1] == RUN_COMPLETED
    prompt = calls()[0][-1]
    assert len(prompt.encode()) < MAX_HISTORY_BYTES + 1000
    assert "recent" in prompt


def test_a_missing_claude_session_starts_over_with_history(claude):
    provider, calls = claude("""
if "--resume" in sys.argv:
    out({"type": "result", "is_error": True,
         "errors": ["No conversation found with session ID: gone"]})
    sys.exit(1)
out(init, done)
""")
    provider.start("gone")
    events = list(provider.send([_user("one"), _reply("ok"), _user("two")]))
    assert _types(events) == [RUN_STARTED, AGENT_MESSAGE, RUN_COMPLETED]
    assert "one" in calls()[1][-1]
    assert provider.external_session_id() == "new-id"


def test_plan_mode_drops_the_permission_bypass(claude):
    provider, calls = claude("out(init, done)")
    list(provider.send([_user("hi")], {"permission_mode": "plan"}))
    list(provider.send([_user("hi")], {"permission_mode": "bypassPermissions"}))
    plan, bypass = calls()
    assert plan[plan.index("--permission-mode") + 1] == "plan"
    assert "--dangerously-skip-permissions" not in plan
    assert "--dangerously-skip-permissions" in bypass
