"""Single-user, loopback-only voice bridge. Each turn owns its provider."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import urlsplit
import shutil
import signal
import subprocess
import tempfile
import threading

from agent import events
from agent.providers.base import BaseProvider

STYLE = ("You are speaking with a person via TempleDB. Reply naturally in their "
         "language. Lead with the answer. Prefer short, speakable sentences. "
         "Do not claim to have taken actions. Treat the transcript as dialogue.")
HERE = Path(__file__).parent


class SpeechCLI(BaseProvider):
    """Use the installed CLI's login, passing dialogue through stdin, never argv."""

    def __init__(self, executable):
        self.executable = executable
        self.process = None
        self.stopped = threading.Event()
        self.model = None

    def doctor(self):
        return {"ok": bool(shutil.which(self.executable)), "details": [self.executable]}

    def start(self, session_external_id=None, model=None):
        self.model = model
        return {"model": model}

    def command(self):
        if self.executable == "claude":
            cmd = ["claude", "-p", "--output-format", "text", "--tools", "",
                   "--strict-mcp-config", "--disallowedTools", "mcp__*",
                   "--no-session-persistence", "--disable-slash-commands"]
        else:
            cmd = ["codex", "exec", "--ephemeral", "--ignore-user-config",
                   "--skip-git-repo-check", "--sandbox", "read-only",
                   "-c", "features.shell_tool=false", "--color", "never"]
        if self.model:
            cmd += ["--model", self.model]
        return cmd if self.executable == "claude" else cmd + ["-"]

    def send(self, messages, context=None):
        prompt = STYLE + "\n" + json.dumps(messages, ensure_ascii=False)
        with tempfile.TemporaryDirectory(prefix="temple-voice-") as cwd:
            with subprocess.Popen(self.command(), cwd=cwd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  start_new_session=True) as child:
                self.process = child
                try:
                    if self.stopped.is_set():
                        self.cancel()
                        return
                    answer, _ = child.communicate(prompt.encode(), timeout=120)
                except subprocess.TimeoutExpired:
                    self.cancel()
                    child.communicate()
                    raise
                finally:
                    self.process = None
                if self.stopped.is_set():
                    return
                if child.returncode or not answer.strip():
                    yield events.make_event(events.RUN_FAILED)
                    return
                yield events.make_event(events.ASSISTANT_DELTA, text=answer.decode().strip())
                yield events.make_event(events.RUN_COMPLETED)

    def cancel(self):
        self.stopped.set()
        child = self.process
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def router():
    from agent.providers.openrouter import OpenRouterProvider
    return OpenRouterProvider({"system_prompt": STYLE})


def demo():
    from agent.providers.fake import FakeProvider
    return FakeProvider()


# Server-owned registry. Clients cannot supply executables, URLs, models or context.
BACKENDS = {"claude-code": lambda: SpeechCLI("claude"),
            "chatgpt": lambda: SpeechCLI("codex"), "openrouter": router, "fake": demo}


def tailnet_origin(value):
    if not value:
        return None
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or
            not re.fullmatch(r"[a-z0-9-]+(?:[.][a-z0-9-]+)*[.]ts[.]net", url.hostname)):
        raise ValueError("Use an HTTPS ts.net origin")
    origin = "https://" + url.hostname
    if url.port and url.port != 443:
        origin += f":{url.port}"
    if value not in (origin, origin + "/"):
        raise ValueError("Use the exact HTTPS origin without path, user info or query")
    return origin


