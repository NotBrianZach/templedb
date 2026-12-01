"""OpenRouterProvider - non-Claude models for Temple Agent.

OpenRouter is a plain chat-completions API, not an agentic harness. That
makes this provider a different shape from `claude_code`, which hands the
entire tool loop to the `claude` CLI and mostly translates its stream:
here there is no subprocess, no MCP config, no PreToolUse hook, and
**no tools**. The model gets the conversation and answers it.

That boundary is deliberate rather than unfinished. The run policies in
`agent/guard.py` are enforced by a Claude Code hook (`--settings` with a
PreToolUse matcher); nothing in a raw chat-completions call goes through
it. A tool-calling loop here would therefore be a second, unguarded path
to Bash and Edit, which is exactly the thing the guard exists to prevent.
Wiring tools means first giving the guard a provider-independent
enforcement point. Until then a session on this provider can read and
reason but cannot act, and `doctor` says so out loud.

What it is good for: conversation with a model that is not Claude —
second opinions, cheap triage of a long paste, a model-vs-model
comparison on the same prompt, and the ~470 models on OpenRouter that
have no CLI of their own.

Streaming shape verified against the live endpoint 2026-12-01:

    data: {"choices":[{"delta":{"content":"Hello"}}]}
    data: {"choices":[{"delta":{"content":""},"finish_reason":"stop"}],
           "usage":{"prompt_tokens":14,"completion_tokens":5,
                    "cost":0.0000051}}
    data: [DONE]

`usage.cost` is real USD off the account's credit, which is why
`usage: {"include": true}` is sent on every request: it is the only way
the work log's `cost_usd` column gets a true number rather than a
price-list estimate. Keepalives arrive as SSE comment lines (`: OPENROUTER
PROCESSING`) and must be skipped, not parsed.
"""
import json
import os
import subprocess
import time

from logger import get_logger
from agent.events import (
    make_event,
    RUN_STARTED, RUN_COMPLETED, RUN_FAILED,
    ASSISTANT_STARTED, ASSISTANT_DELTA, ASSISTANT_COMPLETED,
    PROVIDER_RATE_LIMITED, PROVIDER_LOGIN_REQUIRED,
)
from agent.providers.base import BaseProvider

logger = get_logger("OpenRouterProvider")

API_BASE = "https://openrouter.ai/api/v1"

# Verified present in the catalogue 2026-12-01 (469 models). Cheap and
# long-lived, which is what a default wants to be; `doctor` checks that
# whatever is configured still exists rather than trusting this constant
# to age well.
DEFAULT_MODEL = "openai/gpt-4o-mini"

SECRET_NAME = "OPENROUTER_API_KEY"

# Seconds of socket silence tolerated mid-stream. Far shorter than
# claude_code's 620s, because nothing here can legitimately go quiet for
# minutes: there is no tool call to wait out, just a model emitting
# tokens. A stall is a stall.
STREAM_TIMEOUT_SEC = int(os.environ.get("TEMPLEDB_OPENROUTER_TIMEOUT_SEC", "180"))

# Roles the DB stores vs roles the API accepts. `templedb` is our own
# role for machine-authored notes injected into a conversation; it has no
# API equivalent and reads correctly as a system note. Tool messages are
# dropped outright — this provider never produces tool calls, so a tool
# result in the history can only have come from a session that changed
# providers, and replaying it would reference a tool_call_id the API
# never issued.
_ROLE_MAP = {
    "user": "user",
    "assistant": "assistant",
    "system": "system",
    "templedb": "system",
}

_SYSTEM_PROMPT = (
    "You are a model reached through OpenRouter, running inside TempleDB's "
    "Temple Agent. TempleDB is a SQLite-backed system that tracks projects, "
    "source snapshots, version control, deployments and an entity graph; the "
    "user drives it with a `templedb` CLI. "
    # The honest statement of what this provider can and cannot do. A model
    # that believes it has tools spends the turn announcing commands it
    # cannot run, which reads as a broken integration rather than a
    # deliberate boundary.
    "You have NO tools in this session: you cannot read files, run "
    "commands, or query the database. Everything you know about this "
    "project is what appears in the conversation. If answering needs "
    "something you were not given, say precisely what you need and let the "
    "user paste it, or suggest the `templedb` command that would produce "
    "it. Do not claim to have inspected anything. "
    "Be direct and concrete. Prefer a short answer that commits to a "
    "position over a survey of options."
)


