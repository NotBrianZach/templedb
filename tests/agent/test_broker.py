"""Unix-socket broker tests.

The broker should change process ownership, not protocol semantics.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))
from tests.agent.conftest import setup_test_db, teardown_test_db


class TestAgentBroker(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.db_path = setup_test_db()

    @classmethod
    def tearDownClass(cls):
        teardown_test_db()

    def setUp(self):
        from agent.broker import AgentBroker
        self.tmp = tempfile.TemporaryDirectory()
        self.socket_path = Path(self.tmp.name) / "agent.sock"
        self.broker = AgentBroker(self.socket_path).serve_in_thread()

    def tearDown(self):
        self.broker.close()
        self.tmp.cleanup()

    def test_protocol_round_trip_over_socket(self):
        from agent.broker import request, broker_is_live
        self.assertTrue(broker_is_live(self.socket_path))
        response = request(
            "provider.doctor", {"provider": "fake"},
            socket_path=self.socket_path)
        self.assertTrue(response["result"]["ok"])

    def test_service_survives_client_disconnect(self):
        from agent.broker import request

        created = request(
            "session.create", {"provider": "fake"},
            socket_path=self.socket_path)["result"]
        sid = created["id"]

        # request() opens and closes one client connection.  The provider
        # instance must still be owned by the broker's shared AgentService.
        self.assertIn(sid, self.broker.service._providers)

        opened = request(
            "session.open", {"session_id": sid},
            socket_path=self.socket_path)["result"]
        self.assertEqual(opened["session"]["id"], sid)

    def test_close_removes_socket_and_pid_file(self):
        socket_path = self.socket_path
        pid_path = self.broker.pid_path
        self.assertTrue(socket_path.exists())
        self.assertTrue(pid_path.exists())
        self.broker.close()
        self.assertFalse(socket_path.exists())
        self.assertFalse(pid_path.exists())


if __name__ == "__main__":
    unittest.main()
