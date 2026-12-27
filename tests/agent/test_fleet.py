"""Tests for the fleet roster: bucket classification and ask liveness.

`classify_fleet_row` is pure, so most of this needs no database — which is
the reason the bucket rules live in a separate function from the query that
feeds them.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
from tests.agent.conftest import setup_test_db, teardown_test_db

NOW = datetime(2026, 10, 15, 12, 0, 0)


def stamp(**delta):
    """A `YYYY-MM-DD HH:MM:SS` stamp offset from NOW, e.g. stamp(hours=3)."""
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def row(**overrides):
    """A fleet row with everything quiet, for overriding one field at a time."""
    base = {
        "id": 1,
        "status": "waiting",
        "updated_at": stamp(minutes=1),
        "last_event_at": stamp(minutes=1),
        "msg_count": 4,
        "pending_asks": 0,
        "live_asks": 0,
        "dead_asks": 0,
        "pending_msgs": 0,
        "pending_decisions": 0,
        "findings": 0,
        "todos_open": 0,
        "questions_open": 0,
        "run_error": None,
    }
    base.update(overrides)
    return base


class TestClassify(unittest.TestCase):
    """The bucket rules, in priority order."""

    def classify(self, **overrides):
        from agent.store import classify_fleet_row
        return classify_fleet_row(row(**overrides), now=NOW)

    def test_live_ask_is_needs_input(self):
        got = self.classify(status="running", live_asks=1, pending_asks=1)
        self.assertEqual(got["bucket"], "needs_input")
        self.assertIn("1 question pending", got["reason"])

    def test_live_ask_outranks_running(self):
        """A blocked agent is not 'working' just because its row says so."""
        got = self.classify(status="running", live_asks=2, pending_asks=2,
                            last_event_at=stamp(seconds=5))
        self.assertEqual(got["bucket"], "needs_input")
        self.assertIn("2 questions pending", got["reason"])

    def test_expired_ask_is_not_needs_input(self):
        """Past the handler's deadline nobody is polling for the answer.

        The regression this guards: 16 asks 8-27 days old, every one of them
        unanswerable, all of them queued as work by a naive count.
        """
        got = self.classify(status="interrupted", pending_asks=1, dead_asks=1)
        self.assertEqual(got["bucket"], "attention")
        self.assertIn("expired unanswered", got["reason"])

    def test_pending_decision_is_needs_input(self):
        got = self.classify(pending_decisions=1)
        self.assertEqual(got["bucket"], "needs_input")
        self.assertIn("decision", got["reason"])

    def test_running_with_fresh_heartbeat_is_working(self):
        got = self.classify(status="running", last_event_at=stamp(seconds=10))
        self.assertEqual(got["bucket"], "working")
        self.assertFalse(got["stalled"])

    def test_running_with_dead_heartbeat_is_flagged_stalled(self):
        got = self.classify(status="running", last_event_at=stamp(hours=2))
        self.assertEqual(got["bucket"], "working")
        self.assertTrue(got["stalled"])
        self.assertIn("no event for", got["reason"])

    def test_stall_threshold_is_configurable(self):
        from agent.store import classify_fleet_row
        r = row(status="running", last_event_at=stamp(minutes=4))
        self.assertTrue(classify_fleet_row(r, now=NOW)["stalled"])
        self.assertFalse(
            classify_fleet_row(r, stall_seconds=3600, now=NOW)["stalled"])

    def test_failed_is_attention_with_error_gist(self):
        got = self.classify(
            status="failed",
            run_error="idle_timeout; open_tools=['toolu_01XKSBthxKq8JSJ']")
        self.assertEqual(got["bucket"], "attention")
        self.assertEqual(got["reason"], "failed: idle_timeout")
        self.assertNotIn("toolu_", got["reason"])

    def test_interrupted_is_attention_not_done(self):
        """An interrupted run is resumable and must not look finished."""
        got = self.classify(status="interrupted")
        self.assertEqual(got["bucket"], "attention")
        self.assertIn("resumable", got["reason"])

    def test_attention_ages_out_to_idle(self):
        """A bucket with no aging rule is an archive, not a queue."""
        got = self.classify(status="interrupted", updated_at=stamp(days=9),
                            last_event_at=stamp(days=9))
        self.assertEqual(got["bucket"], "idle")

    def test_an_aged_out_failure_still_says_what_happened(self):
        got = self.classify(status="failed", run_error="idle_timeout; x=[1]",
                            updated_at=stamp(days=9),
                            last_event_at=stamp(days=9))
        self.assertEqual(got["bucket"], "idle")
        self.assertIn("idle_timeout", got["reason"])
        self.assertIn("9d ago", got["reason"])

    def test_a_recent_failure_stays_in_attention(self):
        got = self.classify(status="failed", updated_at=stamp(hours=6),
                            last_event_at=stamp(hours=6))
        self.assertEqual(got["bucket"], "attention")

    def test_a_live_ask_outranks_attention_aging(self):
        """Age must not bury a session that is actually blocked on you."""
        got = self.classify(status="interrupted", live_asks=1, pending_asks=1,
                            updated_at=stamp(days=9),
                            last_event_at=stamp(days=9))
        self.assertEqual(got["bucket"], "needs_input")

    def test_waiting_is_done_and_your_turn(self):
        got = self.classify(status="waiting")
        self.assertEqual(got["bucket"], "done")
        self.assertEqual(got["reason"], "your turn")

    def test_open_questions_change_the_reason_not_the_bucket(self):
        got = self.classify(status="waiting", questions_open=2)
        self.assertEqual(got["bucket"], "done")
        self.assertIn("2 open question", got["reason"])

    def test_done_ages_out_to_idle(self):
        got = self.classify(status="waiting", updated_at=stamp(days=9),
                            last_event_at=stamp(days=9))
        self.assertEqual(got["bucket"], "idle")
        self.assertIn("idle 9d", got["reason"])

    def test_idle_cutoff_is_configurable(self):
        from agent.store import classify_fleet_row
        r = row(status="waiting", updated_at=stamp(days=3),
                last_event_at=stamp(days=3))
        self.assertEqual(classify_fleet_row(r, now=NOW)["bucket"], "idle")
        self.assertEqual(
            classify_fleet_row(r, idle_days=30, now=NOW)["bucket"], "done")

    def test_never_started_is_idle(self):
        got = self.classify(status="created", msg_count=0)
        self.assertEqual(got["bucket"], "idle")
        self.assertEqual(got["reason"], "never started")

    def test_falls_back_to_pending_asks_without_the_live_split(self):
        """Rows from `list_sessions` have no live/dead columns."""
        from agent.store import classify_fleet_row
        legacy = {"id": 1, "status": "running", "updated_at": stamp(minutes=1),
                  "pending_asks": 1, "msg_count": 3}
        self.assertEqual(classify_fleet_row(legacy, now=NOW)["bucket"],
                         "needs_input")

    def test_missing_timestamps_do_not_raise(self):
        from agent.store import classify_fleet_row
        got = classify_fleet_row({"id": 1, "status": "waiting"}, now=NOW)
        self.assertEqual(got["bucket"], "done")
        self.assertIsNone(got["age_seconds"])


class TestStep(unittest.TestCase):
    """What a running session is doing, as the roster shows it."""

    def event(self, kind, tool_id=None, summary=None, name="Bash", limit=None,
              **ago):
        return {"event_type": kind, "tool_id": tool_id, "summary": summary,
                "tool_name": name, "tool_limit": limit,
                "created_at": stamp(**(ago or {"seconds": 0}))}

    def reason(self, *events, **overrides):
        from agent.store import classify_fleet_row, describe_step
        overrides.setdefault("last_event_at", events[-1]["created_at"])
        return classify_fleet_row(
            row(status="running", step=describe_step(events, NOW),
                run_started_at=stamp(minutes=5, seconds=10), **overrides),
            now=NOW)

    def test_a_command_shows_its_time_its_limit_and_the_turn(self):
        got = self.reason(self.event("tool.started", "a", "Bash(Run the tests (all))",
                                     limit=290, seconds=72))
        self.assertEqual(got["reason"], "Running: Run the tests (all) · 1m 12s "
                         "██░░░░░░░░ of 4m 50s allowed · turn 5m 10s")

    def test_a_finished_or_failed_tool_is_not_the_step(self):
        got = self.reason(self.event("tool.started", "a", "Bash(One)", seconds=9),
                          self.event("tool.started", "b", "Bash(Two)", seconds=8),
                          self.event("tool.failed", "a", seconds=4))
        self.assertTrue(got["reason"].startswith("Running: Two · 8s"))
        got = self.reason(self.event("tool.started", "a", "Bash(One)", seconds=9),
                          self.event("tool.completed", "a", seconds=4))
        self.assertTrue(got["reason"].startswith("Thinking · 4s"))

    def test_tools_running_together_are_counted(self):
        got = self.reason(self.event("tool.started", "a", "Bash(One)", seconds=2),
                          self.event("tool.started", "b", "Read(x.py)", name="Read"))
        self.assertIn("Running: One (+1 more) · 2s", got["reason"])

    def test_a_long_command_inside_its_limit_is_not_stalled(self):
        """It says nothing until it ends, which is not the provider dying."""
        event = self.event("tool.started", "a", "Bash(Build)", limit=600, minutes=5)
        self.assertFalse(self.reason(event)["stalled"])
        event = self.event("tool.started", "a", "Bash(Build)", limit=120, minutes=5)
        got = self.reason(event)
        self.assertTrue(got["stalled"])
        self.assertIn("last seen Running: Build", got["reason"])

    def test_silence_without_a_limit_is_still_stalled(self):
        event = self.event("tool.started", "a", "Agent(Look)", name="Agent", minutes=5)
        self.assertTrue(self.reason(event)["stalled"])

    def test_a_question_and_a_wait_read_as_what_they_are(self):
        got = self.reason(self.event("tool.started", "a", "mcp__templedb__templedb_ask_user",
                                     name="mcp__templedb__templedb_ask_user"))
        self.assertIn("Waiting for your answer", got["reason"])
        got = self.reason(self.event("tool.started", "a", "Bash(Wait for the deploy)"))
        self.assertTrue(got["reason"].startswith("Wait for the deploy · 0s"))

    def test_a_label_cut_short_loses_its_wrapper_too(self):
        got = self.reason(self.event("tool.started", "a", "Bash(cat > notes <<'E'"))
        self.assertTrue(got["reason"].startswith("Running: cat > notes <<'E' · 0s"))

    def test_no_events_yet_falls_back(self):
        from agent.store import describe_step
        self.assertIsNone(describe_step([], NOW))


class TestErrorGist(unittest.TestCase):

    def test_keeps_first_clause(self):
        from agent.store import _error_gist
        self.assertEqual(_error_gist("boom; details=[1,2,3]"), "boom")

    def test_keeps_first_line(self):
        from agent.store import _error_gist
        self.assertEqual(_error_gist("boom\nTraceback..."), "boom")

    def test_truncates(self):
        from agent.store import _error_gist
        self.assertEqual(len(_error_gist("x" * 200)), 48)

    def test_handles_none(self):
        from agent.store import _error_gist
        self.assertEqual(_error_gist(None), "")


class TestHumanizeAge(unittest.TestCase):

    def test_units(self):
        from agent.store import _humanize_age
        self.assertEqual(_humanize_age(30), "30s")
        self.assertEqual(_humanize_age(600), "10m")
        self.assertEqual(_humanize_age(7200), "2h")
        self.assertEqual(_humanize_age(200000), "2d")
        self.assertEqual(_humanize_age(None), "?")


class TestFleetQuery(unittest.TestCase):
    """The DB-backed half: counts, ordering, and ask expiry."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def test_fleet_returns_rows_and_counts(self):
        from agent.store import (create_session, update_session_status, fleet,
                                 FLEET_BUCKET_ORDER)
        session = create_session('fake')
        update_session_status(session['id'], 'waiting')

        result = fleet(include_test_providers=True)
        self.assertIn('rows', result)
        self.assertIn('counts', result)
        self.assertEqual(set(result['counts']), set(FLEET_BUCKET_ORDER))
        ours = [r for r in result['rows'] if r['id'] == session['id']]
        self.assertEqual(len(ours), 1)
        for key in ('bucket', 'reason', 'age_label', 'live_asks', 'dead_asks'):
            self.assertIn(key, ours[0])

    def test_rows_are_ordered_by_bucket_priority(self):
        from agent.store import fleet, FLEET_BUCKET_ORDER
        order = {b: i for i, b in enumerate(FLEET_BUCKET_ORDER)}
        rows = fleet(include_test_providers=True)['rows']
        seen = [order[r['bucket']] for r in rows]
        self.assertEqual(seen, sorted(seen))

    def test_live_ask_lands_the_session_in_needs_input(self):
        from agent.store import (create_session, update_session_status,
                                 create_pending_ask, fleet)
        session = create_session('fake')
        update_session_status(session['id'], 'running')
        create_pending_ask('ask-live-1', session['id'], 'question',
                           {'questions': [{'question': 'which?'}]})

        rows = fleet(include_test_providers=True)['rows']
        hit = next(r for r in rows if r['id'] == session['id'])
        self.assertEqual(hit['bucket'], 'needs_input')
        self.assertEqual(hit['live_asks'], 1)

    def test_a_running_row_carries_its_step_from_the_event_log(self):
        from agent.store import (create_session, update_session_status,
                                 create_run, add_event, fleet)
        session = create_session('fake')
        run = create_run(session['id'])
        update_session_status(session['id'], 'running')
        add_event(run['id'], 'run.started', 'Working')
        for tool_id, label in (('a', 'Bash(Old)'), ('b', 'Bash(Build it)')):
            add_event(run['id'], 'tool.started', label,
                      {'tool_id': tool_id, 'tool_name': 'Bash', 'tool_limit': 120})
        add_event(run['id'], 'tool.completed', 'Bash(Old)', {'tool_id': 'a'})

        rows = fleet(include_test_providers=True)['rows']
        hit = next(r for r in rows if r['id'] == session['id'])
        self.assertEqual(hit['step']['limit'], 120)
        self.assertTrue(hit['reason'].startswith('Running: Build it · '),
                        hit['reason'])

    def test_expire_stale_asks_only_touches_old_rows(self):
        from agent.store import (create_session, create_pending_ask,
                                 get_pending_ask, expire_stale_asks,
                                 pending_asks)
        from db_utils import execute
        session = create_session('fake')
        create_pending_ask('ask-old-1', session['id'], 'question',
                           {'questions': [{'question': 'stale?'}]})
        create_pending_ask('ask-new-1', session['id'], 'question',
                           {'questions': [{'question': 'fresh?'}]})
        execute("UPDATE agent_pending_asks SET created_at = "
                "datetime('now', '-3 days') WHERE ask_id = ?", ('ask-old-1',))

        live_ids = {a['ask_id'] for a in pending_asks(session_id=session['id'],
                                                      only_live=True)}
        self.assertIn('ask-new-1', live_ids)
        self.assertNotIn('ask-old-1', live_ids)

        expire_stale_asks()
        self.assertEqual(get_pending_ask('ask-old-1')['status'], 'expired')
        self.assertEqual(get_pending_ask('ask-new-1')['status'], 'pending')

    def test_project_filter(self):
        from agent.store import create_session, fleet
        from db_utils import query_one
        create_session('fake')
        project = query_one("SELECT id FROM projects LIMIT 1")
        if not project:
            self.skipTest("no projects in the test DB")
        rows = fleet(project_id=project['id'],
                     include_test_providers=True)['rows']
        self.assertTrue(all(r['project_id'] == project['id'] for r in rows))