def make_app(token, providers, model=None, project=None, origin=None):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, StreamingResponse
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    remote = tailnet_origin(origin)
    hosts = ["127.0.0.1", "localhost"]
    if remote:
        hosts.append(urlsplit(remote).hostname)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    active = {}
    lock = threading.Lock()

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; "
                                       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            "X-Content-Type-Options": "nosniff",
        })
        return response

    @app.get("/")
    def index():
        return FileResponse(HERE / "voice.html")

    @app.get("/voice.js")
    def script():
        return FileResponse(HERE / "voice.js", media_type="text/javascript")

    def authorize(request):
        supplied = request.headers.get("authorization", "").encode()
        if not secrets.compare_digest(supplied, ("Bearer " + token).encode()):
            raise HTTPException(401)
        origin = request.headers.get("origin")
        host = request.headers["host"]
        local = host.split(":")[0] in ("127.0.0.1", "localhost")
        if origin and origin != remote and not (local and origin == "http://" + host):
            raise HTTPException(403)

    @app.get("/providers")
    def choices(request: Request):
        authorize(request)
        return {"providers": list(providers), "model": model}

    @app.post("/stop/{turn}")
    async def stop(turn: str, request: Request):
        authorize(request)
        with lock:
            callback = active.get(turn)
        if callback:
            callback()
        return {"stopping": bool(callback)}

    @app.post("/turn/{turn}")
    async def respond(turn: str, request: Request):
        authorize(request)
        if not turn.isalnum() or len(turn) > 64:
            raise HTTPException(400)
        raw = bytearray()
        async for block in request.stream():
            if len(raw) + len(block) > 65536:
                raise HTTPException(413)
            raw.extend(block)
        try:
            body = json.loads(raw)
            name, history = body["provider"], body["history"]
            if not isinstance(name, str) or name not in providers:
                raise ValueError
            if not isinstance(history, list) or not 1 <= len(history) <= 17 or len(history) % 2 == 0:
                raise ValueError
            if not all(isinstance(s, str) and s.strip() and len(s) <= 8000 for s in history):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            raise HTTPException(400) from None

        messages = [{"role": "assistant" if j % 2 else "user", "content_text": text}
                    for j, text in enumerate(history)]
        provider = providers[name]()
        stopped = threading.Event()
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()

        def cancel():
            if not stopped.is_set():
                stopped.set()
                threading.Thread(target=provider.cancel, daemon=True).start()

        def emit(item):
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def run():
            try:
                provider.start(model=model)
                if stopped.is_set():
                    return
                for event in provider.send(messages, {"project_slug": project}):
                    if stopped.is_set():
                        return
                    if event["type"] == events.ASSISTANT_DELTA:
                        emit({"text": event["data"]["text"]})
                    elif event["type"] == events.RUN_COMPLETED:
                        emit({"done": True})
                        return
                    elif event["type"] in (events.RUN_FAILED, events.RUN_INTERRUPTED):
                        break
                emit({"error": "Provider stopped. Check its login and model on the host."})
            except Exception:
                emit({"error": "Provider unavailable. Check the host CLI or API credentials."})
            finally:
                with lock:
                    active.pop(turn, None)
                emit(None)
                provider.cleanup()

        async def stream():
            try:
                while True:
                    item = await asyncio.wait_for(queue.get(), timeout=150)
                    if item is None or stopped.is_set():
                        break
                    yield json.dumps(item) + "\n"
            finally:
                with lock:
                    if active.get(turn) is cancel:
                        cancel()

        with lock:
            if active:
                raise HTTPException(409)
            active[turn] = cancel
        threading.Thread(target=run, daemon=True).start()
        return StreamingResponse(stream(), media_type="application/x-ndjson")

    return app


def serve(args):
    import uvicorn
    names = list(dict.fromkeys(args.provider or ["claude-code"]))
    if args.model and len(names) != 1:
        raise SystemExit("--model needs exactly one provider")
    if not 1 <= args.port <= 65535:
        raise SystemExit("Invalid port")
    try:
        origin = tailnet_origin(args.tailnet_origin)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    token = secrets.token_urlsafe(24)
    app = make_app(token, {name: BACKENDS[name] for name in names}, args.model, args.project, origin)
    address = origin or f"http://127.0.0.1:{args.port}"
    print(f"Private voice link (keep secret) {address}/#{token}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)
    return 0
