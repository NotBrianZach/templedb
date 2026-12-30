"""End-to-end integration test for the agent MCP tools.

Motivation
----------
The pre-existing tool suite tested store functions in isolation, and
ERT tested the Emacs render layer. Nothing exercised the
full `MCP tool method → agent_session_sections + agent_pending_events`
chain. When `templedb_launcher.py` went dead (six weeks of broken
`templedb_ask_user` nobody noticed), no CI caught it.

This suite instantiates `MCPServer` and calls the tool methods
directly. It verifies:
  1. Each tool is registered in the `self.tools` dict AND has a
     matching schema in `get_tool_definitions()`.
  2. Each tool without TEMPLEDB_AGENT_SESSION_ID returns a clean
     error dict (not a raised exception).
  3. Each tool with the env var set persists the correct entry
     to agent_session_sections AND enqueues a pending event with
     the right event_type and payload shape.
  4. The cross-session search tool finds entries added by other
     tools.

Runs under pytest via `python -m pytest tests/agent/test_mcp_tools_e2e.py`.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
from tests.agent.conftest import setup_test_db, teardown_test_db  # noqa: E402


class TestMCPToolsRegistration(unittest.TestCase):
    """Guards against the 'launcher went dead' class of bug — a tool
    exists in the codebase but isn't reachable from Claude because
    the registration path never runs."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def _server(self):
        from mcp_server import MCPServer
        return MCPServer()

    def test_agent_section_tools_registered(self):
        srv = self._server()
        for name in ("templedb_agent_note_finding",
                     "templedb_agent_finding_remove",
                     "templedb_agent_todo_add",
                     "templedb_agent_todo_done",
                     "templedb_agent_question_add",
                     "templedb_agent_question_answered",
                     "templedb_agent_decision_record",
                     "templedb_agent_decision_supersede",
                     "templedb_agent_evidence_add",
                     "templedb_agent_evidence_retract",
                     "templedb_agent_section_write",
                     "templedb_agent_search_sections",
                     "templedb_agent_suggest_next_prompts",
                     "templedb_ask_user",
                     "templedb_message_user"):
            self.assertIn(name, srv.tools,
                          f"{name} not in MCPServer.tools — Claude cannot invoke it")

    def test_every_registered_tool_has_a_schema(self):
        srv = self._server()
        defs = {d["name"] for d in srv.get_tool_definitions()}
        for name in srv.tools:
            self.assertIn(name, defs,
                          f"{name} in .tools but missing from get_tool_definitions()")

    def test_every_tool_the_system_prompt_names_is_advertised(self):
        """The general form of the bug this file was written for.

        The list above is hand-maintained, so it only guards the tools
        somebody remembered to add — and
        templedb_agent_suggest_next_prompts was missing from it until
        2026-12-05, which is precisely the tool whose docstring records
        having "lived only in the dead templedb_launcher.py", so the
        prompt told Claude to call something the server never
        advertised.

        This derives the list instead: every mcp__templedb__* name
        mentioned in the attended system prompt must be reachable. A
        prompt that names a tool the server does not serve produces a
        silent no-op, which is the hardest kind of breakage to notice
        because the agent reports success.
        """
        import re
        from agent.providers.claude_code import ClaudeCodeProvider

        prompt = getattr(ClaudeCodeProvider, '_AGENT_SYSTEM_PROMPT', None)
        self.assertIsInstance(
            prompt, str,
            "_AGENT_SYSTEM_PROMPT is gone or renamed — this test silently "
            "stops guarding anything if that is allowed to pass")

        named = set(re.findall(r'mcp__templedb__(\w+)', prompt))
        self.assertTrue(named, "found no tool references to check")

        srv = self._server()
        for tool in sorted(named):
            self.assertIn(
                tool, srv.tools,
                f"the system prompt tells Claude to call {tool}, but "
                f"MCPServer does not serve it — the call will fail or "
                f"silently do nothing")


