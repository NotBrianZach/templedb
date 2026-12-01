"""Tests for OpenRouterProvider: SSE translation, stats, and message mapping.

Every test here stubs the HTTP layer. The point is not to check that
OpenRouter works -- it does, and a test that needed the network would be
skipped in CI and therefore never run -- but to pin the three places
where this provider has to agree with something outside itself:

  * THE SSE SHAPE. The deltas live at `choices[0].delta.content`, the
    usage arrives on a *later* chunk than the text, and the stream ends
    with a literal `data: [DONE]`. Keepalives arrive as SSE comment
    lines (`: OPENROUTER PROCESSING`) and are not JSON; parsing one
    raises and would abort a healthy run.

  * THE STATS KEY MAPPING, for the same reason
    `test_claude_code_usage.py` pins claude's: the producer and the
    consumer disagree on names. OpenRouter emits `prompt_tokens` /
    `completion_tokens` / `cost`; `store.create_work_log_entry` reads
    `input_tokens` / `output_tokens` / `cost_usd`. A rename on either
    side silently returns those columns to NULL and nothing else notices,
    because the INSERT still succeeds.

  * THE MESSAGE FILTER. The service inserts an empty-content assistant
    row before streaming into it, so an interrupted run leaves `''` in
    the history. Several upstreams answer 400 to an empty-content
    message rather than ignoring it, which would make a session
    unusable from its second turn onward.

The live endpoint was exercised by hand on 2026-12-01 (doctor, a real
completion, a bad model id and a bad key); the fixtures below are copied
from what it actually returned, not from the documentation.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))


def _provider(config=None):
    from agent.providers.openrouter import OpenRouterProvider
    cfg = {"default_model": "openai/gpt-4o-mini"}
    cfg.update(config or {})
    p = OpenRouterProvider(cfg)
    p.start()
    return p


def _sse(*chunks):
    """Render chunks as the lines `requests.iter_lines` would yield."""
    lines = []
    for c in chunks:
        lines.append("data: " + (c if isinstance(c, str) else json.dumps(c)))
        lines.append("")          # SSE record separator
    lines.append("data: [DONE]")
    return lines


class _FakeResponse:
    def __init__(self, lines, status_code=200, body=None):
        self.status_code = status_code
        self._lines = lines
        self._body = body
        self.text = json.dumps(body) if body is not None else ""
        self.closed = False

    def iter_lines(self, decode_unicode=False):
        for line in self._lines:
            yield line

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body

    def close(self):
        self.closed = True


class _FakeRequests:
    """Stands in for the `requests` module imported inside `send`."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def _run(provider, messages, response, context=None):
    """Drive `send` with a stubbed `requests`, returning the event list."""
    fake = _FakeRequests(response)
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) \
        else __builtins__.__import__

    def fake_import(name, *a, **kw):
        if name == "requests":
            return fake
        return real_import(name, *a, **kw)

    import builtins
    saved = builtins.__import__
    builtins.__import__ = fake_import
    # The key lookup would otherwise hit the real DB and the real age key.
    os.environ["OPENROUTER_API_KEY"] = "sk-or-v1-test"
    try:
        return list(provider.send(messages, context or {})), fake
    finally:
        builtins.__import__ = saved
        os.environ.pop("OPENROUTER_API_KEY", None)


USAGE = {
    "prompt_tokens": 169,
    "completion_tokens": 24,
    "cost": 3.975e-05,
}


class TestStreamTranslation(unittest.TestCase):

    def test_happy_path_event_sequence(self):
        resp = _FakeResponse(_sse(
            {"choices": [{"delta": {"content": "Hello"}}]},
            {"choices": [{"delta": {"content": " world"}}]},
            {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}],
             "usage": USAGE},
        ))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        types = [e["type"] for e in events]
        self.assertEqual(types, [
            "run.started", "assistant.started",
            "assistant.delta", "assistant.delta",
            "assistant.completed", "run.completed",
        ])
        self.assertEqual(events[-2]["data"]["full_text"], "Hello world")

    def test_keepalive_comment_does_not_break_the_stream(self):
        # A `: OPENROUTER PROCESSING` line is not JSON. Parsing it would
        # raise inside the loop and lose a run that was about to succeed.
        lines = [": OPENROUTER PROCESSING", ""]
        lines += _sse({"choices": [{"delta": {"content": "ok"}}]},
                      {"choices": [{"delta": {"content": ""}}], "usage": USAGE})
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}],
                         _FakeResponse(lines))
        self.assertEqual(events[-1]["type"], "run.completed")
        self.assertEqual(events[-2]["data"]["full_text"], "ok")

    def test_empty_response_is_a_failure_not_a_success(self):
        # A stream that completes with no text at all (content filter, or
        # max_tokens exhausted by reasoning). Reporting run.completed
        # would leave an empty assistant message and no explanation.
        resp = _FakeResponse(_sse(
            {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}],
             "usage": USAGE}))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        self.assertEqual(events[-1]["type"], "run.failed")
        # The stats still ride along, so a failed run is still costed.
        self.assertAlmostEqual(events[-1]["data"]["cost_usd"], USAGE["cost"])

    def test_mid_stream_error_object_fails_the_run(self):
        # HTTP 200 headers already sent, then the upstream falls over.
        resp = _FakeResponse(_sse(
            {"choices": [{"delta": {"content": "par"}}]},
            {"error": {"message": "upstream exploded"}},
        ))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        self.assertEqual(events[-1]["type"], "run.failed")
        self.assertEqual(events[-1]["data"]["error"], "upstream exploded")