class TestTestProviderExclusion(unittest.TestCase):
    """Stub-provider sessions are not fleet work.

    The `fake` provider writes into this same database from the agent
    tests and nothing cleans up after it. On the live DB that reached 257
    of 345 sessions, and since the roster takes the newest 200 it put 126
    stub rows on screen and pushed 14 real sessions off the bottom.
    """

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def test_fake_sessions_are_hidden_by_default(self):
        from agent.store import create_session, fleet
        session = create_session('fake')
        ids = [r['id'] for r in fleet()['rows']]
        self.assertNotIn(session['id'], ids)

    def test_fake_sessions_appear_when_asked_for(self):
        from agent.store import create_session, fleet
        session = create_session('fake')
        ids = [r['id'] for r in fleet(include_test_providers=True)['rows']]
        self.assertIn(session['id'], ids)

    def test_exclusion_is_by_kind_not_name(self):
        """A second stub provider under any name is excluded too."""
        from agent.store import create_session, fleet, list_providers
        from db_utils import execute
        execute("INSERT INTO agent_providers (name, provider_kind) "
                "VALUES (?, ?)", ('stub-two', 'fake'))
        self.assertIn('stub-two', [p['name'] for p in list_providers()])
        session = create_session('stub-two')
        ids = [r['id'] for r in fleet()['rows']]
        self.assertNotIn(session['id'], ids)

    def test_total_and_truncated_ignore_hidden_providers(self):
        """The count a user is shown must match the rows they can see."""
        from agent.store import create_session, fleet
        create_session('fake')
        result = fleet()
        self.assertEqual(result['total'], len(result['rows']))
        self.assertEqual(result['truncated'], 0)