class TestMCPToolsWithoutSession(unittest.TestCase):
    """When TEMPLEDB_AGENT_SESSION_ID is unset, agent tools must
    return a clean isError=True response, not raise."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def _server(self):
        from mcp_server import MCPServer
        return MCPServer()

    def _call(self, tool_name, args):
        # Ensure the env var is cleared for this call.
        prev = os.environ.pop("TEMPLEDB_AGENT_SESSION_ID", None)
        try:
            srv = self._server()
            return srv.tools[tool_name](args)
        finally:
            if prev is not None:
                os.environ["TEMPLEDB_AGENT_SESSION_ID"] = prev

    def test_finding_without_session_errors_cleanly(self):
        r = self._call("templedb_agent_note_finding", {"text": "hi"})
        self.assertTrue(r.get("isError"))
        self.assertIn("TEMPLEDB_AGENT_SESSION_ID", r["content"][0]["text"])

    def test_todo_add_without_session_errors_cleanly(self):
        r = self._call("templedb_agent_todo_add", {"text": "hi"})
        self.assertTrue(r.get("isError"))

    def test_search_does_not_require_session(self):
        # Read-only cross-session search should work without an
        # active agent session — humans / CLI callers can use it too.
        r = self._call("templedb_agent_search_sections", {"query": ""})
        self.assertFalse(r.get("isError"))


class TestMCPToolsWithSession(unittest.TestCase):
    """Full write path: MCP tool method → agent_session_sections
    row + agent_pending_events row with the right payload."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        from agent.store import create_session
        self.session_id = create_session('fake')['id']
        os.environ["TEMPLEDB_AGENT_SESSION_ID"] = str(self.session_id)
        from mcp_server import MCPServer
        self.srv = MCPServer()

    def tearDown(self):
        os.environ.pop("TEMPLEDB_AGENT_SESSION_ID", None)

    def _sections(self):
        from agent.store import get_sections
        return get_sections(self.session_id)

    def _pending_events(self):
        from agent.store import undispatched_pending_events_for_session
        return undispatched_pending_events_for_session(self.session_id)

    def test_note_finding_persists_and_emits(self):
        r = self.srv.tools["templedb_agent_note_finding"]({
            "text": "auth cookie SameSite=None in prod only",
            "refs": ["src/auth.py"],
        })
        self.assertFalse(r.get("isError"))
        sections = self._sections()
        self.assertEqual(1, len(sections.get("findings", [])))
        self.assertEqual("auth cookie SameSite=None in prod only",
                         sections["findings"][0]["text"])
        events = self._pending_events()
        self.assertTrue(any(e["event_type"] == "agent.section.finding.add"
                            for e in events))

    def test_finding_remove_retracts_and_emits(self):
        self.srv.tools["templedb_agent_note_finding"]({"text": "keep me"})
        self.srv.tools["templedb_agent_note_finding"]({"text": "retract me"})
        target = next(f for f in self._sections()["findings"]
                      if f["text"] == "retract me")
        r = self.srv.tools["templedb_agent_finding_remove"](
            {"id": target["id"], "reason": "fixed, no longer true"})
        self.assertFalse(r.get("isError"))
        # The confirmation echoes the text, which is the only way an agent
        # retracting by opaque id can see it picked the right entry.
        self.assertIn("retract me", r["content"][0]["text"])
        remaining = [f["text"] for f in self._sections()["findings"]]
        self.assertEqual(["keep me"], remaining)
        self.assertTrue(any(e["event_type"] == "agent.section.finding.remove"
                            for e in self._pending_events()))

    def test_finding_remove_requires_reason(self):
        self.srv.tools["templedb_agent_note_finding"]({"text": "x"})
        entry_id = self._sections()["findings"][0]["id"]
        r = self.srv.tools["templedb_agent_finding_remove"]({"id": entry_id})
        self.assertTrue(r.get("isError"))
        # Still there — a rejected call must not half-apply.
        self.assertEqual(1, len(self._sections()["findings"]))

    def test_finding_remove_unknown_id_is_a_no_op_not_a_failure(self):
        """Depends on remove_section_entry returning a ROWCOUNT.

        It used to return `execute()`'s lastrowid, which is truthy for a
        DELETE that matched nothing, so this would have reported a
        successful retraction of an id that was never there.
        """
        r = self.srv.tools["templedb_agent_finding_remove"](
            {"id": "deadbeefcafe", "reason": "typo'd the id"})
        self.assertFalse(r.get("isError"))
        self.assertIn("nothing removed", r["content"][0]["text"])
        self.assertFalse(any(e["event_type"] == "agent.section.finding.remove"
                             for e in self._pending_events()))

    def test_todo_flow(self):
        r = self.srv.tools["templedb_agent_todo_add"]({
            "text": "wire this up", "priority": "high"})
        self.assertFalse(r.get("isError"))
        entry_id = self._sections()["todo"][0]["id"]
        r2 = self.srv.tools["templedb_agent_todo_done"]({"id": entry_id})
        self.assertFalse(r2.get("isError"))
        todo = self._sections()["todo"][0]
        self.assertTrue(todo["done"])

    def test_section_tools_are_usable_in_every_permission_mode(self):
        """With -p nobody can approve a call, so a tool left out of the
        list is refused in the restricted modes."""
        from agent.providers.claude_code import _SESSION_TOOLS
        section_tools = {n for n in self.srv.tools if n.startswith((
            "templedb_agent_todo_", "templedb_agent_question_",
            "templedb_agent_decision_", "templedb_agent_evidence_"))}
        self.assertEqual(8, len(section_tools))
        self.assertEqual(set(), section_tools - {
            t.removeprefix("mcp__templedb__") for t in _SESSION_TOOLS})

    def test_decision_flow_persists_and_supersedes(self):
        r = self.srv.tools["templedb_agent_decision_record"]({
            "text": "Use the broker as the process owner",
            "rationale": "clients should be disposable",
            "alternatives": ["one process per Emacs buffer", "HTTP-only daemon"],
        })
        self.assertFalse(r.get("isError"))
        decision = self._sections()["decisions"][0]
        self.assertEqual("active", decision["status"])
        self.assertEqual("clients should be disposable", decision["rationale"])
        self.assertEqual(2, len(decision["alternatives"]))
        r2 = self.srv.tools["templedb_agent_decision_supersede"]({
            "id": decision["id"],
            "reason": "ACP server owns the process instead",
            "replacement": "Use ACP runtime ownership",
        })
        self.assertFalse(r2.get("isError"))
        updated = self._sections()["decisions"][0]
        self.assertEqual("superseded", updated["status"])
        self.assertEqual("Use ACP runtime ownership", updated["replacement"])
        self.assertTrue(any(
            e["event_type"] == "agent.section.decision.supersede"
            for e in self._pending_events()))

    def test_evidence_flow_persists_provenance_and_retracts(self):
        r = self.srv.tools["templedb_agent_evidence_add"]({
            "text": "ERT reproduced the race three times",
            "supports": "fixed delay resume is brittle",
            "refs": ["integrations/emacs/test-templedb-agent.el"],
            "strength": "strong",
        })
        self.assertFalse(r.get("isError"))
        evidence = self._sections()["evidence"][0]
        self.assertEqual("strong", evidence["strength"])
        self.assertEqual("fixed delay resume is brittle", evidence["supports"])
        r2 = self.srv.tools["templedb_agent_evidence_retract"]({
            "id": evidence["id"],
            "reason": "test fixture was invalid",
        })
        self.assertFalse(r2.get("isError"))
        updated = self._sections()["evidence"][0]
        self.assertFalse(updated["active"])
        self.assertEqual("test fixture was invalid", updated["retract_reason"])
        self.assertTrue(any(
            e["event_type"] == "agent.section.evidence.retract"
            for e in self._pending_events()))

    def test_dynamic_section_write(self):
        r = self.srv.tools["templedb_agent_section_write"]({
            "section": "Blockers",
            "text": "waiting on OAuth review",
        })
        self.assertFalse(r.get("isError"))
        self.assertIn("dynamic:Blockers", self._sections())

    def test_search_finds_earlier_writes(self):
        self.srv.tools["templedb_agent_note_finding"](
            {"text": "webpack has custom mdx loader"})
        r = self.srv.tools["templedb_agent_search_sections"](
            {"query": "webpack"})
        self.assertFalse(r.get("isError"))
        payload = json.loads(r["content"][0]["text"])
        self.assertGreaterEqual(payload["match_count"], 1)
        self.assertTrue(any("webpack" in (h.get("text") or "")
                            for h in payload["hits"]))

    def test_search_section_filter(self):
        self.srv.tools["templedb_agent_note_finding"]({"text": "finding text"})
        self.srv.tools["templedb_agent_todo_add"]({"text": "todo text"})
        r = self.srv.tools["templedb_agent_search_sections"](
            {"query": "text", "section": "findings"})
        payload = json.loads(r["content"][0]["text"])
        for h in payload["hits"]:
            self.assertEqual("findings", h["section"])