class TestStatsMapping(unittest.TestCase):

    def test_usage_maps_onto_the_work_log_column_names(self):
        resp = _FakeResponse(_sse(
            {"choices": [{"delta": {"content": "x"}}]},
            {"choices": [{"delta": {"content": ""}}], "usage": USAGE}))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        data = events[-1]["data"]
        # These five names are store.create_work_log_entry's, not
        # OpenRouter's. That translation is the whole point.
        self.assertAlmostEqual(data["cost_usd"], 3.975e-05)
        self.assertEqual(data["input_tokens"], 169)
        self.assertEqual(data["output_tokens"], 24)
        self.assertEqual(data["turns"], 1)
        self.assertIn("duration_ms", data)

    def test_absent_usage_stays_absent_rather_than_zero(self):
        # 0 claims the run was free, which a cost report cannot tell
        # apart from a cheap run. Same rule as claude_code's.
        resp = _FakeResponse(_sse({"choices": [{"delta": {"content": "x"}}]}))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        data = events[-1]["data"]
        self.assertNotIn("cost_usd", data)
        self.assertNotIn("input_tokens", data)
        self.assertIn("duration_ms", data)

    def test_partial_usage_keeps_what_arrived(self):
        resp = _FakeResponse(_sse(
            {"choices": [{"delta": {"content": "x"}}]},
            {"choices": [{"delta": {"content": ""}}],
             "usage": {"prompt_tokens": 7}}))
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        data = events[-1]["data"]
        self.assertEqual(data["input_tokens"], 7)
        self.assertNotIn("cost_usd", data)
        self.assertNotIn("output_tokens", data)


class TestMessageMapping(unittest.TestCase):

    def test_empty_assistant_placeholder_is_dropped(self):
        p = _provider()
        out = p._api_messages([
            {"role": "user", "content_text": "first"},
            {"role": "assistant", "content_text": "reply"},
            {"role": "user", "content_text": "second"},
            # The streaming placeholder the service inserts.
            {"role": "assistant", "content_text": ""},
        ])
        self.assertEqual([m["role"] for m in out],
                         ["system", "user", "assistant", "user"])
        self.assertTrue(all(m["content"].strip() for m in out))

    def test_templedb_role_becomes_a_system_note(self):
        p = _provider()
        out = p._api_messages([
            {"role": "templedb", "content_text": "context blob"},
            {"role": "user", "content_text": "q"},
        ])
        self.assertEqual([m["role"] for m in out], ["system", "system", "user"])
        self.assertEqual(out[1]["content"], "context blob")

    def test_tool_role_is_dropped(self):
        # A tool result in the history can only come from a session that
        # changed providers. Replaying it would reference a tool_call_id
        # this API never issued.
        p = _provider()
        out = p._api_messages([
            {"role": "tool", "content_text": "{\"ok\": true}"},
            {"role": "user", "content_text": "q"},
        ])
        self.assertEqual([m["role"] for m in out], ["system", "user"])

    def test_extra_system_appends_rather_than_replaces(self):
        p = _provider({"extra_system": "Answer in French."})
        out = p._api_messages([{"role": "user", "content_text": "q"}])
        self.assertIn("Answer in French.", out[0]["content"])
        self.assertIn("You have NO tools", out[0]["content"])

    def test_system_prompt_config_replaces_the_default(self):
        p = _provider({"system_prompt": "You are terse."})
        out = p._api_messages([{"role": "user", "content_text": "q"}])
        self.assertEqual(out[0]["content"], "You are terse.")


