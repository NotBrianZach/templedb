"""Run with PYTHONPATH=src python -m unittest discover -s tests -p test_voice.py."""
import json
import threading
import unittest
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient
from agent.voice import BACKENDS, SpeechCLI, make_app, tailnet_origin

ORIGIN = "https://machine.example.ts.net:8443"
AUTH = {"Authorization": "Bearer test"}
TURN = {"provider": "fake", "history": ["hello"]}


class VoiceTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(make_app("test", {"fake": BACKENDS["fake"]}, origin=ORIGIN),
                                 base_url="http://127.0.0.1:8423")

    def test_pair(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertIn("speechSynthesis", self.client.get("/voice.js").text)
        self.assertEqual(self.client.get("/providers").status_code, 401)
        self.assertEqual(self.client.post("/turn/x", json=TURN).status_code, 401)
        self.assertEqual(self.client.post("/stop/x").status_code, 401)
        self.assertEqual(self.client.get("/providers", headers=AUTH).json()["providers"], ["fake"])
        for url in ("http://bad.ts.net", "https://example.com", "https://bad.ts.net/a",
                    "https://user@bad.ts.net", "https://*.ts.net", "https://bad.ts.net?x"):
            with self.assertRaises(ValueError):
                tailnet_origin(url)

    def test_command_offers_every_backend(self):
        from cli.commands.ai import VOICE_PROVIDERS
        self.assertEqual(set(VOICE_PROVIDERS), set(BACKENDS))

    def test_serve(self):
        for host in ("127.0.0.1:8423", "machine.example.ts.net:8443"):
            headers = dict(AUTH, origin=ORIGIN, host=host)
            result = self.client.post("/turn/t1", headers=headers, json=TURN)
            self.assertEqual(result.status_code, 200)
            rows = [json.loads(line) for line in result.text.splitlines()]
            self.assertTrue(rows[-1]["done"])
            self.assertIn("Hello", "".join(r.get("text", "") for r in rows))
        self.assertEqual(self.client.post("/turn/a", headers=dict(AUTH, origin="https://other.ts.net"),
                                          json=TURN).status_code, 403)
        self.assertEqual(self.client.get("/", headers={"Host": "other.ts.net"}).status_code, 400)

    def test_validation(self):
        for body in (dict(TURN, provider="chatgpt"), dict(TURN, history=["x", "y"]),
                     dict(TURN, history=[{}]), dict(TURN, history=[" "])):
            self.assertEqual(self.client.post("/turn/t", headers=AUTH, json=body).status_code, 400)
        self.assertEqual(self.client.post("/turn/t", headers=AUTH, content=b"x"*65537).status_code, 413)

    def test_cancel(self):
        started, stopped = threading.Event(), threading.Event()

        class Waiting:
            def start(self, model=None):
                pass

            def send(self, messages, context):
                started.set()
                stopped.wait(3)
                return iter(())

            def cancel(self):
                stopped.set()

            def cleanup(self):
                pass

        client = TestClient(make_app("test", {"fake": Waiting}), base_url="http://localhost")
        thread = threading.Thread(target=lambda: client.post("/turn/a", headers=AUTH, json=TURN))
        thread.start()
        self.assertTrue(started.wait(2))
        self.assertEqual(client.post("/turn/b", headers=AUTH, json=TURN).status_code, 409)
        self.assertFalse(client.post("/stop/b", headers=AUTH).json()["stopping"])
        self.assertTrue(client.post("/stop/a", headers=AUTH).json()["stopping"])
        thread.join(2)
        self.assertTrue(stopped.is_set())
        self.assertFalse(thread.is_alive())

    def test_cli_stdin(self):
        for name in ("chatgpt", "claude-code"):
            provider = BACKENDS[name]()
            provider.start(model="example")
            self.assertIsInstance(provider, SpeechCLI)
            with patch("agent.voice.subprocess.Popen") as popen:
                child = popen.return_value.__enter__.return_value
                child.communicate.return_value = (b"Good morning", None)
                child.returncode = 0
                result = list(provider.send([{"role": "user", "content_text": "--private"}]))
                self.assertEqual(result[0]["data"]["text"], "Good morning")
                self.assertIn(b"--private", child.communicate.call_args.args[0])
                argv = popen.call_args.args[0]
                self.assertNotIn("--private", argv)
                self.assertIn("read-only" if name == "chatgpt" else "--tools", argv)

    def test_router(self):
        post = MagicMock()
        with patch("agent.providers.openrouter._read_api_key", return_value=("test", "env")) as key, \
                patch.dict("sys.modules", {"requests": MagicMock(post=post)}):
            post.return_value.status_code = 200
            post.return_value.iter_lines.return_value = [
                'data: {"choices":[{"delta":{"content":"Hello"}}]}', 'data: [DONE]']
            client = TestClient(make_app("test", {"openrouter": BACKENDS["openrouter"]},
                                         model="example/model", project="my-project"),
                                base_url="http://localhost")
            result = client.post("/turn/x", headers=AUTH,
                                 json={"provider": "openrouter", "history": ["Hi", "Hello", "More"]})
            self.assertIn('"text": "Hello"', result.text)
            key.assert_called_once_with("my-project")
            self.assertEqual(post.call_args.kwargs["json"]["model"], "example/model")
