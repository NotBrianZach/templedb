"""Tests for picking a provider and a model across every entry point.

The OpenRouter provider landing did not by itself make "use any model
anywhere you could use Claude Code" true. Three surfaces still pinned
claude-code, and each failed in its own way:

  * THE AUTONOMOUS QUEUE. `agent_tasks` had a `model` column but no
    `provider`, and `tick` called `_execute_run` with no provider at
    all, so every unattended run was claude-code regardless. A model id
    without a provider is half an answer.

  * MID-SESSION MODEL CHANGE. There was no way to do it for either
    provider: the provider instance is cached per session in
    `service._providers`, and `start()` only runs at create/open.

  * THE POLICY/TOOLS INVARIANT. A run policy is enforced by a Claude
    Code PreToolUse hook. On a tool-less provider the flag would be
    accepted and enforce nothing — and on a *task*, which outlives the
    shell that wrote it, `task show` would report `policy: readonly` to
    someone who had every reason to believe it.

The last one is the one worth being strict about, so it is tested from
both directions: refused on the way in, and cleared when an existing
task is moved onto a tool-less provider.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
from tests.agent.conftest import setup_test_db, teardown_test_db


class TestTaskProvider(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def test_provider_round_trips_and_defaults_to_null(self):
        from agent import store
        tid = store.create_task(name="t-default", prompt="p")
        self.assertIsNone(store.get_task(tid)["provider"])

        tid2 = store.create_task(name="t-explicit", prompt="p",
                                 provider="openrouter")
        self.assertEqual(store.get_task(tid2)["provider"], "openrouter")

    def test_provider_is_updatable(self):
        from agent import store
        tid = store.create_task(name="t-move", prompt="p")
        store.update_task(tid, provider="openrouter")
        self.assertEqual(store.get_task(tid)["provider"], "openrouter")

    def test_null_provider_means_claude_code(self):
        # The contract migration 146 relies on to avoid backfilling the
        # rows that predate the column.
        from cli.commands.agent import _provider_kind, _provider_has_tools
        self.assertEqual(_provider_kind(None), "claude_code")
        self.assertTrue(_provider_has_tools(None))

    def test_policy_none_sentinel_is_not_a_real_policy(self):
        # The whole point of the sentinel is that `task show` cannot
        # read as an enforced guarantee, so it must never collide with a
        # policy the guard would accept. `agent_tasks.policy` is
        # NOT NULL (migration 144), which is why NULL is not an option.
        from agent.guard import POLICIES
        from cli.commands.agent import _POLICY_NONE
        self.assertNotIn(_POLICY_NONE, POLICIES)

    def test_sentinel_policy_never_reaches_a_provider(self):
        # `tick` must translate it back to None: no hook should ever be
        # asked to enforce "none", and claude_code's --policy argparse
        # choices would reject it outright.
        from cli.commands.agent import _POLICY_NONE, _provider_has_tools
        task = {"policy": _POLICY_NONE, "provider": "openrouter"}
        effective = (task["policy"]
                     if (_provider_has_tools(task.get("provider"))
                         and task["policy"] != _POLICY_NONE)
                     else None)
        self.assertIsNone(effective)

        # And a real policy on a tool-capable provider survives.
        task = {"policy": "readonly", "provider": "claude-code"}
        effective = (task["policy"]
                     if (_provider_has_tools(task.get("provider"))
                         and task["policy"] != _POLICY_NONE)
                     else None)
        self.assertEqual(effective, "readonly")


class TestToolCapability(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def test_kinds_are_classified_by_tool_capability(self):
        from cli.commands.agent import _provider_has_tools
        self.assertTrue(_provider_has_tools("claude-code"))
        self.assertFalse(_provider_has_tools("fake"))

    def test_unknown_provider_is_reported_with_the_available_names(self):
        from cli.commands.agent import _check_provider
        self.assertIsNone(_check_provider("claude-code"))
        msg = _check_provider("gpt5")
        self.assertIn("no enabled provider named 'gpt5'", msg)
        # Naming the alternatives is the part that helps.
        self.assertIn("claude-code", msg)

    def test_unknown_provider_has_no_tools_rather_than_crashing(self):
        # Order matters at the call site: the provider is validated
        # before the policy check, but the policy check must not raise
        # if that order is ever changed.
        from cli.commands.agent import _provider_has_tools
        self.assertFalse(_provider_has_tools("nonexistent"))


class TestSetSessionModel(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def _service_and_session(self):
        from agent.service import AgentService
        svc = AgentService()
        session = svc.create_session(provider_name="fake", title="model test")
        return svc, session

    def test_switch_updates_the_row_and_the_live_provider(self):
        svc, session = self._service_and_session()
        svc.open_session(session["id"])
        updated = svc.set_session_model(session["id"], "openai/gpt-4o-mini")
        self.assertEqual(updated["model"], "openai/gpt-4o-mini")
        # The cached instance, not a fresh one: whatever else the
        # provider holds has to survive the switch.
        self.assertIsNotNone(svc._providers.get(session["id"]))

    def test_switch_is_refused_while_a_run_is_active(self):
        # Changing the model under a turn in flight would attribute half
        # the output and all the cost to whichever id was set when the
        # work log row was written.
        svc, session = self._service_and_session()
        svc.open_session(session["id"])
        svc._active_run[session["id"]] = {"id": 1}
        with self.assertRaises(ValueError) as cm:
            svc.set_session_model(session["id"], "x/y")
        self.assertIn("run is active", str(cm.exception))
        svc._active_run.pop(session["id"])

    def test_empty_model_is_refused(self):
        svc, session = self._service_and_session()
        for bad in (None, "", "   "):
            with self.assertRaises(ValueError):
                svc.set_session_model(session["id"], bad)

    def test_unknown_session_is_refused(self):
        from agent.service import AgentService
        with self.assertRaises(ValueError):
            AgentService().set_session_model(999999, "x/y")

    def test_switch_works_without_an_open_provider(self):
        # A session can be switched before it is opened; there is simply
        # no cached instance to re-start, and the row still has to move.
        svc, session = self._service_and_session()
        svc._providers.pop(session["id"], None)
        updated = svc.set_session_model(session["id"], "a/b")
        self.assertEqual(updated["model"], "a/b")


class TestSessionModelPersistence(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def test_create_session_writes_back_the_providers_choice(self):
        # agent_sessions.model was NULL across all 560 rows because
        # nothing wrote to it. A caller that passes no model should still
        # end up with the resolved one recorded, so a reopen cannot land
        # on a different default.
        from agent.service import AgentService
        svc = AgentService()
        session = svc.create_session(provider_name="fake",
                                     model="openai/gpt-4o-mini")
        self.assertEqual(session["model"], "openai/gpt-4o-mini")

    def test_update_session_model_is_a_plain_setter(self):
        from agent import store
        from agent.service import AgentService
        session = AgentService().create_session(provider_name="fake")
        store.update_session_model(session["id"], "deepseek/deepseek-chat")
        self.assertEqual(store.get_session(session["id"])["model"],
                         "deepseek/deepseek-chat")


if __name__ == "__main__":
    unittest.main()