class TestRequestPayload(unittest.TestCase):

    def test_usage_accounting_is_always_requested(self):
        # Without `usage: {include: true}` the final chunk carries no
        # `usage` at all, and the work log's cost column goes back to
        # being NULL for every run on this provider.
        resp = _FakeResponse(_sse({"choices": [{"delta": {"content": "x"}}]}))
        _, fake = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        payload = fake.calls[0][1]["json"]
        self.assertEqual(payload["usage"], {"include": True})
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["model"], "openai/gpt-4o-mini")

    def test_config_caps_are_forwarded(self):
        resp = _FakeResponse(_sse({"choices": [{"delta": {"content": "x"}}]}))
        _, fake = _run(_provider({"max_tokens": 128, "temperature": 0.2}),
                       [{"role": "user", "content_text": "hi"}], resp)
        payload = fake.calls[0][1]["json"]
        self.assertEqual(payload["max_tokens"], 128)
        self.assertAlmostEqual(payload["temperature"], 0.2)


class TestHttpErrors(unittest.TestCase):

    def _events_for(self, status, body):
        resp = _FakeResponse([], status_code=status, body=body)
        events, _ = _run(_provider(), [{"role": "user", "content_text": "hi"}], resp)
        return events

    def test_401_asks_for_a_login_not_a_retry(self):
        events = self._events_for(401, {"error": {"message": "User not found."}})
        self.assertEqual([e["type"] for e in events],
                         ["run.started", "provider.login_required", "run.failed"])

    def test_429_is_rate_limited(self):
        events = self._events_for(429, {"error": {"message": "slow down"}})
        self.assertIn("provider.rate_limited", [e["type"] for e in events])

    def test_402_is_not_reported_as_rate_limiting(self):
        # An exhausted budget does not clear by waiting, so telling the
        # user to retry would be wrong.
        events = self._events_for(402, {"error": {"message": "insufficient credits"}})
        self.assertNotIn("provider.rate_limited", [e["type"] for e in events])
        self.assertEqual(events[-1]["type"], "run.failed")
        self.assertIn("credit", events[-1]["summary"].lower())

    def test_400_about_a_model_reads_as_a_bad_model(self):
        # The live API answers a retired/mistyped id with 400, not 404.
        events = self._events_for(
            400, {"error": {"message": "nope/x is not a valid model ID"}})
        self.assertIn("No such model", events[-1]["summary"])


class TestStartAndCatalogue(unittest.TestCase):

    def test_start_reports_the_model_it_settled_on(self):
        # service.create_session writes this back to agent_sessions.model,
        # so a reopen resumes the same model instead of re-resolving a
        # default that may have changed.
        from agent.providers.openrouter import OpenRouterProvider, DEFAULT_MODEL
        self.assertEqual(
            OpenRouterProvider({}).start()["model"], DEFAULT_MODEL)
        self.assertEqual(
            OpenRouterProvider({"default_model": "a/b"}).start()["model"], "a/b")
        # An explicit model beats the config default.
        self.assertEqual(
            OpenRouterProvider({"default_model": "a/b"})
            .start(model="c/d")["model"], "c/d")

    def test_openrouter_is_stateless_so_there_is_no_session_to_resume(self):
        from agent.providers.openrouter import OpenRouterProvider
        result = OpenRouterProvider({}).start(session_external_id="whatever")
        self.assertIsNone(result["external_session_id"])


class TestProviderConfigPlumbing(unittest.TestCase):
    """`agent_providers.config_json` reaching the provider at all."""

    def test_config_json_is_decoded_and_executable_folded_in(self):
        from agent.service import _provider_config
        cfg = _provider_config({
            "name": "openrouter",
            "executable": None,
            "config_json": '{"default_model": "x/y", "max_tokens": 10}',
        })
        self.assertEqual(cfg["default_model"], "x/y")
        self.assertEqual(cfg["max_tokens"], 10)

        cfg = _provider_config({
            "name": "claude-code", "executable": "claude", "config_json": None,
        })
        self.assertEqual(cfg["executable"], "claude")

    def test_malformed_config_degrades_to_defaults(self):
        # A session that cannot open because someone fat-fingered JSON in
        # a table nobody reads is worse than one that starts on defaults.
        from agent.service import _provider_config
        self.assertIsNone(_provider_config({
            "name": "openrouter", "executable": None,
            "config_json": "{not json",
        }))
        self.assertIsNone(_provider_config({
            "name": "openrouter", "executable": None,
            "config_json": '["a", "list"]',
        }))


if __name__ == "__main__":
    unittest.main()
