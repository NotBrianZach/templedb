"""ClaudeCodeProvider - real Claude Code CLI integration.

Launches Claude Code as a subprocess with --output-format stream-json,
parses the streaming events, and converts them into normalized Temple Agent events.
"""
import collections
import json
import os
import shutil
import select
import subprocess
import tempfile
import time

from logger import get_logger
from agent.events import (
    make_event,
    RUN_STARTED, RUN_COMPLETED, RUN_FAILED, RUN_INTERRUPTED,
    ASSISTANT_STARTED, ASSISTANT_DELTA, ASSISTANT_COMPLETED,
    TOOL_STARTED, TOOL_COMPLETED, TOOL_FAILED,
    PROVIDER_RATE_LIMITED, PROVIDER_LOGIN_REQUIRED, AGENT_MESSAGE,
)
from agent.providers.base import BaseProvider

logger = get_logger("ClaudeCodeProvider")

# Max seconds of stdout silence tolerated while at least one tool_use is
# still open. Set just above Claude's own max Bash timeout (600s) so a
# legit long-running tool can return its result before we preempt, but
# anything past this is almost certainly wedged. See 2026-09-17 session
# 282 incident: a Bash `until` loop kept claude blocked in epoll_wait for
# 4h+ with no terminal event. Override for tests via
# TEMPLEDB_AGENT_IDLE_TIMEOUT_SEC.
IDLE_TIMEOUT_SEC = int(os.environ.get("TEMPLEDB_AGENT_IDLE_TIMEOUT_SEC", "620"))


def _find_claude():
    """Find the claude CLI executable."""
    path = shutil.which("claude")
    if path:
        return path
    for candidate in [
        os.path.expanduser("~/.nix-profile/bin/claude"),
        "/run/current-system/sw/bin/claude",
    ]:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


_POLICY_BRIEFINGS = {
    "readonly": (
        "Your policy for this run is READONLY. You may read anything and "
        "record findings, but every write is denied by a hook: no file "
        "edits, no `templedb file set`, no commits. Produce analysis, not "
        "changes."
    ),
    "commit": (
        "Your policy for this run is COMMIT. You may edit files and commit "
        "them to the TempleDB database. You may NOT publish, deploy, push "
        "to git, or rebuild NixOS -- a hook denies those. Leave your work "
        "committed but unpublished; an operator reviews and publishes it. "
        "Do not try to work around the denial."
    ),
    "publish": (
        "Your policy for this run is PUBLISH. You may commit and run "
        "`templedb publish run`, which pushes to the public GitHub mirror. "
        "Irreversible deletions and NixOS switches are still denied."
    ),
}


def _policy_prompt(policy):
    """Tell the agent its policy up front.

    The hook enforces the policy either way; this just stops the run
    wasting turns discovering it. An agent that learns "publish is
    denied" only by being denied has already written a commit message
    and planned a push, and will usually retry a variant first.
    """
    briefing = _POLICY_BRIEFINGS.get(policy)
    if not briefing:
        return ""
    return (
        f"{briefing} The restriction is enforced by a PreToolUse hook, so "
        f"a denied command fails rather than prompting. If you believe the "
        f"task genuinely requires a denied action, stop and record it as a "
        f"finding instead of attempting it another way."
    )


# How much saved conversation to hand a Claude that cannot resume.
MAX_HISTORY_BYTES = 60_000

# Modes Emacs offers, as the CLI spells them. bypassPermissions is absent:
# it is --dangerously-skip-permissions, the default here.
_PERMISSION_MODES = {
    "plan": "plan",
    "acceptEdits": "acceptEdits",
    "default": "manual",
}

# Usable in every mode. They only touch the agent's own Emacs buffer, and
# with -p there is nobody to approve them one by one.
_SESSION_TOOLS = [f"mcp__templedb__templedb_{name}" for name in (
    "ask_user", "message_user", "query", "agent_context",
    "agent_note_finding", "agent_finding_remove", "agent_todo_add",
    "agent_todo_done", "agent_question_add", "agent_question_answered",
    "agent_decision_record", "agent_decision_supersede",
    "agent_evidence_add", "agent_evidence_retract",
    "agent_section_write", "agent_search_sections",
    "agent_suggest_next_prompts")]