class TestTruncationIsVisible(unittest.TestCase):
    """A limit that hides rows has to say so.

    Silent truncation is what let the stub-provider flood go unnoticed:
    at `--limit 200` the roster looked complete at any fleet size.
    """

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    # Sessions accumulate across classes in the shared test DB, so these
    # assert on deltas and on internal consistency rather than on absolute
    # counts — an absolute expectation here passes alone and fails in suite.
    def make_sessions(self, n):
        from agent.store import create_session
        return [create_session('fake')['id'] for _ in range(n)]

    def total(self):
        from agent.store import fleet_total
        return fleet_total(include_test_providers=True)

    def test_truncated_counts_the_rows_the_limit_hid(self):
        from agent.store import fleet
        before = self.total()
        self.make_sessions(5)
        result = fleet(limit=2, include_test_providers=True)
        self.assertEqual(result['total'], before + 5)
        self.assertEqual(len(result['rows']), 2)
        self.assertEqual(result['truncated'], result['total'] - 2)

    def test_nothing_truncated_when_the_limit_is_generous(self):
        from agent.store import fleet
        self.make_sessions(3)
        result = fleet(limit=10_000, include_test_providers=True)
        self.assertEqual(result['truncated'], 0)
        self.assertEqual(result['total'], len(result['rows']))

    def test_truncated_is_a_count_not_a_flag(self):
        """Regression guard: computed as len(fetched) - limit over an
        over-fetch of one, this could only ever be 0 or 1 — a number that
        answers a yes/no question. With many rows hidden it must exceed 1.
        """
        from agent.store import fleet
        self.make_sessions(9)
        result = fleet(limit=1, include_test_providers=True)
        self.assertEqual(result['truncated'], result['total'] - 1)
        self.assertGreater(result['truncated'], 1)

    def test_total_respects_the_project_filter(self):
        from agent.store import fleet, fleet_total
        before = self.total()
        self.make_sessions(4)
        self.assertEqual(self.total(), before + 4)
        # Nothing in this DB belongs to project 999999.
        self.assertEqual(fleet_total(project_id=999999,
                                     include_test_providers=True), 0)
        self.assertEqual(fleet(project_id=999999,
                               include_test_providers=True)['truncated'], 0)


