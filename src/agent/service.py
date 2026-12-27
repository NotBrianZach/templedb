"""AgentService - orchestration layer for Temple Agent.

Manages the lifecycle of sessions and runs, dispatches to providers,
handles streaming with batched writes, and crash recovery.
"""
import os
import threading
import time
import json
from datetime import datetime

from logger import get_logger
from agent import events
from agent.events import (
    make_event,
    RUN_STARTED, RUN_COMPLETED, RUN_FAILED, RUN_INTERRUPTED,
    ASSISTANT_STARTED, ASSISTANT_DELTA, ASSISTANT_COMPLETED,
    TOOL_STARTED, TOOL_COMPLETED, TOOL_FAILED,
    SESSION_RUNNING, SESSION_WAITING, SESSION_COMPLETED,
    SESSION_FAILED, SESSION_INTERRUPTED, SESSION_CANCELLED,
    RUN_STATUS_RUNNING, RUN_STATUS_COMPLETED, RUN_STATUS_FAILED,
    RUN_STATUS_INTERRUPTED, RUN_STATUS_CANCELLED,
    ROLE_USER, ROLE_ASSISTANT,
)
from agent import alerts
from agent import store
from agent.providers.fake import FakeProvider
from db_utils import query_one

logger = get_logger("AgentService")

# Minimum interval between DB writes for streaming text (seconds)
FLUSH_INTERVAL = 0.25


def _resolve_cwd(session, context):
    """Pick a cwd for the provider subprocess so `CLAUDE.md` autoloads.

    Prefers the first project slug in `context["projects"]` (what the client
    marked as "in context basket"), then falls back to the session's own
    `project_id`. Returns a directory path or None.
    """
    if context and context.get("cwd"):
        return context["cwd"]

    slug = None
    if context:
        projects = context.get("projects") or []
        if projects and isinstance(projects[0], dict):
            slug = projects[0].get("slug")

    row = None
    if slug:
        row = query_one("SELECT repo_url FROM projects WHERE slug = ?", (slug,))
    elif session and session.get("project_id"):
        row = query_one("SELECT repo_url FROM projects WHERE id = ?",
                        (session["project_id"],))

    if not row:
        return None
    path = row["repo_url"]
    if path and os.path.isdir(path):
        return path
    return None


def _provider_config(provider_row):
    """Decode `agent_providers.config_json` into a dict.

    Every caller used to instantiate providers with `config=None`, so the
    column existed and was never read — `ClaudeCodeProvider` has looked
    for `config["executable"]` since it was written and has always fallen
    through to `_find_claude()` instead. That was invisible because the
    fallback is correct for claude. It is not correct for a provider whose
    model, endpoint and token caps live in that column, so the config is
    threaded through now rather than left as a decorative schema.

    A malformed blob is logged and treated as empty: a provider that
    starts with defaults is better than a session that cannot open
    because someone fat-fingered JSON in a table nobody reads.
    """
    if not provider_row:
        return None
    raw = provider_row.get("config_json")
    config = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as e:
            logger.warning("provider %r has unparseable config_json: %s",
                           provider_row.get("name"), e)
            parsed = None
        if isinstance(parsed, dict):
            config = parsed
        elif parsed is not None:
            logger.warning("provider %r config_json is %s, expected an object",
                           provider_row.get("name"), type(parsed).__name__)
    # `executable` lives in its own column; folding it in means a provider
    # only has to look in one place for it.
    executable = provider_row.get("executable")
    if executable and "executable" not in config:
        config["executable"] = executable
    return config or None


def _get_provider(provider_kind, config=None):
    """Instantiate a provider by kind."""
    if provider_kind == "fake":
        return FakeProvider()
    elif provider_kind == "claude_code":
        from agent.providers.claude_code import ClaudeCodeProvider
        return ClaudeCodeProvider(config)
    elif provider_kind == "openrouter":
        from agent.providers.openrouter import OpenRouterProvider
        return OpenRouterProvider(config)
    else:
        raise ValueError(f"Unknown provider kind: {provider_kind}")