class TestSuggestNextPrompts(unittest.TestCase):
    """The 'Try next' block, which is per-exchange and persists nothing.

    Written 2026-12-05, after the user asked why their templedb buffer
    had no Try-next block when their woofs agent did. Cause: the
    contract was "call once near the end of every assistant turn", and
    a forgotten call is indistinguishable from a deliberate skip, so
    two turns in a row silently had none. The contract is now "call
    whenever the next step changes", which only works if repeating the
    call is safe — hence the replace test below.

    No section rows here on purpose: unlike every other agent tool this
    one writes only a pending event, because a "Try next" block
    restored on session reopen would point at work already done.
    """

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        from agent.store import create_session
        self.session_id = create_session('fake')['id']
        os.environ["TEMPLEDB_AGENT_SESSION_ID"] = str(self.session_id)
        from mcp_server import MCPServer
        self.srv = MCPServer()

    def tearDown(self):
        os.environ.pop("TEMPLEDB_AGENT_SESSION_ID", None)

    def _call(self, suggestions):
        return self.srv.tools["templedb_agent_suggest_next_prompts"](
            {"suggestions": suggestions})

    def _suggestion_events(self):
        from agent.store import undispatched_pending_events_for_session
        return [e for e in undispatched_pending_events_for_session(
            self.session_id)
            if e["event_type"] == "agent.exchange.suggestions.write"]

    def _payload(self, event):
        raw = event.get("payload") or event.get("payload_json") or "{}"
        return json.loads(raw) if isinstance(raw, str) else raw

    def test_emits_the_exchange_event_with_the_suggestions(self):
        r = self._call(["run the tests", "commit and publish"])
        self.assertFalse(r.get("isError"))
        events = self._suggestion_events()
        self.assertEqual(1, len(events))
        self.assertEqual(["run the tests", "commit and publish"],
                         self._payload(events[0])["suggestions"])

    def test_writes_no_section_rows(self):
        """Deliberately not persisted — see the class docstring."""
        from agent.store import get_sections
        self._call(["a", "b"])
        self.assertEqual({}, get_sections(self.session_id) or {})

    def test_repeated_calls_are_allowed_within_one_turn(self):
        """The whole basis of the new contract.

        Emacs does a plist-put and re-renders, so call N supersedes call
        N-1's block rather than stacking a second one. If calling twice
        errored, "update as you proceed" would be impossible.
        """
        self.assertFalse(self._call(["first step"]).get("isError"))
        self.assertFalse(self._call(["second step"]).get("isError"))
        self.assertFalse(self._call(["third step"]).get("isError"))
        payloads = [self._payload(e)["suggestions"]
                    for e in self._suggestion_events()]
        self.assertEqual([["first step"], ["second step"], ["third step"]],
                         payloads,
                         "each call must emit its own event, in order — "
                         "Emacs decides that the last one wins")

    def test_blank_and_non_string_entries_are_dropped(self):
        r = self._call(["  keep me  ", "", "   ", 7, None, "also me"])
        self.assertFalse(r.get("isError"))
        self.assertEqual(["keep me", "also me"],
                         self._payload(self._suggestion_events()[0])["suggestions"])

    def test_capped_at_four(self):
        self._call(["a", "b", "c", "d", "e", "f"])
        self.assertEqual(
            4, len(self._payload(self._suggestion_events()[0])["suggestions"]))

    def test_nothing_usable_is_an_error_not_an_empty_block(self):
        """An empty 'Try next' heading is worse than none."""
        r = self._call(["", "   "])
        self.assertTrue(r.get("isError"))
        self.assertEqual([], self._suggestion_events())

    def test_unattended_runs_are_told_not_to_call_it(self):
        """Calling it more often must not mean calling it with nobody there.

        The autonomous prompt forbids the tool because an unattended run
        has no buffer to render into. Loosening the attended cadence
        must not loosen that.
        """
        from agent.providers.claude_code import ClaudeCodeProvider
        auto = ClaudeCodeProvider._AUTONOMOUS_SYSTEM_PROMPT
        self.assertIn("suggest_next_prompts", auto)
        self.assertIn("Do NOT use", auto)