class TestAskRespondCommand(unittest.TestCase):
    """The CLI responder — what the roster's `a' key actually shells out to."""

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def make_ask(self, ask_id, questions, age_days=0):
        from agent.store import create_session, create_pending_ask
        from db_utils import execute
        session = create_session('fake')
        create_pending_ask(ask_id, session['id'], 'question',
                           {'questions': questions})
        if age_days:
            execute("UPDATE agent_pending_asks SET created_at = "
                    "datetime('now', ?) WHERE ask_id = ?",
                    (f'-{age_days} days', ask_id))
        return session['id']

    def respond(self, **kwargs):
        from argparse import Namespace
        from cli.commands.agent import AgentCommands
        args = Namespace(question=None, force=False, **kwargs)
        return AgentCommands().ask_respond(args)

    def test_answers_a_live_single_question_ask(self):
        import json
        from agent.store import get_pending_ask
        self.make_ask('cli-live', [{'question': 'which branch?'}])
        self.assertEqual(self.respond(ask_id='cli-live', answer='main'), 0)
        row = get_pending_ask('cli-live')
        self.assertEqual(row['status'], 'responded')
        self.assertEqual(json.loads(row['response']),
                         {'answers': {'which branch?': 'main'}})

    def test_accepts_an_unambiguous_prefix(self):
        from agent.store import get_pending_ask
        self.make_ask('cli-prefix-abc', [{'question': 'go?'}])
        self.assertEqual(self.respond(ask_id='cli-prefix', answer='yes'), 0)
        self.assertEqual(get_pending_ask('cli-prefix-abc')['status'],
                         'responded')

    def test_refuses_an_undeliverable_ask(self):
        from agent.store import get_pending_ask
        self.make_ask('cli-stale', [{'question': 'still there?'}], age_days=3)
        self.assertEqual(self.respond(ask_id='cli-stale', answer='no'), 2)
        self.assertEqual(get_pending_ask('cli-stale')['status'], 'pending')

    def test_force_overrides_the_deadline(self):
        from agent.store import get_pending_ask
        self.make_ask('cli-forced', [{'question': 'anyone?'}], age_days=3)
        from argparse import Namespace
        from cli.commands.agent import AgentCommands
        code = AgentCommands().ask_respond(
            Namespace(ask_id='cli-forced', answer='yes', question=None,
                      force=True))
        self.assertEqual(code, 0)
        self.assertEqual(get_pending_ask('cli-forced')['status'], 'responded')

    def test_multi_question_ask_needs_an_explicit_question(self):
        self.make_ask('cli-multi', [{'question': 'a?'}, {'question': 'b?'}])
        self.assertEqual(self.respond(ask_id='cli-multi', answer='x'), 2)

    def test_unknown_ask_id(self):
        self.assertEqual(self.respond(ask_id='nope-nope', answer='x'), 1)

    def test_already_answered_ask(self):
        self.make_ask('cli-twice', [{'question': 'again?'}])
        self.assertEqual(self.respond(ask_id='cli-twice', answer='once'), 0)
        self.assertEqual(self.respond(ask_id='cli-twice', answer='twice'), 1)