def _read_api_key(project_slug=None):
    """Return (key, source) for the OpenRouter API key, or (None, reason).

    Resolution order, and why it is this order:

    1. ``$OPENROUTER_API_KEY`` — lets a test or a one-off run override
       without touching the DB.
    2. the secret scoped to this session's project.
    3. a global secret (no row in ``project_secret_blobs``).
    4. any stored row, newest first.

    Steps 2-4 exist because the keys actually present here are
    *project-scoped*: on 2026-12-01 both ``OPENROUTER_API_KEY`` blobs
    belonged to projects (bza, woofs_projects) and none was global. The
    obvious implementation — copy `backup.py`'s global-only lookup, which
    filters on ``NOT EXISTS (SELECT 1 FROM project_secret_blobs ...)`` —
    would have found nothing and reported "no key configured" against a
    database holding two working ones.

    Decryption is deliberately not `templedb env var get --secret`: that
    path asks "Decrypt using <keyfile>? [Y/n]" on a tty, and a provider
    running under `ai agent serve` has nobody to answer it.
    """
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if env_key:
        return env_key.strip(), "$OPENROUTER_API_KEY"

    try:
        from db_utils import query_all, query_one
    except ImportError as e:  # pragma: no cover - import wiring only
        return None, f"cannot reach the database: {e}"

    row = None
    source = None
    if project_slug:
        row = query_one(
            """SELECT sb.id, sb.secret_blob
                 FROM secret_blobs sb
                 JOIN project_secret_blobs psb ON psb.secret_blob_id = sb.id
                 JOIN projects p ON p.id = psb.project_id
                WHERE sb.secret_name = ? AND sb.profile = 'default'
                  AND p.slug = ?
                ORDER BY sb.id DESC LIMIT 1""",
            (SECRET_NAME, project_slug),
        )
        if row:
            source = f"secret scoped to project {project_slug}"

    if not row:
        row = query_one(
            """SELECT sb.id, sb.secret_blob FROM secret_blobs sb
                WHERE sb.secret_name = ? AND sb.profile = 'default'
                  AND NOT EXISTS (SELECT 1 FROM project_secret_blobs psb
                                   WHERE psb.secret_blob_id = sb.id)
                ORDER BY sb.id DESC LIMIT 1""",
            (SECRET_NAME,),
        )
        if row:
            source = "global secret"

    if not row:
        rows = query_all(
            """SELECT sb.id, sb.secret_blob FROM secret_blobs sb
                WHERE sb.secret_name = ? AND sb.profile = 'default'
                ORDER BY sb.id DESC LIMIT 1""",
            (SECRET_NAME,),
        )
        row = rows[0] if rows else None
        if row:
            source = "project-scoped secret (no global one stored)"

    if not row:
        return None, (
            f"{SECRET_NAME} is not in secret_blobs. Store it with: "
            f"templedb env var set --global --secret {SECRET_NAME} "
            f"--keys <keyname> <sk-or-...>")

    blob = row["secret_blob"]
    if isinstance(blob, str):
        blob = blob.encode()
    for keyfile in ("~/.age/key.txt", "~/.config/sops/age/keys.txt"):
        path = os.path.expanduser(keyfile)
        if not os.path.isfile(path):
            continue
        try:
            result = subprocess.run(
                ["age", "-d", "-i", path], input=blob,
                capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as e:
            return None, f"age decryption failed: {e}"
        if result.returncode == 0:
            return result.stdout.decode().strip(), source
    return None, (
        f"found {SECRET_NAME} but no age key decrypts it "
        f"(tried ~/.age/key.txt and ~/.config/sops/age/keys.txt)")


class OpenRouterProvider(BaseProvider):
    """Chat-completions provider for every non-Claude model on OpenRouter.

    Config (``agent_providers.config_json``):
      ``default_model``  model id used when a session has none
      ``api_base``       override the endpoint (for a proxy or a test)
      ``max_tokens``     cap the reply length
      ``temperature``    sampling temperature
      ``system_prompt``  replace the built-in system prompt entirely
      ``extra_system``   append to the built-in system prompt
      ``referer``/``title``  OpenRouter attribution headers
    """

    def __init__(self, config=None):
        self._config = config or {}
        self._api_base = (self._config.get("api_base") or API_BASE).rstrip("/")
        self._model = None
        self._cancelled = False
        self._response = None

    # --- lifecycle ---

    def start(self, session_external_id=None, model=None):
        """Select the model. There is no remote session to resume.

        OpenRouter is stateless, so `external_session_id` stays None and
        the service's habit of replaying the whole message history on
        every turn is exactly what this API wants. The *model*, by
        contrast, has to survive a reopen, which is why it is read back
        out of `agent_sessions.model` by `open_session` and handed here.
        """
        self._model = model or self._config.get("default_model") or DEFAULT_MODEL
        return {"external_session_id": None, "model": self._model}

    def doctor(self):
        """Check the key, the account's budget, and the configured model."""
        details = []
        key, source = _read_api_key()
        if not key:
            return {"ok": False, "details": ["No API key"], "error": source}
        details.append(f"API key: {_mask(key)} (from {source})")

        model = self._model or self._config.get("default_model") or DEFAULT_MODEL
        details.append(f"Default model: {model}")

        try:
            import requests
        except ImportError as e:
            return {"ok": False, "details": details,
                    "error": f"requests is not importable: {e}"}

        try:
            resp = requests.get(f"{self._api_base}/key",
                                headers={"Authorization": f"Bearer {key}"},
                                timeout=20)
        except Exception as e:
            return {"ok": False, "details": details,
                    "error": f"cannot reach {self._api_base}: {e}"}
        if resp.status_code == 401:
            return {"ok": False, "details": details,
                    "error": "OpenRouter rejected the key (401). It may be "
                             "revoked — check https://openrouter.ai/keys"}
        if resp.status_code != 200:
            return {"ok": False, "details": details,
                    "error": f"GET /key returned HTTP {resp.status_code}"}

        data = (resp.json() or {}).get("data") or {}
        limit = data.get("limit")
        remaining = data.get("limit_remaining")
        if limit is None:
            details.append("Budget: unlimited")
        else:
            details.append(
                f"Budget: ${remaining} of ${limit} remaining"
                f" ({data.get('limit_reset') or 'no reset'})")
            if remaining is not None and remaining <= 0:
                return {"ok": False, "details": details,
                        "error": "the key's budget is exhausted; every "
                                 "request will 402 until it resets"}

        # Catalogue check. A typo'd or retired model id is otherwise a
        # 400 on the first real message, which surfaces as a failed run
        # rather than as a configuration problem.
        try:
            models = requests.get(f"{self._api_base}/models", timeout=20)
            ids = {m.get("id") for m in (models.json() or {}).get("data", [])}
            if ids:
                details.append(f"Catalogue: {len(ids)} models")
                if model not in ids:
                    return {"ok": False, "details": details,
                            "error": f"model {model!r} is not in OpenRouter's "
                                     f"catalogue — it may have been retired. "
                                     f"Pass --model or set default_model."}
        except Exception as e:
            details.append(f"Catalogue check skipped: {e}")

        details.append("No tools: this provider is conversation-only "
                       "(see the module docstring for why)")
        return {"ok": True, "details": details}

    def cancel(self):
        self._cancelled = True
        # Closing the response unblocks `iter_lines` immediately instead
        # of waiting for the next token, which on a slow model can be
        # several seconds after the user asked to stop.
        resp, self._response = self._response, None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def cleanup(self):
        self.cancel()
        self._cancelled = False

    # --- the turn ---

    def send(self, messages, context=None):
        self._cancelled = False
        context = context or {}

        if not messages:
            return

        key, source = _read_api_key(context.get("project_slug"))
        if not key:
            yield make_event(PROVIDER_LOGIN_REQUIRED,
                             summary="No OpenRouter API key", error=source)
            yield make_event(RUN_FAILED, summary="No OpenRouter API key",
                             error=source)
            return

        try:
            import requests
        except ImportError as e:
            yield make_event(RUN_FAILED, summary="requests unavailable",
                             error=str(e))
            return

        model = self._model or self._config.get("default_model") or DEFAULT_MODEL
        payload = {
            "model": model,
            "messages": self._api_messages(messages),
            "stream": True,
            # The whole reason the work log can show a true cost for
            # these runs. Without it the final chunk has no `usage`.
            "usage": {"include": True},
        }
        if self._config.get("max_tokens"):
            payload["max_tokens"] = int(self._config["max_tokens"])
        if self._config.get("temperature") is not None:
            payload["temperature"] = float(self._config["temperature"])

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            # Attribution headers. Optional for OpenRouter, but they are
            # what makes a run identifiable on the account's activity
            # page, which is the only place a spend question gets settled.
            "HTTP-Referer": self._config.get("referer", "https://templedb.local"),
            "X-Title": self._config.get("title", "TempleDB Temple Agent"),
        }

        yield make_event(RUN_STARTED, summary=f"{model} via OpenRouter")

        started = time.time()
        chunks = []
        stats = {}
        assistant_started = False

        try:
            resp = requests.post(
                f"{self._api_base}/chat/completions",
                headers=headers, json=payload, stream=True,
                timeout=(20, STREAM_TIMEOUT_SEC))
        except Exception as e:
            yield make_event(RUN_FAILED, summary="Request failed", error=str(e))
            return

        self._response = resp
        try:
            if resp.status_code != 200:
                yield from self._http_error(resp, model)
                return

            for line in resp.iter_lines(decode_unicode=True):
                if self._cancelled:
                    return
                if not line:
                    continue
                # SSE comments are OpenRouter's keepalive while a request
                # queues behind a cold upstream; they are not JSON.
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    logger.debug("unparseable SSE payload: %r", data[:200])
                    continue

                # An error can arrive mid-stream with HTTP 200 already
                # sent — a provider that falls over after the headers.
                if chunk.get("error"):
                    err = chunk["error"]
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    yield make_event(RUN_FAILED, summary="Model error",
                                     error=msg, **stats)
                    return

                usage = chunk.get("usage")
                if usage:
                    stats = _stats_from_usage(usage, started)

                for choice in chunk.get("choices") or []:
                    text = (choice.get("delta") or {}).get("content")
                    if not text:
                        continue
                    if not assistant_started:
                        yield make_event(ASSISTANT_STARTED, summary=model)
                        assistant_started = True
                    chunks.append(text)
                    yield make_event(ASSISTANT_DELTA, text=text)
        except Exception as e:
            if self._cancelled:
                return
            yield make_event(RUN_FAILED, summary="Stream failed",
                             error=str(e), **stats)
            return
        finally:
            self._response = None
            try:
                resp.close()
            except Exception:
                pass

        full_text = "".join(chunks)
        if not stats:
            # No usage chunk arrived (some upstreams drop it when the
            # stream is cut short). Report the duration we do know rather
            # than nothing, and leave cost/tokens absent so the work log
            # shows them as unknown instead of as zero.
            stats = {"duration_ms": int((time.time() - started) * 1000),
                     "turns": 1}

        if not assistant_started:
            # A completed stream that produced no text at all. Usually a
            # content filter or a max_tokens of 0; either way it is not a
            # success, and reporting it as one leaves an empty assistant
            # message with no explanation.
            yield make_event(RUN_FAILED, summary="Model returned no text",
                             error=f"{model} produced an empty response",
                             **stats)
            return

        yield make_event(ASSISTANT_COMPLETED, summary="Response complete",
                         full_text=full_text)
        yield make_event(RUN_COMPLETED, summary=f"Done ({model})", **stats)

    # --- helpers ---

    def _api_messages(self, messages):
        """Map stored messages onto the chat-completions wire format.

        Two filters matter. Empty-content rows are dropped because the
        service inserts a placeholder assistant message before streaming
        into it, so an interrupted run leaves a `''` assistant row in the
        history — and several upstreams 400 on an empty-content message
        rather than ignoring it. Tool rows are dropped per `_ROLE_MAP`.
        """
        out = []
        system = self._config.get("system_prompt") or _SYSTEM_PROMPT
        extra = self._config.get("extra_system")
        if extra:
            system = f"{system} {extra}"
        out.append({"role": "system", "content": system})

        for m in messages:
            role = _ROLE_MAP.get(m.get("role"))
            text = (m.get("content_text") or "").strip()
            if not role or not text:
                continue
            out.append({"role": role, "content": text})
        return out

    def _http_error(self, resp, model):
        """Turn a non-200 into the most specific event we can justify."""
        try:
            body = resp.json()
            detail = ((body.get("error") or {}).get("message")
                      if isinstance(body.get("error"), dict)
                      else body.get("error")) or resp.text[:400]
        except Exception:
            detail = resp.text[:400]

        if resp.status_code == 401:
            yield make_event(PROVIDER_LOGIN_REQUIRED,
                             summary="OpenRouter rejected the key",
                             error=detail)
            yield make_event(RUN_FAILED, summary="Unauthorized", error=detail)
        elif resp.status_code == 429:
            yield make_event(PROVIDER_RATE_LIMITED, summary="Rate limited",
                             error=detail)
            yield make_event(RUN_FAILED, summary="Rate limited", error=detail)
        elif resp.status_code == 402:
            # Distinct from 429 on purpose: a budget that is spent does
            # not clear by waiting a minute, and telling the user to
            # retry would be wrong.
            yield make_event(RUN_FAILED,
                             summary="Out of OpenRouter credit",
                             error=detail)
        elif resp.status_code == 404 or (
                resp.status_code == 400 and "model" in (detail or "").lower()):
            # A retired or mistyped id comes back as 400 ("<id> is not a
            # valid model ID"), not 404 — verified 2026-12-01. Both are
            # the same operator mistake and deserve the same summary,
            # because "HTTP 400" in the work log sends you looking at the
            # request body instead of at the model name.
            yield make_event(RUN_FAILED,
                             summary=f"No such model: {model}",
                             error=detail)
        else:
            yield make_event(RUN_FAILED,
                             summary=f"OpenRouter HTTP {resp.status_code}",
                             error=detail)


