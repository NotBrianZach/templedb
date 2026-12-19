"""Temple Agent JSON-lines protocol.

Stdio protocol: one JSON object per line.
Requests have 'id' and 'method'. Events have 'method': 'event'.

Methods:
  provider.doctor
  session.create
  session.open
  session.list
  session.close
  message.send
  run.cancel
  run.resume
  events.since
  notes.get
  notes.set
"""
import json
import queue
import sys
import threading
import traceback

from logger import get_logger
from agent.service import AgentService

logger = get_logger("AgentProtocol")

# How long run() waits for a request before taking an idle tick. The
# request-boundary release only fires when a request arrives, so a quiet
# Emacs buffer -- which is most of them, most of the time -- left the
# read loop's connection open with no bound at all. Shorter than
# POOLED_CONN_MAX_AGE_SECONDS so the first tick past that bound still
# lands promptly, and long enough that an idle backend is doing nothing
# measurable.
IDLE_TICK_SECONDS = 30

# Put on the line queue by the reader thread when input is exhausted.
_EOF = object()


def _close_thread_db():
    """Close this worker thread's pooled DB connection as it exits.

    Pooled connections are thread-local, so a run thread gets its own
    and that connection's read snapshot pins WAL checkpoints for as long
    as it is open. Letting the thread's locals fall out of scope does
    free it, but only whenever the interpreter gets round to it — and an
    agent run is long enough that "eventually" is the wrong guarantee
    for the thing that bounds a 110 MB -wal. Closing here makes it
    deterministic. Unconditional, unlike the boundary release in run():
    the thread is finished, so there is no next request to reuse it.
    """
    try:
        from db_utils import close_connection
        close_connection()
    except Exception:
        logger.debug("thread DB close failed", exc_info=True)