class TestPendingEventBackpressure(unittest.TestCase):
    """Guards against unbounded growth in agent_pending_events when
    Emacs isn't polling — the previous read path had no TTL and no
    cap, so a session reopened after weeks of neglect would replay
    the whole backlog.

    We test the store functions directly since the poll loop takes
    defaults and doesn't need to know about the knobs."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        from agent.store import create_session
        self.sid = create_session('fake')['id']

    def _insert_old_event(self, days_old, event_type="agent.test"):
        """Bypass create_pending_event so we can backdate created_at."""
        from db_utils import execute
        execute(
            """INSERT INTO agent_pending_events
                   (session_id, event_type, payload_json, summary, created_at)
                 VALUES (?, ?, '{}', NULL,
                         datetime('now', ?))""",
            (self.sid, event_type, f"-{days_old} days"),
        )

    def test_ttl_hides_ancient_events(self):
        from agent.store import (create_pending_event,
                                 undispatched_pending_events_for_session)
        self._insert_old_event(days_old=30)   # abandoned, past TTL
        create_pending_event(self.sid, "agent.test.new", {})
        rows = undispatched_pending_events_for_session(self.sid)
        # Ancient row filtered out, fresh row survives.
        types = [r["event_type"] for r in rows]
        self.assertIn("agent.test.new", types)
        self.assertNotIn("agent.test", types)

    def test_batch_cap_limits_reads(self):
        from agent.store import (create_pending_event,
                                 undispatched_pending_events_for_session)
        for i in range(15):
            create_pending_event(self.sid, f"agent.test.{i}", {"i": i})
        rows = undispatched_pending_events_for_session(self.sid, limit=10)
        self.assertEqual(10, len(rows))

    def test_gc_clears_dispatched_and_ancient(self):
        from agent.store import (create_pending_event,
                                 mark_pending_event_dispatched,
                                 undispatched_pending_events_for_session,
                                 gc_dispatched_pending_events)
        create_pending_event(self.sid, "agent.test.a", {})
        create_pending_event(self.sid, "agent.test.b", {})
        # Dispatch one, leave the other pending.
        rows = undispatched_pending_events_for_session(self.sid)
        mark_pending_event_dispatched(rows[0]["id"])
        # Add an ancient undispatched row (should also be GC'd).
        self._insert_old_event(days_old=30, event_type="agent.test.old")
        gc_dispatched_pending_events(session_id=self.sid)
        # Only the recent, still-undispatched row survives.
        after = undispatched_pending_events_for_session(self.sid)
        types = [r["event_type"] for r in after]
        self.assertEqual(1, len(after))
        self.assertIn("agent.test.b", types)


if __name__ == '__main__':
    unittest.main()