class TestRecordAskResponseDeadline(unittest.TestCase):
    """The deadline belongs to the store, not to one of its two callers.

    `cli/commands/agent.py` checked it; the `ask.respond` protocol handler
    the Emacs buffer and roster use did not, and nine real asks were
    recorded 751-2262s after being asked — answers the MCP poller had
    already stopped waiting for. These cover the chokepoint directly, so
    any future caller inherits the guard.
    """

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def make_ask(self, ask_id, age_days=0):
        from agent.store import create_session, create_pending_ask
        from db_utils import execute
        session = create_session('fake')
        create_pending_ask(ask_id, session['id'], 'question',
                           {'questions': [{'question': 'q?'}]})
        if age_days:
            execute("UPDATE agent_pending_asks SET created_at = "
                    "datetime('now', ?) WHERE ask_id = ?",
                    (f'-{age_days} days', ask_id))
        return session['id']

    def test_records_a_live_answer(self):
        from agent.store import record_ask_response, get_pending_ask
        self.make_ask('store-live')
        self.assertTrue(record_ask_response('store-live', {'answers': {}}))
        self.assertEqual(get_pending_ask('store-live')['status'], 'responded')

    def test_refuses_an_answer_past_the_deadline(self):
        from agent.store import record_ask_response, get_pending_ask
        self.make_ask('store-stale', age_days=3)
        self.assertFalse(record_ask_response('store-stale', {'answers': {}}))
        row = get_pending_ask('store-stale')
        self.assertEqual(row['status'], 'expired')
        self.assertIsNone(row['response'])

    def test_force_records_even_after_the_refusal_expired_it(self):
        """The documented next move must stay possible.

        Refusing and expiring in one step would otherwise strand the row:
        attempt one expires it, and the --force retry finds nothing pending.
        """
        from agent.store import record_ask_response, get_pending_ask
        self.make_ask('store-revive', age_days=3)
        self.assertFalse(record_ask_response('store-revive', {'answers': {}}))
        self.assertEqual(get_pending_ask('store-revive')['status'], 'expired')
        self.assertTrue(record_ask_response(
            'store-revive', {'answers': {'q?': 'late'}}, force=True))
        self.assertEqual(get_pending_ask('store-revive')['status'],
                         'responded')

    def test_force_never_overwrites_a_real_answer(self):
        import json
        from agent.store import record_ask_response, get_pending_ask
        self.make_ask('store-answered')
        self.assertTrue(record_ask_response(
            'store-answered', {'answers': {'q?': 'first'}}))
        self.assertFalse(record_ask_response(
            'store-answered', {'answers': {'q?': 'second'}}, force=True))
        row = get_pending_ask('store-answered')
        self.assertEqual(json.loads(row['response']),
                         {'answers': {'q?': 'first'}})

    def test_unknown_ask_id_is_false_not_an_error(self):
        from agent.store import record_ask_response
        self.assertFalse(record_ask_response('no-such-ask', {'answers': {}}))

    def test_deadline_is_injectable_for_callers_with_other_policies(self):
        from agent.store import record_ask_response, get_pending_ask
        self.make_ask('store-generous', age_days=1)
        self.assertTrue(record_ask_response(
            'store-generous', {'answers': {}},
            ask_deadline_seconds=90 * 86400))
        self.assertEqual(get_pending_ask('store-generous')['status'],
                         'responded')