class ProtocolServer:
    """JSON-lines protocol server over stdio."""

    def __init__(self, input_stream=None, output_stream=None,
                 service=None, recover_on_start=True):
        # stdio mode owns a private service.  Broker connections inject one
        # shared service so provider processes and active-run state survive
        # client disconnects.
        self.service = service or AgentService()
        self.recover_on_start = recover_on_start
        self.input = input_stream or sys.stdin
        self.output = output_stream or sys.stdout
        self._output_lock = threading.Lock()
        self._running = False

        # Keep the exact bound-method object so a broker connection can
        # unsubscribe cleanly when its socket closes.
        self._event_callback = self._on_event
        self.service.add_event_callback(self._event_callback)

    def _write(self, obj):
        """Write a JSON line to output (thread-safe)."""
        with self._output_lock:
            line = json.dumps(obj, default=str)
            self.output.write(line + "\n")
            self.output.flush()

    def _respond(self, request_id, result=None, error=None):
        """Send a response to a request."""
        resp = {"id": request_id}
        if error:
            resp["error"] = error
        else:
            resp["result"] = result
        self._write(resp)

    def _on_event(self, session_id, run_id, event):
        """Callback from service: push event to client."""
        self._write({
            "method": "event",
            "params": event,
        })

    def run(self):
        """Main loop: read JSON lines, dispatch, respond."""
        # A stdio server owns its service and therefore recovery.  Broker
        # connections share a service whose broker recovered once at process
        # startup; recovering on every client attach would incorrectly mark a
        # live run interrupted.
        if self.recover_on_start:
            recovered = self.service.recover()
            if recovered:
                self._write({
                    "method": "event",
                    "params": {
                        "type": "service.recovered",
                        "summary": f"Recovered {len(recovered)} interrupted sessions",
                        "data": {"session_ids": recovered},
                    },
                })

        self._running = True
        logger.info("Protocol server started")

        lines = queue.Queue()
        threading.Thread(target=self._read_input, args=(lines,),
                         name="stdin-reader", daemon=True).start()

        while True:
            try:
                raw = lines.get(timeout=IDLE_TICK_SECONDS)
            except queue.Empty:
                # No request for a while. Same obligation as the request
                # boundary below, and the only place a backend nobody is
                # typing at ever meets it.
                self._release_db()
                continue
            if raw is _EOF:
                break

            line = raw.strip()
            if not line:
                continue

            try:
                request = json.loads(line)
            except json.JSONDecodeError as e:
                self._write({"error": f"Invalid JSON: {e}"})
                continue

            request_id = request.get("id")
            method = request.get("method", "")
            params = request.get("params", {})

            try:
                self._dispatch(request_id, method, params)
            except Exception as e:
                logger.error(f"Error handling {method}: {e}")
                logger.debug(traceback.format_exc())
                if request_id is not None:
                    self._respond(request_id, error=str(e))
            finally:
                # Request boundary: bound the life of this thread's
                # pooled DB connection. This process outlives every CLI
                # invocation, so its connection is the one able to
                # accumulate an old read snapshot — and in WAL mode a
                # held snapshot stops a checkpoint advancing past it.
                # `ai mcp daemon` got this bound in 2026-10; this side
                # did not, and was still pinning the -wal at frame 21
                # with 27,039 frames behind it on 2026-10-17. Declines
                # on its own if a transaction is open, so a long handler
                # that commits later is unaffected.
                self._release_db()

        self._running = False
        self.service.remove_event_callback(self._event_callback)
        logger.info("Protocol server stopped")

    def _read_input(self, lines):
        """Feed input lines to run()'s loop, ending with the _EOF sentinel.

        Reading on its own thread is what lets run() wake on a timeout
        and still block on a real readline the rest of the time.
        select() on the fd would not do: a line already sitting in the
        text layer's buffer leaves the fd unreadable, so the request
        would wait for the next one to arrive. This thread only touches
        the streams, so it has no pooled connection of its own to bound.
        """
        try:
            for line in self.input:
                lines.put(line)
        except Exception:
            logger.debug("stdin reader stopped", exc_info=True)
        finally:
            lines.put(_EOF)

    def _release_db(self):
        """Retire this thread's pooled DB connection if it is past its bound."""
        try:
            from db_utils import release_pooled_connection
            release_pooled_connection()
        except Exception:
            logger.debug("pooled connection release failed", exc_info=True)

    def _dispatch(self, request_id, method, params):
        """Route a method to its handler."""
        handlers = {
            "provider.doctor": self._handle_doctor,
            "session.create": self._handle_session_create,
            "session.set_model": self._handle_session_set_model,
            "session.open": self._handle_session_open,
            "session.list": self._handle_session_list,
            "session.close": self._handle_session_close,
            "message.send": self._handle_message_send,
            "message.queue": self._handle_message_queue,
            "run.cancel": self._handle_run_cancel,
            "run.resume": self._handle_run_resume,
            "events.since": self._handle_events_since,
            "notes.get": self._handle_notes_get,
            "notes.set": self._handle_notes_set,
            "sections.get": self._handle_sections_get,
            "sections.set": self._handle_sections_set,
            "sections.remove": self._handle_sections_remove,
            "user.section_edited": self._handle_user_section_edited,
            "session.fork": self._handle_session_fork,
            "session.last": self._handle_session_last,
            "ask.respond": self._handle_ask_respond,
        }

        handler = handlers.get(method)
        if not handler:
            self._respond(request_id, error=f"Unknown method: {method}")
            return

        handler(request_id, params)

    # --- Handlers ---

    def _handle_doctor(self, request_id, params):
        provider = params.get("provider", "fake")
        result = self.service.doctor(provider)
        self._respond(request_id, result=result)

    def _handle_session_create(self, request_id, params):
        session = self.service.create_session(
            provider_name=params.get("provider", "fake"),
            project_slug=params.get("project"),
            title=params.get("title"),
            model=params.get("model"),
        )
        self._respond(request_id, result=session)

    def _handle_session_set_model(self, request_id, params):
        """Switch a live session's model, effective next turn.

        Emacs had `templedb-agent-set-model' bound to `, M' long before
        this existed, and it only assigned a global defcustom consulted
        at session-create time -- so pressing it in a live buffer
        changed nothing about that session and said "Model: opus"
        anyway. This is the method that makes the key mean what it says.
        """
        session_id = params.get("session_id")
        model = params.get("model")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        try:
            session = self.service.set_session_model(session_id, model)
        except ValueError as e:
            self._respond(request_id, error=str(e))
            return
        self._respond(request_id, result={"session": session})

    def _handle_session_open(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        session = self.service.open_session(session_id)
        messages = self.service.get_messages(session_id)
        notes = self.service.get_notes(session_id)
        sections = self.service.get_sections(session_id)

        from agent import store as agent_store
        events_by_run = {}
        runs = agent_store.list_runs(session_id)
        for run in runs:
            events_by_run[run["id"]] = agent_store.get_all_run_events(run["id"])

        self._respond(request_id, result={
            "session": session,
            "messages": messages,
            "notes": notes,
            "sections": sections,
            "events_by_run": events_by_run,
        })

    def _handle_session_list(self, request_id, params):
        sessions = self.service.list_sessions(
            project_slug=params.get("project"),
            status=params.get("status"),
            limit=params.get("limit", 50),
        )
        self._respond(request_id, result=sessions)

    def _handle_session_last(self, request_id, params):
        """Return the most recent session for a project (or None)."""
        sessions = self.service.list_sessions(
            project_slug=params.get("project"),
            limit=1,
        )
        self._respond(request_id, result=sessions[0] if sessions else None)

    def _handle_session_close(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        self.service.close_session(session_id)
        self._respond(request_id, result={"ok": True})

    def _handle_message_send(self, request_id, params):
        session_id = params.get("session_id")
        content = params.get("content", "")
        context = params.get("context")

        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        if not content.strip():
            self._respond(request_id, error="content required")
            return

        # Reverse channel: if the user has edited any agent-owned state
        # since the last message.send, prepend a compact digest so the
        # model knows its state was mutated. Consumed digests are stamped
        # so we don't repeat them on the next turn.
        content = self._prepend_user_edits_digest(session_id, content)

        # Run in a thread so we don't block the main read loop
        def run_send():
            try:
                for event in self.service.send_message(session_id, content, context):
                    pass  # Events are pushed via callback
                self._respond(request_id, result={"ok": True})
            except Exception as e:
                logger.error(f"send_message error: {e}")
                self._respond(request_id, error=str(e))
            finally:
                _close_thread_db()

        thread = threading.Thread(target=run_send, daemon=True)
        thread.start()

    def _prepend_user_edits_digest(self, session_id, content):
        """Return CONTENT with a `[user edits since your last turn]`
        note prepended, if any user-side edits are unconsumed. Marks
        them consumed atomically so the next send doesn't repeat."""
        from agent import store as _store
        edits = _store.unconsumed_user_edits(session_id)
        if not edits:
            return content
        lines = ["[System note: user edits to your state since your last turn]"]
        for e in edits:
            section = e["section"]
            eid = e["entry_id"] or ""
            action = e["action"]
            summary = ""
            if e.get("before_json"):
                try:
                    before = json.loads(e["before_json"])
                    if isinstance(before, dict) and before.get("text"):
                        summary = f' — was: "{before["text"][:80]}"'
                except (ValueError, TypeError):
                    pass
            lines.append(f"  - {action} {section}[{eid}]{summary}")
        lines.append("")  # blank line between digest and user's actual message
        _store.mark_user_edits_consumed(session_id)
        return "\n".join(lines) + "\n" + content

    def _handle_message_queue(self, request_id, params):
        session_id = params.get("session_id")
        content = params.get("content", "")
        context = params.get("context")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        if not content.strip():
            self._respond(request_id, error="content required")
            return
        self.service.queue_message(session_id, content, context=context)
        self._respond(request_id, result={"ok": True, "queued": True})

    def _handle_run_cancel(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        self.service.cancel_run(session_id)
        self._respond(request_id, result={"ok": True})

    def _handle_run_resume(self, request_id, params):
        session_id = params.get("session_id")
        context = params.get("context")

        if not session_id:
            self._respond(request_id, error="session_id required")
            return

        def run_resume():
            try:
                for event in self.service.resume_run(session_id, context):
                    pass
                self._respond(request_id, result={"ok": True})
            except Exception as e:
                logger.error(f"resume error: {e}")
                self._respond(request_id, error=str(e))
            finally:
                _close_thread_db()

        thread = threading.Thread(target=run_resume, daemon=True)
        thread.start()

    def _handle_events_since(self, request_id, params):
        run_id = params.get("run_id")
        since = params.get("since", 0)
        if not run_id:
            self._respond(request_id, error="run_id required")
            return
        events = self.service.get_events_since(run_id, since)
        self._respond(request_id, result=events)

    def _handle_notes_get(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        notes = self.service.get_notes(session_id)
        self._respond(request_id, result=notes)

    def _handle_notes_set(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        notes = self.service.set_notes(
            session_id,
            goal_org=params.get("goal"),
            notes_org=params.get("notes"),
            scratch_org=params.get("scratch"),
        )
        self._respond(request_id, result=notes)

    def _handle_sections_get(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        self._respond(request_id, result=self.service.get_sections(session_id))

    def _handle_sections_set(self, request_id, params):
        """Upsert one section entry. Params: session_id, section, entry_id, entry.
        Used by Emacs for user actions (e.g. marking a todo done from a keybinding)
        AND by tests. Agent-driven writes normally go through pending events."""
        session_id = params.get("session_id")
        section = params.get("section")
        entry_id = params.get("entry_id")
        entry = params.get("entry") or {}
        if not (session_id and section and entry_id):
            self._respond(request_id,
                          error="session_id, section, entry_id required")
            return
        result = self.service.set_section_entry(
            session_id, section, entry_id, entry
        )
        self._respond(request_id, result=result)

    def _handle_sections_remove(self, request_id, params):
        session_id = params.get("session_id")
        section = params.get("section")
        entry_id = params.get("entry_id")
        if not (session_id and section):
            self._respond(request_id, error="session_id, section required")
            return
        if entry_id:
            self.service.remove_section_entry(session_id, section, entry_id)
        else:
            self.service.remove_section(session_id, section)
        self._respond(request_id, result={"ok": True})

    def _handle_user_section_edited(self, request_id, params):
        """Emacs → agent: the user just edited an agent-owned entry.
        Persists the edit to agent_session_sections (if applicable),
        logs to agent_user_edits, and returns immediately. The
        agent will see the digest on its next message.send.

        params: session_id, section, entry_id?, action, before?
          action ∈ {'removed', 'marked_done', 'edited',
                    'promoted', 'section_cleared'}
          before: optional entry dict snapshot before the change."""
        session_id = params.get("session_id")
        section = params.get("section")
        entry_id = params.get("entry_id")
        action = params.get("action")
        before = params.get("before")
        if not (session_id and section and action):
            self._respond(request_id,
                          error="session_id, section, action required")
            return
        # Persist the change to sections if it's a remove — updates and
        # promotes are handled by the Emacs side re-rendering; we just
        # log the audit trail. section_cleared drops the whole section.
        from agent import store as _store
        if action == "removed" and entry_id:
            _store.remove_section_entry(session_id, section, entry_id)
        elif action == "section_cleared":
            _store.remove_section(session_id, section)
        _store.log_user_edit(session_id, section, entry_id, action, before)
        self._respond(request_id, result={"ok": True})

    def _handle_session_fork(self, request_id, params):
        session_id = params.get("session_id")
        if not session_id:
            self._respond(request_id, error="session_id required")
            return
        new_session = self.service.fork_session(session_id)
        self._respond(request_id, result=new_session)

    def _handle_ask_respond(self, request_id, params):
        """Emacs → agent: user answered a pending ask from templedb_ask_user.

        params: {ask_id: str, response: dict, force: bool?}
        The response is forwarded via the DB rendezvous table to the MCP tool
        handler polling on the other end (which then returns it to Claude as
        the tool_result).

        An answer past the handler's poll deadline is refused rather than
        recorded, because the poller it was meant for gave up and nothing
        would ever collect it. Report that as an error: the whole failure
        mode being fixed here is a human typing an answer and being given
        no reason to doubt it arrived."""
        ask_id = params.get("ask_id")
        response = params.get("response")
        if not ask_id:
            self._respond(request_id, error="ask_id required")
            return
        recorded = self.service.respond_to_ask(
            ask_id, response, force=bool(params.get("force")))
        if not recorded:
            from agent import store as _store
            self._respond(request_id, error=(
                f"ask is no longer answerable — the handler stopped polling "
                f"after {_store.FLEET_ASK_DEADLINE_SECONDS}s, so this answer "
                f"would go nowhere. Reply in the session instead."))
            return
        self._respond(request_id, result={"ok": True})