def fetch_catalogue(search=None, api_base=None, timeout=20):
    """Return OpenRouter's model catalogue, newest-priced first.

    Public because model *discovery* is the difference between this
    integration being usable and not: there are 469 ids and nobody
    remembers `qwen/qwen-2.5-72b-instruct`. `templedb ai agent models`
    and the Emacs model picker both read this.

    No API key needed — `/models` is a public endpoint, so a user can
    browse what is available before storing a key at all.

    Each entry is flattened to the four fields worth deciding on:
    ``{id, name, context, prompt_cost, completion_cost}``. Costs are
    per-token strings in OpenRouter's payload; they are converted to
    USD-per-million floats here, which is the unit price lists are
    quoted in and therefore the one a human can compare.
    """
    import requests

    base = (api_base or API_BASE).rstrip("/")
    resp = requests.get(f"{base}/models", timeout=timeout)
    resp.raise_for_status()
    out = []
    needle = (search or "").lower()
    for m in (resp.json() or {}).get("data", []):
        mid = m.get("id") or ""
        name = m.get("name") or ""
        if needle and needle not in mid.lower() and needle not in name.lower():
            continue
        pricing = m.get("pricing") or {}

        def _per_million(key):
            try:
                return float(pricing.get(key)) * 1_000_000
            except (TypeError, ValueError):
                return None

        out.append({
            "id": mid,
            "name": name,
            "context": m.get("context_length"),
            "prompt_cost": _per_million("prompt"),
            "completion_cost": _per_million("completion"),
        })
    out.sort(key=lambda r: r["id"])
    return out


def _stats_from_usage(usage, started):
    """Build the work log's stats dict from a usage chunk.

    Keys match `store.create_work_log_entry`'s expectations exactly
    (`cost_usd`, `input_tokens`, `output_tokens`, `duration_ms`, `turns`).
    Absent values are left out rather than written as 0, the same rule
    claude_code's `_capture_result_stats` follows: a run whose cost the
    upstream did not report should read as unknown, not as free.
    """
    candidates = {
        "cost_usd": usage.get("cost"),
        "input_tokens": usage.get("prompt_tokens"),
        "output_tokens": usage.get("completion_tokens"),
        "duration_ms": int((time.time() - started) * 1000),
        # One request, one assistant reply. There is no tool loop here,
        # so turns is always 1 — unlike claude_code, where it counts the
        # CLI's internal rounds.
        "turns": 1,
    }
    return {k: v for k, v in candidates.items() if v is not None}


def _mask(key):
    """Show enough of a key to recognise it, not enough to use it."""
    if not key or len(key) < 12:
        return "set"
    return f"{key[:10]}...{key[-4:]}"