class TestResumableLabel(unittest.TestCase):
    """`resumable` must mirror `resume_run`'s precondition, not `status`.

    Classifying from status alone called 93 of 108 interrupted/failed rows
    "resumable" when a resume would raise — which is what trained everyone
    to open a fresh session instead of resuming one.
    """

    def classify(self, **overrides):
        from agent.store import classify_fleet_row
        return classify_fleet_row(row(**overrides), now=NOW)

    def test_pending_user_turn_is_resumable(self):
        got = self.classify(status="interrupted", last_msg_role="user",
                            last_msg_empty=0)
        self.assertTrue(got["resumable"])
        self.assertIn("resumable", got["reason"])

    def test_answered_tail_is_not_resumable(self):
        """An assistant turn with text means the run did answer."""
        got = self.classify(status="interrupted", last_msg_role="assistant",
                            last_msg_empty=0)
        self.assertFalse(got["resumable"])
        self.assertIn("already answered", got["reason"])
        self.assertEqual(got["bucket"], "attention")

    def test_empty_assistant_placeholder_is_still_resumable(self):
        """The stub a dead provider leaves behind is not an answer.

        Six sessions were stranded this way, including #331's
        "do we have the option of using deepseek".
        """
        got = self.classify(status="interrupted", last_msg_role="assistant",
                            last_msg_empty=1)
        self.assertTrue(got["resumable"])
        self.assertIn("resumable", got["reason"])

    def test_no_messages_is_not_resumable(self):
        got = self.classify(status="interrupted", last_msg_role=None,
                            last_msg_empty=0)
        self.assertFalse(got["resumable"])

    def test_unknown_tail_stays_optimistic(self):
        """A `list_sessions` row has no message columns; don't invent a
        verdict for it."""
        got = self.classify(status="interrupted")
        self.assertIsNone(got["resumable"])
        self.assertIn("resumable", got["reason"])


