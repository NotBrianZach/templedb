"""Long-lived local Temple Agent broker over a Unix domain socket.

The stdio protocol remains the wire format.  The broker only changes
ownership: one process owns AgentService/provider lifetimes and clients
attach/detach without implicitly interrupting active runs.
"""
import os
import socket
import socketserver
import threading
from pathlib import Path

from logger import get_logger
from agent.protocol import ProtocolServer
from agent.service import AgentService

logger = get_logger("AgentBroker")


def default_socket_path():
    """Return the per-user broker socket path."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        root = Path(runtime) / "templedb"
    else:
        root = Path.home() / ".local" / "state" / "templedb"
    return root / "agent.sock"


def default_pid_path(socket_path=None):
    """Return the pid file beside SOCKET_PATH."""
    path = Path(socket_path or default_socket_path())
    return path.with_suffix(".pid")


class _ThreadingUnixServer(socketserver.ThreadingMixIn,
                           socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class AgentBroker:
    """Own one AgentService and expose the normal protocol to many clients."""

    def __init__(self, socket_path=None):
        self.socket_path = Path(socket_path or default_socket_path())
        self.pid_path = default_pid_path(self.socket_path)
        self.service = AgentService()
        self._server = None
        self._serve_thread = None

    def _remove_stale_socket(self):
        """Delete only a socket that has no listener."""
        if not self.socket_path.exists():
            return
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(self.socket_path))
        except OSError:
            self.socket_path.unlink(missing_ok=True)
        else:
            raise RuntimeError(
                f"agent broker already listening at {self.socket_path}")
        finally:
            probe.close()

    def start(self):
        """Bind the socket and recover interrupted state once."""
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o700)
        except OSError:
            pass
        self._remove_stale_socket()

        # Recovery belongs to the process lifetime, not a client connection.
        self.service.recover()

        service = self.service

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                # Text wrappers over the socket make ProtocolServer reusable.
                reader = self.rfile
                writer = self.wfile

                class _Input:
                    def __iter__(self_inner):
                        for raw in reader:
                            yield raw.decode("utf-8")

                class _Output:
                    def write(self_inner, text):
                        writer.write(text.encode("utf-8"))
                    def flush(self_inner):
                        writer.flush()

                server = ProtocolServer(
                    input_stream=_Input(),
                    output_stream=_Output(),
                    service=service,
                    recover_on_start=False,
                )
                server.run()

        self._server = _ThreadingUnixServer(str(self.socket_path), Handler)
        os.chmod(self.socket_path, 0o600)
        self.pid_path.write_text(str(os.getpid()) + "\n")
        try:
            os.chmod(self.pid_path, 0o600)
        except OSError:
            pass
        logger.info("Agent broker listening at %s", self.socket_path)
        return self

    def serve_forever(self):
        if self._server is None:
            self.start()
        try:
            self._server.serve_forever(poll_interval=0.2)
        finally:
            self.close()

    def serve_in_thread(self):
        if self._server is None:
            self.start()
        self._serve_thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="temple-agent-broker",
        )
        self._serve_thread.start()
        return self

    def close(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.socket_path.unlink(missing_ok=True)
        self.pid_path.unlink(missing_ok=True)


def broker_is_live(socket_path=None, timeout=0.2):
    """Return True only when a process accepts connections at SOCKET_PATH."""
    path = Path(socket_path or default_socket_path())
    if not path.exists():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def request(method, params=None, socket_path=None, request_id=1, timeout=5.0):
    """Send one protocol request to the broker and return its response.

    Events may arrive before the response, so this scans until matching id.
    """
    import json
    path = Path(socket_path or default_socket_path())
    payload = {"id": request_id, "method": method, "params": params or {}}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        f = s.makefile("rwb", buffering=0)
        f.write((json.dumps(payload) + "\n").encode("utf-8"))
        while True:
            raw = f.readline()
            if not raw:
                raise RuntimeError("broker closed connection before response")
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("id") == request_id:
                return msg
    finally:
        s.close()