class AgentService:
    """Manages agent sessions, runs, and provider interaction."""

    def __init__(self):
        self._providers = {}  # session_id -> provider instance
        self._active_run = {}  # session_id -> run dict
        self._event_callbacks = []  # list of fn(session_id, run_id, event)
        self._cancel_flags = {}  # session_id -> threading.Event
        self._queued_context = {}  # session_id -> context of a queued message
        self._lock = threading.Lock()
        # Poller for MCP-bridge-written pending asks (out-of-process producer).
        self._ask_poll_thread = None
        self._ask_poll_stop = threading.Event()
        self._active_sessions = set()   # session_ids currently expecting asks
        # Filesystem alerts for terminal/blocked events. Registered here
        # rather than in ProtocolServer so a CLI or cron run alerts too —
        # the stdio stream only reaches whoever launched the run, and a
        # finished run is precisely what someone who walked away wants
        # to hear about.
        alerts.install(self)

    def add_event_callback(self, callback):
        """Register a callback that receives every event as it happens.
        Signature: callback(session_id, run_id, event_dict)
        """
        self._event_callbacks.append(callback)

    def remove_event_callback(self, callback):
        """Unregister a previously-added event callback.

        Long-lived broker services outlive individual clients.  Without an
        explicit unsubscribe, every disconnected client leaves a bound method
        behind and every future event tries to write to a dead socket.
        """
        try:
            self._event_callbacks.remove(callback)
            return True
        except ValueError:
            return False

    def _reserve_run(self, session_id):
        """Claim SESSION_ID for one run. False if it already has one.

        Check and claim are one step under the lock. As two, a pair of
        sends arriving together could both see an idle session.
        """
        with self._lock:
            if session_id in self._active_run:
                return False
            self._active_run[session_id] = {}
            return True

    def _publish(self, session_id, run_id, stored, event):
        """Enrich EVENT, push it to the callbacks, and return it.

        Yielding alone reaches only whoever iterates send_message; Emacs
        and the broker hear callbacks. Cancellation used to be yielded
        only, so Emacs showed a cancelled run as running for good.
        """
        enriched = self._enrich_event(session_id, run_id, stored, event)
        self._emit_event(session_id, run_id, enriched)
        return enriched

    def _emit_event(self, session_id, run_id, event):
        """Send event to all registered callbacks."""
        for cb in self._event_callbacks:
            try:
                cb(session_id, run_id, event)
            except Exception as e:
                logger.error(f"Event callback error: {e}")

    # --- Doctor ---

    def doctor(self, provider_name="fake"):
        """Check provider health."""
        provider_row = store.get_provider(provider_name)
        if not provider_row:
            return {"ok": False, "error": f"Provider '{provider_name}' not found"}
        try:
            provider = _get_provider(provider_row["provider_kind"],
                                     _provider_config(provider_row))
            return provider.doctor()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # --- Sessions ---

    def create_session(self, provider_name="fake", project_slug=None, title=None, model=None):
        """Create a new agent session."""
        project_id = None
        if project_slug:
            from db_utils import query_one
            project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
            if project:
                project_id = project["id"]

        session = store.create_session(provider_name, project_id=project_id,
                                       title=title, model=model)

        # Instantiate provider
        provider = _get_provider(session["provider_kind"],
                                 _provider_config(store.get_provider(provider_name)))
        result = provider.start(model=model)
        if result.get("external_session_id"):
            store.update_session_external_id(session["id"], result["external_session_id"])
        # Record the model the provider actually settled on, so a reopen
        # resumes the same one. Callers that pass model=None get the
        # provider's default written back rather than a NULL that the next
        # `open_session` has to re-resolve — and which, on a provider with
        # 469 models to choose from, it could resolve differently after a
        # config change. `agent_sessions.model` was all-NULL across 560
        # rows before this (doctor's no_new_unmaintained_columns flagged
        # it), because nothing ever wrote to it.
        chosen_model = result.get("model") or model
        if chosen_model and chosen_model != session.get("model"):
            store.update_session_model(session["id"], chosen_model)

        self._providers[session["id"]] = provider
        return store.get_session(session["id"])

    def open_session(self, session_id):
        """Open/resume an existing session."""
        session = store.get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        if session["id"] not in self._providers:
            provider = _get_provider(
                session["provider_kind"],
                _provider_config(store.get_provider(session["provider_name"])))
            provider.start(session_external_id=session.get("external_session_id"),
                           model=session.get("model"))
            self._providers[session["id"]] = provider

        # Attach, which is not the same as recover.
        #
        # This used to mark any session found RUNNING as interrupted,
        # along with its newest run. The inference was "if it says
        # running and I am only now opening it, the process that set
        # that is dead" — true while a session's owner was whoever held
        # the stdio pipe, and false under the broker, where one service
        # outlives many client connections and a second client may
        # attach to a genuinely running session. The result was a live
        # run marked interrupted in the DB while the provider carried on
        # streaming into it: the in-memory run stayed `running`, so the
        # two readers disagreed and the loser was the DB — which is what
        # the roster, `fleet` and every out-of-process tool read.
        #
        # ProtocolServer's `recover_on_start=False` was meant to prevent
        # exactly this, but it only gates the explicit `recover()` call;
        # this block ran on every attach regardless and defeated it.
        #
        # So ask the question recovery actually turns on, and ask it of
        # the run rather than the session: is the process that started
        # this run still alive? Ownership is recorded (migration 164),
        # so this is an observation now, not a guess.
        if session["status"] == SESSION_RUNNING:
            latest_run = store.get_latest_run(session["id"])
            run_is_live = (
                latest_run
                and latest_run["status"] == RUN_STATUS_RUNNING
                and (session["id"] in self._active_run
                     or store.run_owner_is_live(latest_run))
            )
            if not run_is_live:
                store.update_session_status(session["id"], SESSION_INTERRUPTED)
                if latest_run and latest_run["status"] == RUN_STATUS_RUNNING:
                    store.complete_run(
                        latest_run["id"], status=RUN_STATUS_INTERRUPTED,
                        error_text="Session reopened after interruption")

        return store.get_session(session["id"])

    def set_session_model(self, session_id, model):
        """Switch a session to MODEL from the next turn onwards.

        Both providers make this cheap and safe: `start()` only records
        the model (claude_code puts it in argv per send; openrouter puts
        it in the request body), so re-calling it on the cached instance
        is enough and no subprocess or remote state is disturbed. The
        provider is re-`start`ed rather than rebuilt so that anything
        else it is holding -- claude_code's session id, in particular --
        survives the switch.

        Refuses while a run is active. Changing the model underneath a
        turn in flight would attribute half the output and all of the
        cost to whichever id happened to be set when the work log row
        was written.
        """
        session = store.get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")
        if not model or not str(model).strip():
            raise ValueError("model must be a non-empty string")
        model = str(model).strip()

        if self._active_run.get(session_id):
            raise ValueError(
                "a run is active on this session; cancel it or wait for it "
                "to finish before switching model")

        provider = self._providers.get(session_id)
        if provider:
            provider.start(
                session_external_id=session.get("external_session_id"),
                model=model)
        store.update_session_model(session_id, model)
        return store.get_session(session_id)

    def list_sessions(self, project_slug=None, status=None, limit=50,
                      provider_name=None, min_msgs=0, newer_than_days=None):
        """List sessions with optional filters (see store.list_sessions)."""
        from db_utils import query_one
        project_id = None
        if project_slug:
            project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
            if not project:
                # Falling through left project_id None, i.e. no filter:
                # an unknown slug listed every project's sessions.
                return []
            project_id = project["id"]
        provider_id = None
        if provider_name:
            prov = query_one("SELECT id FROM agent_providers WHERE name = ?", (provider_name,))
            if prov:
                provider_id = prov["id"]
        return store.list_sessions(
            project_id=project_id, status=status, limit=limit,
            provider_id=provider_id, min_msgs=min_msgs,
            newer_than_days=newer_than_days,
        )

    def get_session(self, session_id):
        """Get full session info."""
        return store.get_session(session_id)

    # --- Messages ---

    def send_message(self, session_id, content=None, context=None):
        """Send a user message and stream the response.

        This is the main interaction point. It:
        1. Stores the user message (unless CONTENT is None — for resume,
           where the pending user message is already in the DB)
        2. Creates a new run
        3. Sends all messages to the provider
        4. Streams events back, batching DB writes
        5. Stores the final assistant message

        Yields event dicts as they happen.
        """
        session = store.get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        provider = self._providers.get(session_id)
        if not provider:
            raise ValueError(f"No provider for session {session_id}. Call open_session first.")

        # Never start a second run on a session that already has one.
        #
        # Emacs picks `message.queue` over `message.send` from its own local
        # status flag, but that check is per-client and incomplete:
        # `templedb-agent-guide` (, i) calls send unconditionally, and so do
        # the CLI and the roster. The guard has to hold for all of them, so
        # it belongs here rather than in any one client.
        #
        # What a second run costs, concretely: the assignments below would
        # overwrite `_cancel_flags[session_id]` so the first run could no
        # longer be cancelled at all, and `provider.send()` would replace
        # the provider's `self._process`, orphaning the first subprocess
        # with no handle left to kill it. Both runs would then be driving
        # one `claude --resume <id>` conversation, and whichever finished
        # first would pop `_active_run` — at which point `queue_message`
        # sees no active run and starts a third.
        #
        # Degrade to a queue rather than erroring: a guide message is a
        # correction someone typed, and delivering it at the end of the turn
        # beats discarding it. This does mean `, i` is not mid-run injection
        # — it cannot be, while the provider passes the prompt in argv and
        # closes the child's stdin. Real injection needs a provider that
        # holds stdin open (`claude --input-format stream-json`); until that
        # exists this is the honest behaviour, and it says so to the user
        # instead of silently reordering their message.
        reserved = self._reserve_run(session_id)
        if not reserved:
            if content is None:
                logger.warning(
                    f"refusing concurrent run for session {session_id}: "
                    f"a run is already active and there is no new message "
                    f"to queue"
                )
                return
            store.add_message(session_id, ROLE_USER, content)
            if context:
                self._queued_context[session_id] = context
            content = None
            # The run may have ended, and checked for queued messages,
            # just before that one was stored. Then it is ours to answer.
            reserved = self._reserve_run(session_id)
        if not reserved:
            logger.info(
                f"session {session_id} busy — queued message for the "
                f"post-turn drain instead of starting a second run"
            )
            yield self._publish(
                session_id,
                self._active_run.get(session_id, {}).get("id"),
                {},
                make_event(
                    events.AGENT_MESSAGE,
                    summary="Queued — a run is already active",
                    header="Queued",
                    body=("A run is already in flight, so this was queued "
                          "and will be delivered when the current turn "
                          "ends. It is not injected into the turn."),
                ),
            )
            return

        try:
            # Store user message (skipped on resume — the pending message is
            # already in the DB and re-adding it would duplicate seq 79/80-style
            # orphans as a fresh tail user message).
            if content is not None:
                store.add_message(session_id, ROLE_USER, content)
            else:
                # Whoever held the session before us may have answered it.
                tail = store.get_messages(session_id)
                if not tail or tail[-1]["role"] != ROLE_USER:
                    self._active_run.pop(session_id, None)
                    return

            # Auto-title from first user message. On resume the caller passed no
            # new content, so title from whatever's already in history.
            if not session.get("title"):
                title_source = content
                if title_source is None:
                    for m in store.get_messages(session_id):
                        if m["role"] == ROLE_USER:
                            title_source = m["content_text"]
                            break
                if title_source:
                    title = title_source[:80].strip()
                    if len(title_source) > 80:
                        title += "..."
                    store.update_session_title(session_id, title)

            # Create run
            run = store.create_run(session_id)
            run_id = run["id"]
            self._active_run[session_id] = run

            # Update session status
            store.update_session_status(session_id, SESSION_RUNNING)

            # Register session for the ask-poll thread so it forwards MCP-bridge
            # asks (from templedb_ask_user / templedb_message_user) to Emacs.
            self._register_ask_poll(session_id, run_id)

            # Set up cancel flag
            cancel_event = threading.Event()
            self._cancel_flags[session_id] = cancel_event

            # Placeholder for the streamed reply, stored before the history is
            # read: a message queued from here on sorts after it and is left
            # for the drain, rather than falling between the two.
            assistant_msg = store.add_message(session_id, ROLE_ASSISTANT, "", run_id=run_id)

            # Build message history for provider
            message_list = [
                {"role": m["role"], "content_text": m["content_text"]}
                for m in store.get_messages(session_id)
                if m["sequence_number"] < assistant_msg["sequence_number"]]

            # Inject cwd so Claude Code auto-loads the project's CLAUDE.md
            cwd = _resolve_cwd(session, context)
            if cwd:
                context = dict(context) if context else {}
                context["cwd"] = cwd

            # Give the provider our agent session id so it can wire the
            # per-session MCP config env var (TEMPLEDB_AGENT_SESSION_ID) — the
            # templedb_ask_user MCP tool reads that to route asks back here.
            context = dict(context) if context else {}
            context["agent_session_id"] = session_id

            # The session's project, for providers that resolve credentials or
            # config per project. `openrouter` needs it because the stored
            # OPENROUTER_API_KEY secrets here are project-scoped rather than
            # global, so a global-only lookup finds nothing.
            if session.get("project_slug"):
                context.setdefault("project_slug", session["project_slug"])
        except BaseException:
            # Nothing below will run to release the session.
            self._active_run.pop(session_id, None)
            self._cancel_flags.pop(session_id, None)
            raise

        accumulated_text = []
        last_flush_time = time.time()
        run_completed_cleanly = False
        external_id = session.get("external_session_id")

        def finish_cancelled():
            if accumulated_text:
                store.update_message_content(assistant_msg["id"], "".join(accumulated_text))
            store.complete_run(run_id, status=RUN_STATUS_CANCELLED)
            store.update_session_status(session_id, SESSION_CANCELLED)
            event = make_event(RUN_INTERRUPTED, summary="Cancelled by user")
            stored = store.add_event(run_id, event["type"],
                                     summary=event.get("summary"))
            return self._publish(session_id, run_id, stored, event)

        try:
            for raw_event in provider.send(message_list, context):
                # Kept as soon as the provider knows it, so that a new
                # process can resume the conversation even if this one dies.
                current_id = provider.external_session_id()
                if current_id and current_id != external_id:
                    external_id = current_id
                    store.update_session_external_id(session_id, external_id)

                if cancel_event.is_set():
                    yield finish_cancelled()
                    return

                event = provider.normalize_event(raw_event)
                event_type = event.get("type", "")

                # Accumulate streaming text
                if event_type == ASSISTANT_DELTA:
                    text_chunk = event.get("data", {}).get("text", "")
                    accumulated_text.append(text_chunk)

                    # Batched flush
                    now = time.time()
                    if now - last_flush_time >= FLUSH_INTERVAL:
                        store.update_message_content(assistant_msg["id"],
                                                     "".join(accumulated_text))
                        last_flush_time = now

                # Store event (skip deltas from DB - too noisy)
                if event_type != ASSISTANT_DELTA:
                    stored = store.add_event(
                        run_id, event_type,
                        summary=event.get("summary"),
                        payload=event.get("data"),
                    )
                else:
                    stored = {"sequence_number": 0}

                # Emit to callbacks and yield
                yield self._publish(session_id, run_id, stored, event)

                # Final flush on assistant completion
                if event_type == ASSISTANT_COMPLETED:
                    full_text = event.get("data", {}).get("full_text", "".join(accumulated_text))
                    store.update_message_content(assistant_msg["id"], full_text)

                # Mark run complete and log
                if event_type == RUN_COMPLETED:
                    store.complete_run(run_id, status=RUN_STATUS_COMPLETED)
                    store.update_session_status(session_id, SESSION_WAITING)
                    run_completed_cleanly = True
                    try:
                        store.create_work_log_entry(
                            session_id, run_id, status="completed",
                            stats=event.get("data", {}))
                    except Exception as log_err:
                        logger.warning(f"Work log write failed: {log_err}")

                if event_type == RUN_FAILED:
                    error = event.get("data", {}).get("error", "Unknown error")
                    store.complete_run(run_id, status=RUN_STATUS_FAILED, error_text=error)
                    store.update_session_status(session_id, SESSION_FAILED)
                    try:
                        store.create_work_log_entry(
                            session_id, run_id, status="failed",
                            stats=event.get("data", {}))
                    except Exception as log_err:
                        logger.warning(f"Work log write failed: {log_err}")

            # A cancelled provider may stop without a closing event.
            if cancel_event.is_set() and not run_completed_cleanly:
                yield finish_cancelled()
                return

        except Exception as e:
            # Flush any accumulated text
            if accumulated_text:
                store.update_message_content(assistant_msg["id"], "".join(accumulated_text))
            store.complete_run(run_id, status=RUN_STATUS_FAILED, error_text=str(e))
            store.update_session_status(session_id, SESSION_FAILED)
            error_event = make_event(RUN_FAILED, summary=f"Error: {e}", error=str(e))
            yield self._publish(session_id, run_id, {}, error_event)
            raise

        finally:
            self._cancel_flags.pop(session_id, None)
            self._active_run.pop(session_id, None)

        # Drain queued messages that arrived during this turn. queue_message
        # writes user messages to the DB and (if a run is active) relies on
        # this hook to pick them up when the current turn finishes. Only
        # drain after a clean completion — a failed/cancelled run should
        # surface to the user, not silently retry into an infinite loop.
        if run_completed_cleanly:
            try:
                tail = store.get_messages(session_id)
            except Exception as e:
                logger.error(f"post-run message read failed: {e}")
                tail = []
            if tail and tail[-1]["role"] == ROLE_USER:
                logger.info(
                    f"draining queued user message(s) for session {session_id}"
                )
                # The queued message's own context wins: plan mode may
                # have been switched on since this run began.
                queued = self._queued_context.pop(session_id, None)
                yield from self.send_message(
                    session_id, content=None,
                    context={**(context or {}), **(queued or {})}
                )

    def _enrich_event(self, session_id, run_id, stored, event):
        """Add session/run/sequence info to an event for client consumption."""
        return {
            "session_id": session_id,
            "run_id": run_id,
            "sequence": stored.get("sequence_number", 0),
            "type": event.get("type", ""),
            "summary": event.get("summary"),
            "data": event.get("data"),
            "created_at": stored.get("created_at"),
        }

    # --- Control ---

    def queue_message(self, session_id, content, context=None):
        """Persist a user message and ensure it gets processed.

        Called by Emacs when the user types while Claude is working — Emacs
        chooses `message.queue` over `message.send` based on its local
        status flag. Two cases:

        - A run for this session is active in-process → just persist the
          user message; the post-turn drain in `send_message` will pick it
          up when the current turn finishes.
        - No active run (e.g. the previous run died mid-stream and Emacs's
          local status went stale — see the 2026-09-13 session 282
          incident) → persist AND start a run in a background thread, so
          the queued message doesn't sit forever waiting for a run that
          will never come.
        """
        store.add_message(session_id, ROLE_USER, content)
        logger.info(f"Queued message for session {session_id}")
        if context:
            self._queued_context[session_id] = context

        with self._lock:
            has_active_run = session_id in self._active_run
        if has_active_run:
            return  # drain hook in send_message will handle it

        def _run_drain():
            try:
                for _ in self.send_message(session_id, content=None,
                                           context=context):
                    pass
            except Exception as e:
                logger.error(
                    f"queue_message background drain failed "
                    f"for session {session_id}: {e}"
                )
        threading.Thread(
            target=_run_drain, daemon=True, name=f"queue-drain-{session_id}"
        ).start()

    def cancel_run(self, session_id):
        """Cancel the active run for a session."""
        cancel_event = self._cancel_flags.get(session_id)
        if cancel_event:
            cancel_event.set()
        provider = self._providers.get(session_id)
        if provider:
            provider.cancel()

    def resume_run(self, session_id, context=None):
        """Resume an interrupted/failed session over the existing message
        history. Does NOT duplicate the last user message (the old behavior
        re-called send_message with the last user content, which appended a
        fresh row and left Claude looking at "hows it goin ... hows it goin").

        Requires a pending user turn at the tail — otherwise there's
        nothing to answer and we bail. A trailing assistant row from a run
        that never completed does not count as an answer: either the
        placeholder `send_message` writes before calling the provider
        (provider died first) or a reply killed mid-sentence. We drop it
        and resume the user turn underneath, which is what the author was
        waiting for all along.

        Yields events like send_message.
        """
        session = store.get_session(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        # Reopen if needed
        if session_id not in self._providers:
            self.open_session(session_id)

        # Clear a dead run's leftovers before inspecting the tail, so the
        # check below sees the real conversation shape.
        if store.discard_incomplete_assistant_tail(session_id):
            logger.info(
                f"resume: dropped an assistant turn from an unfinished run "
                f"on session {session_id}"
            )

        messages = store.get_messages(session_id)
        if not messages:
            raise ValueError("No messages to resume from")
        if messages[-1]["role"] != ROLE_USER:
            raise ValueError(
                "Nothing to resume: last message is not from user "
                "(the previous run already produced an answer)"
            )

        # Kick off a new run over the existing history, without adding a
        # duplicate user message.
        yield from self.send_message(session_id, content=None, context=context)

    # --- Recovery ---

    def recover(self):
        """Recover sessions that were interrupted by process death."""
        recovered = store.recover_interrupted_sessions()
        if recovered:
            logger.info(f"Recovered {len(recovered)} interrupted sessions: {recovered}")
        return recovered

    # --- Cleanup ---

    def close_session(self, session_id):
        """Clean up resources for a session."""
        provider = self._providers.pop(session_id, None)
        if provider:
            provider.cleanup()
        self._cancel_flags.pop(session_id, None)
        self._active_run.pop(session_id, None)

    # --- Events ---

    def get_events_since(self, run_id, since_sequence=0):
        """Get events after a sequence number (for reconnection)."""
        return store.get_events_since(run_id, since_sequence)

    def get_messages(self, session_id):
        """Get all messages for a session."""
        return store.get_messages(session_id)

    def get_notes(self, session_id):
        """Get session notes."""
        return store.get_notes(session_id)

    def set_notes(self, session_id, **kwargs):
        """Update session notes."""
        return store.set_notes(session_id, **kwargs)

    # --- Agent-writable sections (Phase D) ---

    def get_sections(self, session_id):
        """Return persisted sections as {section: [entry, ...]}."""
        return store.get_sections(session_id)

    def set_section_entry(self, session_id, section, entry_id, entry):
        """Upsert a single entry into SECTION for SESSION_ID."""
        return store.upsert_section_entry(session_id, section, entry_id, entry)

    def merge_section_entry(self, session_id, section, entry_id, updates):
        """Merge UPDATES into an existing section entry (or create it)."""
        return store.merge_section_entry(session_id, section, entry_id, updates)

    def remove_section_entry(self, session_id, section, entry_id):
        return store.remove_section_entry(session_id, section, entry_id)

    def remove_section(self, session_id, section):
        return store.remove_section(session_id, section)

    # --- Fork ---

    def fork_session(self, session_id):
        """Fork a session - create a copy with all messages."""
        return store.fork_session(session_id)

    # --- Pending asks (MCP bridge ↔ Emacs round-trip) ---

    def _register_ask_poll(self, session_id, run_id):
        """Ensure the ask-poll thread is running and knows about this session.
        The MCP tool handlers (in a separate process) write into
        agent_pending_asks; this thread polls and re-emits them as events
        via the existing event callback pipeline."""
        with self._lock:
            self._active_sessions.add((session_id, run_id))
            if self._ask_poll_thread is None or not self._ask_poll_thread.is_alive():
                self._ask_poll_stop.clear()
                self._ask_poll_thread = threading.Thread(
                    target=self._ask_poll_loop, daemon=True, name="agent-ask-poll"
                )
                self._ask_poll_thread.start()

    def _ask_poll_loop(self):
        """Poll agent_pending_asks + agent_pending_events every 300ms and
        forward new rows to Emacs as events. One loop handles both
        transports so we don't spin two threads per session."""
        from agent import events as _events
        while not self._ask_poll_stop.is_set():
            try:
                with self._lock:
                    sessions = list(self._active_sessions)
                for session_id, run_id in sessions:
                    # Legacy: agent_pending_asks (round-trip; needs response)
                    for row in store.undispatched_asks_for_session(session_id):
                        try:
                            payload = json.loads(row["payload"])
                        except (ValueError, TypeError):
                            payload = {}
                        event_type = (_events.AGENT_ASK_QUESTION
                                      if row["kind"] == "question"
                                      else _events.AGENT_MESSAGE)
                        summary = ("Waiting on user"
                                   if row["kind"] == "question"
                                   else "Message from agent")
                        event = _events.make_event(
                            event_type, summary=summary,
                            ask_id=row["ask_id"], **payload,
                        )
                        self._emit_event(session_id, run_id, event)
                        store.mark_ask_dispatched(row["ask_id"])
                    # New (Phase D): generic outbound events, one-way. Used by
                    # agent-section MCP tools and anything else that needs to
                    # push a JSON event to Emacs from a subprocess.
                    for row in store.undispatched_pending_events_for_session(session_id):
                        try:
                            payload = json.loads(row["payload_json"])
                        except (ValueError, TypeError):
                            payload = {}
                        event = _events.make_event(
                            row["event_type"],
                            summary=row["summary"],
                            **payload,
                        )
                        self._emit_event(session_id, run_id, event)
                        store.mark_pending_event_dispatched(row["id"])
            except Exception as e:
                logger.error(f"Ask/pending-event poll error: {e}")
            # Poll boundary: bound the life of this thread's pooled DB
            # connection, for the same reason ProtocolServer.run() does it
            # at a request boundary — in WAL mode a held read snapshot
            # stops a checkpoint advancing past it, and only the holder
            # can end it.
            #
            # Both existing bounds miss this thread. The request-boundary
            # release is thread-local, so it can only ever close the main
            # read loop's connection; `_close_thread_db()` fires when a
            # worker thread exits, and this thread is a daemon that never
            # does. So the first query below opened a connection that then
            # stayed open for the life of the process, which for an Emacs
            # stdio backend is days.
            #
            # Measured 2026-11-27: pids 51137 (3d old) and 333908 (2d)
            # each held one -shm read lock byte pinning the checkpoint at
            # frame 195 while the log grew to 171,983 frames / 676 MB —
            # the 8th sighting of that pin. Both had exactly two threads,
            # this one being the second; every single-threaded backend
            # held no read mark.
            #
            # Declines unless the connection is past
            # POOLED_CONN_MAX_AGE_SECONDS, so a 300ms poll retires one
            # connection a minute rather than one per iteration.
            try:
                from db_utils import release_pooled_connection
                release_pooled_connection()
            except Exception:
                logger.debug("ask-poll connection release failed",
                             exc_info=True)
            self._ask_poll_stop.wait(0.3)

    def respond_to_ask(self, ask_id, response, force=False):
        """Emacs replied — write the answer back into the transport table.
        The MCP tool handler polling on the other end will see it and return
        the answer as its tool_result to Claude.

        Returns True if the answer was recorded. False means it was refused
        as undeliverable — nobody is polling that row any more — and the
        caller must say so rather than let the user believe it landed.
        """
        return store.record_ask_response(ask_id, response, force=force)

    def shutdown(self):
        """Cleanly stop background threads (for test/teardown)."""
        self._ask_poll_stop.set()
        if self._ask_poll_thread is not None:
            self._ask_poll_thread.join(timeout=1)