class TestSessionResumable(unittest.TestCase):
    """The single-session helper `ai agent resume` checks before spawning."""

    @classmethod
    def setUpClass(cls):
        setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        setup_test_db()

    def test_empty_assistant_tail_reads_as_resumable(self):
        from agent import store
        session = store.create_session('fake')
        store.add_message(session['id'], 'user', 'do we have deepseek')
        store.add_message(session['id'], 'assistant', '')
        self.assertTrue(store.session_resumable(session['id']))

    def test_answered_tail_reads_as_not_resumable(self):
        from agent import store
        session = store.create_session('fake')
        store.add_message(session['id'], 'user', 'q')
        store.add_message(session['id'], 'assistant', 'a real answer')
        self.assertFalse(store.session_resumable(session['id']))

    def test_empty_session_is_not_resumable(self):
        from agent import store
        session = store.create_session('fake')
        self.assertFalse(store.session_resumable(session['id']))


class TestFleetRollup(unittest.TestCase):
    """The 1000-foot view: one line per project, not per session."""

    @classmethod
    def setUpClass(cls):
        setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        setup_test_db()

    def _session(self, slug, status, tail_role='assistant', tail_text='a'):
        from agent import store
        from db_utils import query_one, execute
        proj = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))
        if not proj:
            execute("INSERT INTO projects (slug, name) VALUES (?, ?)",
                    (slug, slug))
            proj = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))
        session = store.create_session('fake', project_id=proj['id'])
        store.add_message(session['id'], 'user', 'q')
        if tail_role == 'assistant':
            store.add_message(session['id'], 'assistant', tail_text)
        store.update_session_status(session['id'], status)
        return session

    def test_groups_by_project_and_counts_needs_you(self):
        from agent import store
        self._session('alpha', 'waiting')          # done -> needs you
        self._session('alpha', 'waiting')
        self._session('beta', 'running')           # working
        rollup = {a['slug']: a for a in store.fleet_rollup(include_test_providers=True)}

        self.assertEqual(rollup['alpha']['needs_you'], 2)
        self.assertEqual(rollup['alpha']['sessions'], 2)
        self.assertEqual(rollup['beta']['working'], 1)
        self.assertEqual(rollup['beta']['needs_you'], 0)

    def test_projects_needing_you_sort_first(self):
        from agent import store
        self._session('quiet', 'running')
        self._session('loud', 'waiting')
        slugs = [a['slug'] for a in store.fleet_rollup(include_test_providers=True)]
        self.assertEqual(slugs[0], 'loud')

    def test_counts_resumable_sessions(self):
        from agent import store
        # Tail is a bare user turn -> resumable.
        self._session('gamma', 'interrupted', tail_role='user')
        self._session('gamma', 'interrupted')      # answered -> not
        rollup = {a['slug']: a for a in store.fleet_rollup(include_test_providers=True)}
        self.assertEqual(rollup['gamma']['resumable'], 1)
        self.assertEqual(rollup['gamma']['sessions'], 2)

    def test_sessions_without_a_project_are_kept_not_dropped(self):
        from agent import store
        store.create_session('fake')               # no project_id
        slugs = [a['slug'] for a in store.fleet_rollup(include_test_providers=True)]
        self.assertIn('(no project)', slugs)

    def test_empty_fleet_is_an_empty_list(self):
        from agent import store
        self.assertEqual(store.fleet_rollup(include_test_providers=True), [])


class TestExpireReturnsRowcount(unittest.TestCase):
    """`expire_stale_asks` returned lastrowid, so it reported 0 while
    expiring 16 — a false zero on an irreversible command."""

    @classmethod
    def setUpClass(cls):
        setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        setup_test_db()

    def test_count_matches_rows_expired(self):
        from agent import store
        from db_utils import execute
        session = store.create_session('fake')
        for i in range(3):
            store.create_pending_ask(
                f'stale-{i}', session['id'], 'question',
                {'questions': [{'question': f'q{i}?'}]})
        # Backdate them past the handler deadline.
        execute(
            """UPDATE agent_pending_asks
                  SET created_at = datetime('now', '-2 hours')
                WHERE ask_id LIKE 'stale-%'""")
        self.assertEqual(store.expire_stale_asks(), 3)
        # And idempotent: nothing left to expire.
        self.assertEqual(store.expire_stale_asks(), 0)


if __name__ == '__main__':
    unittest.main()