class ClaudeCodeProvider(BaseProvider):
    """Real Claude Code CLI provider."""

    def __init__(self, config=None):
        self._config = config or {}
        self._claude_path = self._config.get("executable") or _find_claude()
        self._process = None
        self._cancelled = False
        self._session_id = None
        self._model = None
        self._active_tools = {}  # tool_use_id -> {name, input, start_time}
        # Usage from the stream's final `result` event, carried to
        # RUN_COMPLETED. See _capture_result_stats for why it has to be
        # stashed rather than attached where it arrives.
        self._final_stats = {}

    def doctor(self):
        details = []
        if not self._claude_path:
            return {"ok": False, "details": ["Claude Code CLI not found"],
                    "error": "Install Claude Code: npm install -g @anthropic-ai/claude-code"}
        details.append(f"CLI: {self._claude_path}")
        try:
            result = subprocess.run(
                [self._claude_path, "--version"],
                capture_output=True, text=True, timeout=5)
            details.append(f"Version: {result.stdout.strip()}")
        except Exception as e:
            details.append(f"Version check failed: {e}")
        try:
            result = subprocess.run(
                [self._claude_path, "-p", "--output-format", "json",
                 "--bare", "--max-budget-usd", "0", "test"],
                capture_output=True, text=True, timeout=10)
            if "login" in result.stdout.lower():
                return {"ok": False, "details": details,
                        "error": "Not logged in. Run: claude auth login"}
            details.append("Auth: OK")
        except subprocess.TimeoutExpired:
            details.append("Auth: timeout (may be OK)")
        except Exception as e:
            details.append(f"Auth check: {e}")
        return {"ok": True, "details": details}

    def start(self, session_external_id=None, model=None):
        self._model = model
        if session_external_id:
            self._session_id = session_external_id
            return {"external_session_id": session_external_id}
        return {"external_session_id": None}

    # System prompt tail that tells Claude to prefer our MCP tools over the
    # built-ins that don't work in -p mode. Kept short — appended to the
    # existing default system prompt.
    _AGENT_SYSTEM_PROMPT = (
        "You are running inside Emacs via TempleDB. "
        "When you need to ask the user a multiple-choice question, use the "
        "mcp__templedb__templedb_ask_user tool INSTEAD of AskUserQuestion. "
        "AskUserQuestion has no UI in this environment and will be "
        "auto-cancelled. "
        "When you want to send a one-way informational message to the user "
        "(e.g. a status update or observation that doesn't need a decision), "
        "use mcp__templedb__templedb_message_user. "
        # Agent-writable sections in the Emacs buffer — the user sees these
        # at a glance without scrolling the conversation, so use them to
        # externalise state you would otherwise inline in your reply.
        "The Emacs buffer has agent-writable sections you should populate "
        "instead of inlining the content in your reply text: "
        "call mcp__templedb__templedb_agent_note_finding for concrete "
        "non-obvious facts you discovered (a * Findings section); "
        "mcp__templedb__templedb_agent_todo_add for follow-up actions the "
        "user or you should take later (* Todo); "
        "mcp__templedb__templedb_agent_question_add for open questions you "
        "identified but aren't answering right now (* Open Questions). "
        "Use each only when it genuinely applies — don't manufacture entries "
        "just to fill sections. "
        # Findings was append-only in practice until 2026-12-09: 0 of 3659
        # entries had ever been retracted, against 409/1477 todos closed
        # and 46/191 questions answered. Partly a missing tool, now added
        # — but todo_done and question_answered are not named here either
        # and still get called, because their names pair obviously with
        # the add verbs. finding_remove does not, so it gets said out loud.
        "These three sections are state, not a log: keep them true as you "
        "go. Close a todo with mcp__templedb__templedb_agent_todo_done the "
        "moment you finish it, and when your own later work disproves or "
        "supersedes a finding you recorded earlier in the session — you "
        "fixed the thing it described, a new measurement contradicts it, "
        "you replaced it with something more precise — retract it with "
        "mcp__templedb__templedb_agent_finding_remove rather than leaving "
        "it to be read as current. The user scans * Findings instead of "
        "re-reading the conversation, so a stale entry there is read as a "
        "fact. "
        # Suggested next prompts — kept current DURING the turn, not
        # just stamped at the end of it. End-of-turn-only had two
        # failure modes, both observed: a forgotten call left the
        # exchange with no block at all (and the user asking why their
        # other agent had one), and a long multi-step run showed nothing
        # until every step was already done. Every call replaces the
        # block and re-renders, so repeating it is free.
        "Call mcp__templedb__templedb_agent_suggest_next_prompts with 2–4 "
        "short concrete follow-up prompts (e.g. 'run the tests', 'commit "
        "and publish', 'show the diff') whenever the next step changes: "
        "after each landed step on a multi-step task — a commit, a green "
        "test run, a finished sub-task — and again before you stop. On a "
        "long run where you are otherwise silent for minutes, this block "
        "is the only thing telling the user where things stand. "
        "Each suggestion should be ≤ 60 chars and will replace * Next Prompt "
        "when the user clicks it. Do not re-offer a step you have since "
        "finished. Skip entirely only when the run failed or the "
        "user explicitly ended the thread. "
        # Self-kill footgun guard (incident 2026-09-13, session 282).
        "You are running inside a `templedb ai agent serve --stdio` "
        "subprocess. Do NOT `kill` PIDs of any `ai agent serve` process "
        "found via ps/pgrep — even ones that look stale — because you may "
        "be looking at your own parent server (see "
        "$TEMPLEDB_AGENT_SERVER_PID) and terminating it will crash this "
        "run mid-turn. Use `templedb ai agent stop-stale [--dry-run]` "
        "instead; it auto-excludes the current process's ancestor chain."
    )

    # System prompt tail for an UNATTENDED run. Deliberately not the
    # Emacs one: nobody is reading a buffer, so asking the agent to post
    # suggested next prompts or route questions through
    # `templedb_ask_user` just burns a turn waiting out a 600s timeout
    # that no human will answer.
    _AUTONOMOUS_SYSTEM_PROMPT = (
        "You are running UNATTENDED, started by `templedb ai agent tick` "
        "from a scheduled task. There is no human watching this run and "
        "no interactive UI attached. "
        # The asking tools are worse than useless here -- they block.
        "Do NOT use mcp__templedb__templedb_ask_user, AskUserQuestion, or "
        "mcp__templedb__templedb_agent_suggest_next_prompts: there is "
        "nobody to answer, and ask_user will block until it times out. "
        "If you hit a genuine decision you cannot make alone, record it "
        "with mcp__templedb__templedb_agent_question_add and continue "
        "with the rest of the work -- a question recorded is delivered, "
        "a question asked is a stalled run. "
        # Where the output of an unattended run actually goes.
        "Your findings must be written somewhere durable, because your "
        "reply text will be read later out of the work log rather than by "
        "someone at a prompt: use "
        "mcp__templedb__templedb_agent_note_finding for facts you "
        "establish and mcp__templedb__templedb_agent_todo_add for "
        "follow-up work. End your final message with a short plain-text "
        "summary of what you did and what you could not do. "
        # Budget discipline.
        "Prefer finishing a smaller scope completely over leaving several "
        "things half-done: an unattended run that stops mid-edit leaves "
        "the DB in a state the next run has to figure out. "
        "You are running inside a `templedb ai agent tick` subprocess. Do "
        "NOT kill `ai agent serve` or `ai agent tick` processes found via "
        "ps/pgrep -- you may be looking at your own parent. Use "
        "`templedb ai agent stop-stale` instead."
    )

    def _guard_settings(self, policy):
        """Inline `--settings` JSON registering the PreToolUse deny hook.

        Returns a JSON string, or None if `templedb` is not resolvable on
        PATH -- in which case we would be registering a hook command that
        cannot run. A hook whose command exits non-zero is treated by
        Claude Code as "no decision", i.e. allow, so a broken hook path
        would silently drop the policy. Failing to add it at all is no
        worse and is at least visible to the caller.
        """
        templedb_bin = shutil.which("templedb")
        if not templedb_bin:
            logger.warning(
                "policy %r requested but `templedb` is not on PATH; "
                "no guard hook installed", policy)
            return None
        hook_cmd = f"{templedb_bin} ai agent guard --policy {policy}"
        # matcher "*" rather than "Bash": the policy also covers Edit/Write
        # and the MCP deploy tool (see src/agent/guard.py), and a matcher
        # scoped to Bash would never see those calls at all.
        return json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": hook_cmd}],
                    }
                ]
            }
        })

    def _write_mcp_config(self, agent_session_id):
        """Write a per-session mcp-config JSON that exposes the templedb MCP
        server with our agent session id in env. Claude Code loads this via
        --mcp-config. Returns the config file path (never cleaned up — small,
        under /tmp, harmless if it leaks)."""
        templedb_bin = shutil.which("templedb")
        if not templedb_bin:
            return None
        cfg = {
            "mcpServers": {
                "templedb": {
                    "command": templedb_bin,
                    "args": ["ai", "mcp", "serve"],
                    "env": {"TEMPLEDB_AGENT_SESSION_ID": str(agent_session_id)},
                }
            }
        }
        fd, path = tempfile.mkstemp(
            prefix=f"templedb-agent-mcp-{agent_session_id}-",
            suffix=".json",
        )
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f)
        return path

    def external_session_id(self):
        return self._session_id

    def _prompt(self, messages):
        """The prompt text: every unanswered user message.

        Several can be waiting when some were queued during a run; sending
        only the last silently dropped the others. With no Claude session
        to resume, the stored conversation goes in front, since Claude
        would otherwise see a reply to a conversation it has no trace of.
        """
        start = len(messages)
        while start and messages[start - 1].get("role") == "user":
            start -= 1
        waiting = messages[start:] or messages[-1:]
        prompt = "\n\n".join(m.get("content_text", "") for m in waiting)
        if self._session_id:
            return prompt
        history = "\n\n".join(
            f"[{m.get('role')}]\n{m['content_text']}"
            for m in messages[:-len(waiting)] if m.get("content_text"))
        if not history:
            return prompt
        # One argv entry is limited to 128 KiB, so keep the recent end.
        raw = history.encode()
        if len(raw) > MAX_HISTORY_BYTES:
            history = ("[earlier messages omitted]\n"
                       + raw[-MAX_HISTORY_BYTES:].decode(errors="ignore"))
        return (
            "[This conversation is being continued in a new process. "
            "Its saved messages follow, for context only.]\n\n"
            f"{history}\n\n"
            "[End of saved messages. The user's new message:]\n\n"
            f"{prompt}")

    def send(self, messages, context=None):
        self._resume_missing = False
        yield from self._run(messages, context)
        if not self._resume_missing or self._cancelled:
            return
        # Claude files transcripts by directory and prunes them, so a
        # stored id can stop resolving. Failing would brick the session.
        logger.warning("Claude session %s not found; starting a new one",
                       self._session_id)
        self._session_id = None
        self._resume_missing = False
        yield make_event(
            AGENT_MESSAGE, summary="Previous Claude session not found",
            header="Context",
            body=("Claude's own record of this conversation is gone. "
                  "Continuing from the messages saved in TempleDB; earlier "
                  "tool output is not included."))
        yield from self._run(messages, context, announce=False)

    def _run(self, messages, context=None, announce=True):
        self._cancelled = False
        self._active_tools = {}

        if not messages:
            return
        if not self._claude_path:
            yield make_event(RUN_FAILED, summary="Claude Code CLI not found",
                             error="Install Claude Code")
            return

        prompt = self._prompt(messages)

        cmd = [self._claude_path, "-p",
               "--output-format", "stream-json",
               "--verbose",
               "--include-partial-messages"]
        if self._model:
            cmd.extend(["--model", self._model])
        if self._session_id:
            cmd.extend(["--resume", self._session_id])
        permission_mode = _PERMISSION_MODES.get(
            (context or {}).get("permission_mode"))
        if permission_mode:
            cmd.extend(["--permission-mode", permission_mode,
                        "--allowedTools", ",".join(_SESSION_TOOLS)])
        else:
            cmd.append("--dangerously-skip-permissions")

        # An unattended run gets a different system-prompt tail and a
        # PreToolUse deny hook. Both come from the context the service was
        # handed, so an interactive Emacs run (which passes neither) keeps
        # exactly the behaviour it had before.
        policy = (context or {}).get("policy")
        if permission_mode == "plan":
            # Plan mode alone yields to allow rules in the user's settings;
            # the deny hook does not.
            policy = "readonly"
        autonomous = bool((context or {}).get("autonomous"))

        # If the service passed our agent session id, wire the MCP bridge so
        # Claude can ask the user via templedb_ask_user / templedb_message_user
        # instead of the auto-cancelled AskUserQuestion.
        agent_session_id = (context or {}).get("agent_session_id")
        mcp_config_path = None
        if agent_session_id is not None:
            mcp_config_path = self._write_mcp_config(agent_session_id)
            if mcp_config_path:
                cmd.extend(["--mcp-config", mcp_config_path])

        # The system-prompt tail is assembled even when the MCP bridge is
        # unavailable: the Emacs tail is useless without the MCP tools it
        # names, but the policy tail is not, and an unattended run that
        # silently loses its policy briefing is exactly the run that
        # wastes its budget rediscovering the deny hook by trial.
        prompt_parts = []
        if agent_session_id is not None and mcp_config_path:
            prompt_parts.append(
                self._AUTONOMOUS_SYSTEM_PROMPT if autonomous
                else self._AGENT_SYSTEM_PROMPT)
        elif autonomous:
            prompt_parts.append(self._AUTONOMOUS_SYSTEM_PROMPT)
        if policy:
            prompt_parts.append(_policy_prompt(policy))
        if prompt_parts:
            cmd.extend(["--append-system-prompt", " ".join(prompt_parts)])

        # The deny hook. `--dangerously-skip-permissions` above means deny
        # *rules* are not consulted, so the policy has to be a hook --
        # those run in every permission mode. `--settings` takes inline
        # JSON, so there is no temp file to leak or clean up.
        if policy and policy != "trusted":
            settings = self._guard_settings(policy)
            if settings:
                cmd.extend(["--settings", settings])

        # `--` ends option parsing; without it, a prompt starting with `-`
        # (e.g. a bullet pasted from a reply) is misread as an unknown option
        # and Claude exits with code 1 before doing anything.
        cmd.append("--")
        cmd.append(prompt)

        logger.info(f"Launching Claude: {' '.join(cmd[:6])}...")
        if announce:
            yield make_event(RUN_STARTED, summary="Sending to Claude Code")

        # A file, not a pipe. Nothing reads stderr until Claude exits, so
        # once a pipe filled (64 KiB) Claude blocked writing to it and the
        # run hung for good.
        stderr_file = tempfile.TemporaryFile()

        def read_stderr():
            stderr_file.seek(0)
            return stderr_file.read().decode(errors="replace")

        try:
            # stdin=DEVNULL: our parent stdin is the Emacs↔serve JSON pipe; if
            # Claude inherits it, `claude -p` waits 3s for prompt-on-stdin data
            # and prints a warning that gets mistaken for the real error.
            # Advertise our own PID so Bash tools that call
            # `templedb ai agent stop-stale` can filter this server out.
            child_env = dict(os.environ)
            child_env["TEMPLEDB_AGENT_SERVER_PID"] = str(os.getpid())
            # Pin a stable VCS session for the whole agent turn so multi-step
            # workflows (file set + vcs commit) don't fragment across the
            # fresh-shell-per-bash-tool-call boundary. Using TEMPLEDB_SESSION
            # (name-based, auto-creates) rather than TEMPLEDB_SESSION_ID
            # avoids the "references no live session" error if the session
            # gets ended between calls. Name is scoped by server PID so
            # concurrent agent servers stay isolated.
            child_env.setdefault(
                "TEMPLEDB_SESSION",
                f"claude-code-agent-{os.getpid()}",
            )
            # The MCP bridge gets the session id through --mcp-config, but
            # a PreToolUse hook is launched by Claude itself and inherits
            # only this env. Without it the guard can still deny, but the
            # denial goes nowhere a human will see it (hook stderr is
            # invisible outside --debug).
            if agent_session_id is not None:
                child_env["TEMPLEDB_AGENT_SESSION_ID"] = str(agent_session_id)
            if policy:
                child_env["TEMPLEDB_AGENT_POLICY"] = policy
            self._process = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=stderr_file,
                cwd=context.get("cwd") if context else None,
                env=child_env,
            )

            assistant_started = False
            accumulated_text = []
            terminal_emitted = False

            # Liveness-checked line reader. Naive `for line in stdout` blocks
            # forever if Claude dies while a grandchild still holds the pipe
            # write end open — no EOF ever arrives, no terminal event ever
            # emitted, emacs sees the run as still-running. We poll for data
            # with a 1s timeout, and every timeout we check if the child is
            # still alive. If it exited, drain any buffered stdout and stop.
            # Lines are split here rather than by readline(), whose buffer
            # select() cannot see into: when several arrived at once, all
            # but the first waited there until Claude next wrote something.
            stdout = self._process.stdout
            lines = collections.deque()
            partial = b""
            exited = False
            last_stdout_at = time.time()
            deadline_at = (context or {}).get("deadline_at")
            while True:
                if self._cancelled:
                    self._kill_process()
                    yield make_event(RUN_INTERRUPTED, summary="Cancelled by user")
                    return

                # Hard wall clock, checked every poll regardless of
                # traffic. The two guards either side of this one are
                # both event-shaped and so neither bounds a run: the
                # caller's max_runtime_sec check only runs when an event
                # arrives, and the idle kill below additionally requires
                # an open tool_use. A run that falls silent with no tool
                # open — a long model turn, a provider retrying, a
                # stalled stream — satisfies neither, and overruns by
                # however long the quiet lasts. One task was killed at
                # 6237s against a 3600s cap that way.
                if deadline_at and time.time() > deadline_at:
                    over = int(time.time() - deadline_at)
                    logger.warning(
                        "Deadline exceeded by %ds (idle %.0fs, %d open tool_use) — killing",
                        over, time.time() - last_stdout_at,
                        len(self._active_tools),
                    )
                    self._kill_process()
                    terminal_emitted = True
                    yield make_event(
                        RUN_FAILED,
                        summary=f"Wall-clock deadline exceeded by {over}s",
                        error=f"deadline_exceeded; over_by={over}s",
                    )
                    break

                if lines:
                    ready = []
                else:
                    ready, _, _ = select.select([stdout], [], [], 1.0)
                if ready:
                    chunk = os.read(stdout.fileno(), 65536)
                    if not chunk:
                        # EOF — Claude closed stdout cleanly.
                        if not partial:
                            break
                        chunk = b"\n"  # an unterminated last line
                    last_stdout_at = time.time()
                    *complete, partial = (partial + chunk).split(b"\n")
                    lines.extend(complete)
                    continue
                elif lines:
                    line = lines.popleft().decode(errors="replace")
                elif self._process.poll() is not None:
                    # Exited, though a grandchild may still hold the pipe
                    # open. Look once more for what it wrote last.
                    if exited:
                        break
                    exited = True
                    continue
                else:
                    # No data, child still alive. If we've been silent past
                    # the idle timeout AND at least one tool_use is still
                    # open, the child tool is almost certainly wedged (see
                    # 2026-09-17 session 282: a Bash `until` loop kept
                    # claude blocked in epoll_wait for 4h+ with no terminal
                    # event). Kill the subprocess and surface RUN_FAILED so
                    # the run doesn't sit in `running` indefinitely.
                    idle = time.time() - last_stdout_at
                    if self._active_tools and idle > IDLE_TIMEOUT_SEC:
                        open_ids = list(self._active_tools.keys())
                        logger.warning(
                            "Claude stdout idle %.0fs with %d open tool_use(s): %s — killing",
                            idle, len(open_ids), open_ids,
                        )
                        self._kill_process()
                        terminal_emitted = True
                        yield make_event(
                            RUN_FAILED,
                            summary=f"No output for {int(idle)}s with open tool_use(s); tool likely wedged",
                            error=f"idle_timeout; open_tools={open_ids}",
                        )
                        break
                    continue

                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                for normalized in self._normalize_claude_event(
                        event, assistant_started, accumulated_text):
                    ntype = normalized.get("type")
                    if ntype == ASSISTANT_STARTED:
                        assistant_started = True
                    if ntype in (RUN_FAILED, PROVIDER_LOGIN_REQUIRED):
                        terminal_emitted = True
                    yield normalized

            # Bounded wait — reap the zombie without risking an indefinite
            # block if the child is somehow still winding down.
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "Claude subprocess didn't exit within 5s of stdout EOF; "
                    "sending SIGKILL to prevent zombie",
                )
                self._process.kill()
                self._process.wait()

            if self._resume_missing or (
                    self._process.returncode and self._session_id
                    and "No conversation found" in read_stderr()):
                self._resume_missing = True
                return

            if self._process.returncode == 0:
                if accumulated_text:
                    yield make_event(ASSISTANT_COMPLETED,
                                     summary="Response complete",
                                     full_text="".join(accumulated_text))
                yield make_event(RUN_COMPLETED, summary="Done",
                                 **self._final_stats)
            elif not terminal_emitted:
                stderr = read_stderr()
                yield make_event(RUN_FAILED,
                                 summary=f"Claude exited with code {self._process.returncode}",
                                 error=stderr[:500])
        except Exception as e:
            logger.error(f"Claude provider error: {e}")
            yield make_event(RUN_FAILED, summary=f"Error: {e}", error=str(e))
        finally:
            stderr_file.close()
            self._process = None

    def _normalize_claude_event(self, event, assistant_started, accumulated_text):
        event_type = event.get("type", "")
        subtype = event.get("subtype", "")

        if event_type == "system" and subtype == "init":
            self._session_id = event.get("session_id")
            return

        # `user` as well as `assistant`: tool calls arrive in assistant
        # messages but their results come back in user ones. Reading only
        # the former meant no tool ever completed (55,567 tool.started and
        # 0 tool.completed in the event log on 2026-12-26), so
        # `_active_tools` only grew and the idle guard in send() killed
        # healthy runs that were merely quiet, reporting a wedged tool.
        elif event_type in ("assistant", "user"):
            message = event.get("message", {})
            content = message.get("content", [])
            if event_type == "user":
                # Prompt text and skill bodies are also user content, and
                # must not be streamed back as the assistant's reply.
                content = [b for b in content
                           if isinstance(b, dict)
                           and b.get("type") == "tool_result"
                           ] if isinstance(content, list) else []

            error = event.get("error")
            if error == "authentication_failed":
                yield make_event(PROVIDER_LOGIN_REQUIRED,
                                 summary="Login required. Run: claude auth login")
                yield make_event(RUN_FAILED,
                                 summary="Login required. Run: claude auth login",
                                 error="authentication_failed")
                return

            for block in content:
                block_type = block.get("type", "")

                if block_type == "text":
                    text = block.get("text", "")
                    if text:
                        if not assistant_started:
                            yield make_event(ASSISTANT_STARTED,
                                             summary="Generating response")
                        full_so_far = "".join(accumulated_text)
                        if text.startswith(full_so_far):
                            delta = text[len(full_so_far):]
                        else:
                            delta = text
                        if delta:
                            accumulated_text.clear()
                            accumulated_text.append(text)
                            yield make_event(ASSISTANT_DELTA, text=delta)

                elif block_type == "tool_use":
                    tool_id = block.get("id", "")
                    tool_name = block.get("name", "tool")
                    tool_input = block.get("input", {})

                    # Track this tool for matching with results
                    self._active_tools[tool_id] = {
                        "name": tool_name,
                        "input": tool_input,
                        "start_time": time.time(),
                    }

                    summary = _tool_summary(tool_name, tool_input)
                    input_text = _tool_input_display(tool_name, tool_input)

                    yield make_event(TOOL_STARTED,
                                     summary=summary,
                                     tool_name=tool_name,
                                     tool_id=tool_id,
                                     tool_input=input_text,
                                     tool_limit=_tool_limit(tool_name, tool_input))

                elif block_type == "tool_result":
                    tool_use_id = block.get("tool_use_id", "")
                    is_error = block.get("is_error", False)
                    result_content = block.get("content", "")

                    # Extract text from result
                    output_text = ""
                    if isinstance(result_content, list):
                        parts = []
                        for item in result_content:
                            if isinstance(item, dict) and item.get("type") == "text":
                                parts.append(item.get("text", ""))
                            elif isinstance(item, str):
                                parts.append(item)
                        output_text = "\n".join(parts)
                    elif isinstance(result_content, str):
                        output_text = result_content

                    # Get timing from tracked tool
                    tool_info = self._active_tools.pop(tool_use_id, {})
                    tool_name = tool_info.get("name", "tool")
                    duration = None
                    if tool_info.get("start_time"):
                        duration = round(time.time() - tool_info["start_time"], 1)

                    summary = _tool_summary(tool_name, tool_info.get("input", {}))

                    if is_error:
                        yield make_event(TOOL_FAILED,
                                         summary=summary,
                                         tool_name=tool_name,
                                         tool_id=tool_use_id,
                                         tool_output=output_text[:2000],
                                         duration=duration)
                    else:
                        yield make_event(TOOL_COMPLETED,
                                         summary=summary,
                                         tool_name=tool_name,
                                         tool_id=tool_use_id,
                                         tool_output=output_text[:2000],
                                         duration=duration)

        elif event_type == "rate_limit_event":
            info = event.get("rate_limit_info", {})
            if info.get("status", "") != "allowed":
                yield make_event(PROVIDER_RATE_LIMITED,
                                 summary="Rate limited",
                                 resets_at=info.get("resetsAt"))

        elif event_type == "result":
            is_error = event.get("is_error", False)
            self._capture_result_stats(event)
            if is_error and "No conversation found" in str(event.get("errors")):
                self._resume_missing = True  # send() starts over
                return
            if is_error:
                result_text = event.get("result", "Unknown error")
                if "login" in result_text.lower():
                    yield make_event(PROVIDER_LOGIN_REQUIRED,
                                     summary="Login required. Run: claude auth login")
                    yield make_event(RUN_FAILED,
                                     summary="Login required. Run: claude auth login",
                                     error=result_text, **self._final_stats)
                else:
                    yield make_event(RUN_FAILED, summary=result_text,
                                     error=result_text, **self._final_stats)

    def _capture_result_stats(self, event):
        """Stash the `result` event's usage so RUN_COMPLETED can carry it.

        Everything needed to populate `agent_work_log`'s five telemetry
        columns already existed except this. `store.create_work_log_entry`
        has named `cost_usd`, `input_tokens`, `output_tokens`,
        `duration_ms` and `num_turns` in its INSERT since the table was
        added, and `service.py` passes the terminal event's `data` dict
        straight in as `stats` — but the success path of this branch read
        only `is_error` and dropped the payload, so all five have been
        NULL across every row ever written (1,395 of them, measured
        2026-11-21, which is what `no_new_unmaintained_columns` has been
        reporting).

        **It has to be stashed rather than attached where it arrives.**
        The `result` event is the stream's last JSON line; RUN_COMPLETED
        is emitted later, from the returncode check after stdout EOF, and
        that is the event `service.py` turns into a work-log row. Yielding
        the usage from here instead would mean no work-log row carries it,
        because this branch yields a terminal event only on error.

        Keys are mapped to what the consumer already reads, not to what
        the CLI calls them: `store` asks for `turns`, the CLI says
        `num_turns`. Mapping here keeps the fix to one file. Absent keys
        are left out rather than written as 0 — a run whose usage the CLI
        did not report should stay NULL, since 0 would claim it was free.
        """
        usage = event.get("usage") or {}
        candidates = {
            "cost_usd": event.get("total_cost_usd"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "duration_ms": event.get("duration_ms"),
            "turns": event.get("num_turns"),
        }
        self._final_stats = {k: v for k, v in candidates.items()
                             if v is not None}

    def cancel(self):
        self._cancelled = True
        self._kill_process()

    def _kill_process(self):
        if self._process and self._process.poll() is None:
            try:
                self._process.terminate()
                try:
                    self._process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._process.kill()
            except Exception as e:
                logger.warning(f"Error killing Claude process: {e}")

    def cleanup(self):
        self._kill_process()
        self._cancelled = False
        self._process = None
        self._active_tools = {}


def _tool_summary(tool_name, tool_input):
    """Human-readable one-line summary for a tool use."""
    if tool_name in ("Read", "read"):
        path = tool_input.get("file_path", "file")
        return f"Read({_short_path(path)})"
    elif tool_name in ("Edit", "edit"):
        return f"Edit({_short_path(tool_input.get('file_path', 'file'))})"
    elif tool_name in ("Write", "write"):
        return f"Write({_short_path(tool_input.get('file_path', 'file'))})"
    elif tool_name in ("Bash", "bash"):
        cmd = tool_input.get("command", "")
        desc = tool_input.get("description", "")
        label = desc if desc else cmd[:60]
        return f"Bash({label})"
    elif tool_name in ("Grep", "grep"):
        return f"Grep({tool_input.get('pattern', '')})"
    elif tool_name in ("Glob", "glob"):
        return f"Glob({tool_input.get('pattern', '')})"
    elif tool_name in ("WebSearch", "web_search"):
        return f"WebSearch({tool_input.get('query', '')})"
    elif tool_name in ("WebFetch", "web_fetch"):
        return f"WebFetch"
    elif tool_name == "ToolSearch":
        return f"ToolSearch({tool_input.get('query', '')})"
    elif tool_name in ("Task", "TaskCreate"):
        return f"Task({tool_input.get('description', '')[:40]})"
    elif tool_name == "Agent":
        return f"Agent({tool_input.get('description', '')[:40]})"
    else:
        return tool_name


def _tool_limit(tool_name, tool_input):
    """Seconds after which this tool is stopped, or None if nothing stops it.

    Bash only: 120s unless the call says otherwise. A background command
    returns at once, so its own limit says nothing about this wait.
    """
    if tool_name not in ("Bash", "bash") or tool_input.get("run_in_background"):
        return None
    try:
        return round(float(tool_input.get("timeout") or 120000) / 1000)
    except (TypeError, ValueError):
        return None


def _tool_input_display(tool_name, tool_input):
    """Format tool input for display in the Org buffer."""
    if tool_name in ("Bash", "bash"):
        return tool_input.get("command", "")
    elif tool_name in ("Read", "read"):
        path = tool_input.get("file_path", "")
        parts = [path]
        if tool_input.get("offset"):
            parts.append(f"offset: {tool_input['offset']}")
        if tool_input.get("limit"):
            parts.append(f"limit: {tool_input['limit']}")
        return "\n".join(parts) if len(parts) > 1 else path
    elif tool_name in ("Edit", "edit"):
        path = tool_input.get("file_path", "")
        old = tool_input.get("old_string", "")
        new = tool_input.get("new_string", "")
        if old and new:
            return f"{path}\n-{_truncate(old, 100)}\n+{_truncate(new, 100)}"
        return path
    elif tool_name in ("Write", "write"):
        path = tool_input.get("file_path", "")
        content = tool_input.get("content", "")
        return f"{path} ({len(content)} chars)"
    elif tool_name in ("Grep", "grep"):
        parts = [f"pattern: {tool_input.get('pattern', '')}"]
        if tool_input.get("path"):
            parts.append(f"path: {tool_input['path']}")
        if tool_input.get("glob"):
            parts.append(f"glob: {tool_input['glob']}")
        return "\n".join(parts)
    elif tool_name in ("Glob", "glob"):
        return tool_input.get("pattern", "")
    else:
        # Generic: show as compact JSON
        return json.dumps(tool_input, indent=2)[:500]


def _short_path(path):
    """Shorten a file path for display."""
    if not path:
        return ""
    parts = path.split("/")
    if len(parts) > 3:
        return "/".join(["..."] + parts[-3:])
    return path


def _truncate(text, max_len):
    """Truncate text with ellipsis."""
    text = text.replace("\n", "\\n")
    if len(text) > max_len:
        return text[:max_len] + "..."
    return text
