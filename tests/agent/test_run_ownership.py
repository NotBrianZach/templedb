"""Attaching to a live session must not interrupt it (migration 164).

The bug these cover: `AgentService.open_session` marked any session it
found RUNNING as interrupted, along with its newest run, on the
inference that "it says running and I am only now opening it, so the
process that set that is dead". Under the broker one AgentService
outlives many client connections, so a second client attaching to a
genuinely running session hit that path and killed the DB's view of a
run that was still streaming. The in-memory run stayed `running`, so
the DB and the service disagreed — and the DB is what the roster,
`fleet` and every out-of-process reader believe.
"""
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
from tests.agent.conftest import (
    setup_test_db, teardown_test_db, orphan_run, dead_pid,
)


class TestRunOwnership(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    # --- ownership is recorded, not inferred ------------------------

    def test_create_run_stamps_this_process(self):
        from agent import store
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        self.assertEqual(run['owner_host'], socket.gethostname())
        self.assertEqual(run['owner_pid'], os.getpid())
        # Without a start time the pid is a guess, not an identity.
        self.assertTrue(run['owner_pid_start'])

    def test_live_owner_reads_live(self):
        from agent import store
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        self.assertTrue(store.run_owner_is_live(run))

    def test_dead_owner_reads_dead(self):
        from agent import store
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        orphan_run(run['id'])
        self.assertFalse(store.run_owner_is_live(store.get_run(run['id'])))

    def test_recycled_pid_is_not_the_owner(self):
        """A live pid with a different start time is a different process.

        This is the case a bare pid gets wrong, and it fails in the
        dangerous direction: the run reads as owned forever and can
        never be recovered.
        """
        from agent import store
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        impostor = dict(run)
        impostor['owner_pid_start'] = str(int(run['owner_pid_start']) + 1)
        self.assertFalse(store.run_owner_is_live(impostor))

    def test_unowned_legacy_run_is_recoverable(self):
        """Rows written before migration 164 have no owner to probe."""
        from agent import store
        session = store.create_session('fake')
        run = dict(store.create_run(session['id']))
        run['owner_host'] = None
        run['owner_pid'] = None
        run['owner_pid_start'] = None
        self.assertFalse(store.run_owner_is_live(run))

    def test_another_hosts_run_is_left_alone(self):
        """No /proc for another host means no evidence of death."""
        from agent import store
        session = store.create_session('fake')
        run = dict(store.create_run(session['id']))
        run['owner_host'] = 'some-other-machine'
        run['owner_pid'] = dead_pid()
        self.assertTrue(store.run_owner_is_live(run))

    # --- the actual regression --------------------------------------

    def test_attach_does_not_interrupt_a_live_run(self):
        """The reported broker bug, end to end through open_session."""
        from agent import store
        from agent.service import AgentService
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        store.update_session_status(session['id'], 'running')

        # A second client attaches to the same, genuinely running session.
        opened = AgentService().open_session(session['id'])

        self.assertEqual(opened['status'], 'running')
        self.assertEqual(store.get_run(run['id'])['status'], 'running')

    def test_attach_still_recovers_a_dead_run(self):
        """The fix must not cost us crash recovery."""
        from agent import store
        from agent.service import AgentService
        session = store.create_session('fake')
        run = store.create_run(session['id'])
        orphan_run(run['id'])
        store.update_session_status(session['id'], 'running')

        opened = AgentService().open_session(session['id'])

        self.assertEqual(opened['status'], 'interrupted')
        self.assertEqual(store.get_run(run['id'])['status'], 'interrupted')

    def test_recover_spares_live_runs(self):
        """`recover()` at broker start must skip runs it does not own."""
        from agent import store
        from agent.service import AgentService
        live = store.create_session('fake')
        live_run = store.create_run(live['id'])
        store.update_session_status(live['id'], 'running')

        dead = store.create_session('fake')
        dead_run = store.create_run(dead['id'])
        orphan_run(dead_run['id'])
        store.update_session_status(dead['id'], 'running')

        recovered = AgentService().recover()

        self.assertIn(dead['id'], recovered)
        self.assertNotIn(live['id'], recovered)
        self.assertEqual(store.get_run(live_run['id'])['status'], 'running')
        self.assertEqual(store.get_run(dead_run['id'])['status'], 'interrupted')

    def test_broker_attach_over_socket_preserves_run(self):
        """Same property, exercised through the real socket path."""
        import tempfile
        from pathlib import Path
        from agent import store
        from agent.broker import AgentBroker, request

        session = store.create_session('fake')
        run = store.create_run(session['id'])
        store.update_session_status(session['id'], 'running')

        tmp = tempfile.TemporaryDirectory()
        broker = AgentBroker(Path(tmp.name) / 'agent.sock').serve_in_thread()
        try:
            opened = request(
                'session.open', {'session_id': session['id']},
                socket_path=broker.socket_path)['result']
            self.assertEqual(opened['session']['status'], 'running')
            self.assertEqual(store.get_run(run['id'])['status'], 'running')
        finally:
            broker.close()
            tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
