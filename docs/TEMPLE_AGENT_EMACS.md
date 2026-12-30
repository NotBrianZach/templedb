# Temple Agent: the Emacs integration

How Claude runs *inside* Emacs as a native Org buffer rather than a terminal
pane, what each moving part is responsible for, and the workflows the design
is actually built around.

Written 2026-10-01 against `integrations/emacs/templedb-agent.el` and
`src/agent/`; §7a added 2026-10-15 when the session list became the roster;
§3a rewritten 2026-11-08 when the multi-pane layout was removed in favour of
a strictly single-buffer interface. Line numbers are indicative; the
structure is the durable part.

---

## 1. The one-sentence version

A `templedb` subprocess speaks JSON-lines over stdio to Emacs; Emacs renders
the conversation as an Org document whose sections are individually owned by
either you or the agent; and the agent can write back into that document
mid-run through MCP tools that cross a process boundary via a database
table.

The last clause is the only genuinely surprising part of the design. See §5.

---

## 2. Architecture

Four processes, not two:

```
┌─ Emacs ─────────────────────────────────────────────────────┐
│  templedb-agent.el — Org buffer, ewoc, section anchors      │
└───────────────┬─────────────────────────────────────────────┘
                │  JSON-lines over stdio (one object per line)
┌───────────────▼─────────────────────────────────────────────┐
│  templedb ai agent serve --stdio                            │
│    src/agent/protocol.py   ProtocolServer   — framing       │
│    src/agent/service.py    AgentService     — orchestration │
│    src/agent/store.py      AgentStore       — single writer │
└───────────────┬─────────────────────────────────────────────┘
                │  spawns
┌───────────────▼─────────────────────────────────────────────┐
│  claude (Claude Code CLI)   src/agent/providers/claude_code │
└───────────────┬─────────────────────────────────────────────┘
                │  MCP (stdio)
┌───────────────▼─────────────────────────────────────────────┐
│  templedb MCP server — src/mcp_server.py, 22 tools          │
└─────────────────────────────────────────────────────────────┘
```

Responsibilities:

| Layer | Owns |
|---|---|
| `templedb-agent.el` | All rendering. Holds no authoritative state — the buffer is rebuilt from the DB on `, g`. |
| `protocol.py` | Line framing, request/response ids, thread-safe writes. Methods: `session.create/open/list/close`, `message.send`, `run.cancel/resume`, `events.since`, `notes.get/set`, `provider.doctor`. |
| `service.py` | Session and run lifecycle, provider dispatch, streaming with batched writes (`FLUSH_INTERVAL = 0.25`), crash recovery. |
| `store.py` | Every agent-table mutation. Single-writer by convention, with `_retry_on_lock` exponential backoff so a GUI or CLI write lock doesn't kill a session. |
| `providers/` | Normalising provider-specific output into the event vocabulary in `events.py`. `fake.py` exists so the stack is testable without burning tokens. |

The provider abstraction is real, not aspirational: `events.py` defines a
closed vocabulary (`ALL_TYPES`) that providers must map into, so Emacs never
sees a Claude-shaped payload.

---

## 3. The Org buffer is the interface

A session renders as one Org document. Sections are not decoration — each has
a distinct owner and lifecycle.

**Yours to edit:**

| Section | Role |
|---|---|
| `Goal` | Sent to Claude with *every* message. The anti-drift mechanism. |
| `Next Prompt` | Your message. `C-c C-c` sends and clears it. |
| `Notes` | Persisted to the DB on run completion (`--save-notes-to-db`). |
| `Scratch` | Never sent. Genuinely local. |

**Agent-owned, written mid-run:**

| Section | Written by |
|---|---|
| `Findings` | `templedb_agent_note_finding` / `_finding_remove` |
| `Decisions` | `templedb_agent_decision_record` / `_decision_supersede` |
| `Evidence` | `templedb_agent_evidence_add` / `_evidence_retract` |
| `Todo` | `templedb_agent_todo_add` / `_todo_done` |
| `Open Questions` | `templedb_agent_question_add` / `_question_answered` |
| `dynamic:*` | `templedb_agent_section_write` — arbitrary named sections |

All five built-in sections are **state, not a log**: each add verb has a
closing verb, and an agent is expected to use it. `_finding_remove` was
missing until 2026-12-09, and the shape of the gap is worth remembering,
because it reads as a behaviour problem and is not one. Measured across
the whole database the day it was added:

| Section | Entries | Closed |
|---|---|---|
| `todo` | 1477 | 409 |
| `open-questions` | 191 | 46 |
| `findings` | 3659 | **0** |

Zero out of 3659, in 606 sessions — not agents neglecting findings while
closing todos at 28%, but the one section with nothing to call. Both
halves of the transport were already in place: `remove_section_entry` is
what the user→agent "I deleted this line" path uses, and
`templedb-agent.el` has handled `agent.section.finding.remove` since the
sections shipped. Only the agent-facing tool was absent.

`_finding_remove` **deletes** rather than flagging `superseded` and
rendering it struck through, which is what `_todo_done` does. A done
todo is still true and worth seeing; a retracted finding is false, and a
pane whose job is "facts you can trust at a glance" is made worse by
keeping false ones visible however they are styled. Its required
`reason` plus the `tool_calls` row is the audit trail.

**Neither:**

| Section | Note |
|---|---|
| `Now` | Live status line. What Claude is doing *right now*. |
| `Context` | The context basket (§6). Toggled, not typed. |
| `Conversation` | Exclusively owned by an ewoc. The source warns that nothing may `insert` between that anchor and `Next Prompt` — all edits go through ewoc mutations. |

Sections are located by **text-property anchors**, not by regex. The old
`templedb-agent--section-heading-regex` is still present but explicitly
marked `DEPRECATED ... kept only for legacy callers`. If you extend this,
use the anchor API — regex matching breaks the moment a tool result contains
a line starting with `* `.

### 3a. One session, one buffer

A session is exactly one buffer: one org file, one window, every section
from `Guide` down to `Scratch` in `templedb-agent--section-order`. There
is no pane layer, no sidebar and no split to configure, and that is a
deliberate choice rather than a thing not built yet.

There used to be a `templedb-agent-layout` (`C-c C-3`) that showed the
same session as three windows — state in a sidebar, conversation top
right, `Next Prompt` underneath — built from *indirect buffers*
(`make-indirect-buffer`) each narrowed to a contiguous span of the base.
It was removed because the split cost a whole second rendering contract:

- Every section re-render, every agent event and every new exchange had
  to re-narrow every pane, because a narrowing's bounds move when the
  text inside them changes size.
- A full `--render-buffer` erases the buffer, which collapsed every
  pane's restriction to nothing and needed repairing before anyone saw
  it.
- Overlays are the one thing an indirect buffer does *not* share, so the
  fading highlight on a fresh agent write was invisible in the panes.
- A pane held no buffer-local session state, so every binding needed a
  parallel `templedb-agent-view-*` wrapper that re-entered the base, and
  the `,` major-mode leader did not work in a pane at all.
- Retitling a session meant retitling its panes too, including ones
  orphaned by re-running the major mode in the base.

None of that bought anything `C-x 3` does not. Split the window with
Emacs if you want two places in the file at once; the only thing the
layout gave that plain windows do not is "put point where I type", which
is `C-c C-n` (`templedb-agent-focus-prompt`).

### 3b. Buffer names, and which spacemacs layout they land in

A session buffer is named for its identity as far as that identity is
known: `*Temple Agent: woofs_projects #357 fix the shop UI test*`. The
title is the session's own — the first 80 characters of its first user
message, the same string the roster and `fleet` show — truncated to
`templedb-agent-buffer-name-title-width` (36).

Identity arrives in pieces, so the name is rewritten as each piece lands:
the project when you pick it, the id when `session.create` answers, the
title the first time you send anything (`templedb-agent-send` derives it
locally with the same rule `Service._run` uses server-side, rather than
waiting for a reopen to learn it). `templedb-agent--retitle-buffer` is
idempotent and runs on all of those paths.

Two consequences. Nothing may find a session buffer by guessing its
name — use `templedb-agent--session-buffer`, which matches on
buffer-local session state. And the overseer buffer, which *is* found by
exact name, sets `templedb-agent--buffer-name-pinned`.

Each session buffer is also claimed by a **spacemacs layout**
(a persp-mode perspective), so dispatching a fleet does not pile five
buffers into whatever layout you were reading code in:

| `templedb-agent-perspectives` | Layout |
|---|---|
| `project` (default) | one per project — `@woofs_projects` |
| `fleet` | one for every agent — `@agents`; the roster and manager join it |
| `session` | one per session — `@agent#357` |
| `nil` | off — buffers land wherever they are created |

`templedb-agent-new` enters the layout *before* creating the buffer, so
the buffer is born there rather than being moved out of somewhere else;
opening by id claims it once `session.open` says what project it is on.
`templedb-agent-perspective-switch` nil files buffers into their layouts
without moving you, which is what you want while something is
dispatching in the background. All of it is inert unless `persp-mode` is
on, and every persp call is wrapped — a layout is a convenience and must
never stop a session opening.

`M-x templedb-agent-rename-buffers` (`SPC a T A N`) retitles and re-homes
every agent buffer already on screen, filling in project and title from
`ai agent fleet --json`. That is the fixup path after
`templedb-agent-reload-from-checkout`.

### Reading the markers

| Marker | Where | Meaning |
|---|---|---|
| `- [ ]` / `- [X]` | Todo | Open vs done |
| `~low~` `~medium~` `~high~` | Todo | Priority |
| `[?]` / `[✓]` | Open Questions | Answered entries show `→ <answer>` inline |
| `[3t · 2.4s]` | Conversation heading | Tools used · duration. Gains a fail slot: `[3t/1f · 2.4s]` |
| `[F:n T:n Q:n D:n]` | modeline | Open counts; empty categories elided |
| brief highlight | any agent entry | Fresh-write fade on newly appended entries |

The modeline counter is the quiet win: you can see the agent has logged
three findings without unfolding anything.

---

## 4. The event model

Events flow provider → service → Emacs, where `--handle-event` dispatches on
a `pcase`. The vocabulary:

- **Run:** `run.started` / `.completed` / `.failed` / `.interrupted`
- **Assistant:** `assistant.started` / `.delta` / `.completed` — `.delta`
  drives incremental rendering
- **Tool:** `tool.started` / `.completed` / `.failed` — rendered as
  collapsible rich blocks that mutate in place from `RUNNING` to
  `DONE`/`FAILED`
- **Provider:** `provider.rate_limited`, `provider.login_required` — the
  latter surfaces `Run: claude auth login` rather than a stack trace
- **Agent-to-user:** `agent.ask.question`, `agent.message`,
  `agent.section.*`, `agent.exchange.suggestions.write`

Streaming is batched at 250ms rather than per-token, which is why the buffer
stays responsive during long outputs.

---

## 4a. Filesystem alerts — being told the agent is done

The event stream above only reaches whoever launched the run. An Emacs
restarted mid-run, a second frame on another workspace, a
`templedb ai agent` invocation from cron — none of them see
`run.completed`, which is exactly the moment someone who walked away
wants to hear about. In-buffer, a finished run with its buffer hidden
gets `templedb-agent--notify-if-hidden`, which is an echo-area
`message`: gone the instant anything else prints.

So terminal and blocked events also get written to disk, and Emacs
watches the directory.

**Producer** — `src/agent/alerts.py`, registered on
`AgentService.__init__` (not on `ProtocolServer`, so a CLI or cron run
alerts too). Six event types drop a file; the rest are ignored, because
`tool.started` fires hundreds of times a run and alerting on that
trains you to ignore the channel:

| event | kind | urgency |
|---|---|---|
| `run.completed` | `done` | normal |
| `run.failed` | `failed` | critical |
| `run.interrupted` | `interrupted` | low |
| `agent.ask.question` | `ask` | critical |
| `provider.login_required` | `login` | critical |
| `provider.rate_limited` | `rate_limited` | normal |

One JSON file per alert in `~/.local/share/templedb/alerts`
(`TEMPLEDB_AGENT_ALERT_DIR`), named so that string order is time order.
Written to a tempfile and `os.replace`d, because a watcher fires on
*create* and would otherwise race a half-written buffer. The payload is
pre-rendered — `title`, `body`, `urgency` are ready to hand to libnotify
— so a consumer needs no knowledge of TempleDB event types:

```json
{"schema": 1, "kind": "ask", "urgency": "critical",
 "title": "Agent needs you — templedb",
 "body": "Ship it or hold?\nFix the thing\nsession #412 · templedb",
 "event_type": "agent.ask.question", "session_id": 412, "run_id": 931,
 "ask_id": "a42", "project_slug": "templedb", "created_at": "..."}
```

Writes never raise into the event path: an alert is a courtesy, and
losing one must not fail the run that produced it. `AGENT_ALERT_KEEP`
(default 200) bounds the directory — nothing acknowledges an alert, so
a newest-N window is what stops it growing, and a window rather than
delete-on-read means a consumer that starts late still sees what it
missed. `TEMPLEDB_AGENT_ALERTS=false` turns the whole thing off.

**Consumer** — `templedb-agent-alerts-mode`, a global minor mode in
`templedb-agent.el`. It enables itself the first time an agent buffer
opens; enable it from your init file to catch alerts from the moment
Emacs starts. Delivery is a D-Bus notification, falling back to
`notify-send`, falling back to the echo area.

```elisp
(setq templedb-agent-alert-method 'desktop)        ; or 'echo, or nil
(setq templedb-agent-alert-kinds '("done" "failed" "ask" "login"))
(templedb-agent-alerts-mode 1)
```

- `M-x templedb-agent-alerts-show` — what is on disk right now
- `M-x templedb-agent-alerts-clear` — delete it all
- `templedb-agent-alert-replay-on-start` (default nil) — alerts already
  on disk when the watch starts are history, not news, so they are
  marked seen rather than announced
- `templedb-agent-alert-poll-interval` — set it when file notification
  is unavailable (some network and FUSE filesystems) and the watch also
  rescans on a timer

The watcher **rescans the directory** on any notification rather than
trusting the reported action: the producer's write-then-rename surfaces
as `created`, `changed` or `renamed` depending on the backend (inotify
reports the rename pair, gfilenotify does not), and a rescan keyed on a
seen-table is immune to the difference. The seen-table is also what
makes repeated scans idempotent, and it drops entries whose file the
producer has pruned — safe because alert names are unique, so a pruned
name never returns.

Note for debugging under `emacs --batch`: `sit-for` does not dispatch
file-notify events, so a batch harness that sleeps will see the watch
descriptor exist and nothing ever arrive. Pump with
`(read-event nil nil 0.1)` in a loop, as `filenotify-tests.el` does.

---

## 5. The MCP bridge — the non-obvious part

When Claude calls `templedb_agent_note_finding`, that tool executes in the
**MCP server process**, which is a child of the `claude` subprocess — not in
`AgentService`. It therefore has no access to the event callback that would
push a line to Emacs.

The solution is a database-backed queue:

```
MCP tool handler  ──writes row──▶  agent_pending_events   (migration 084)
                                   agent_pending_asks     (migration 080)
                                            │
AgentService._ask_poll_loop  ──polls 300ms──┘
                                            │
                                     re-emits as events
                                            │
                                            ▼
                                          Emacs
```

`_ask_poll_loop` (`service.py:546`) handles both transports in one thread
rather than two per session, and marks rows dispatched so they fire once.

The two tables differ in direction:

- `agent_pending_events` — **one-way**. Fire and forget (findings, todos).
- `agent_pending_asks` — **round-trip**. `templedb_ask_user` blocks until the
  human answers in Emacs; the answer travels back by `ask_id`.

This is why the agent can populate `Findings` *while still working*, instead
of dumping everything in a final message. It is also why a stale
`ai agent serve` process is harmful: two pollers will race the same rows.

---

## 6. The context basket

Rather than re-pasting files, `Context` is a declarative set assembled per
message by `--build-context-payload`. Toggleable items (`context.py`):

| Item | Default |
|---|---|
| Project prompt (rules, workflow, MCP tools) | on |
| Recent commits | on |
| Full file tree | off |
| Language breakdown | off |
| Environment | off |
| Selected files (contents) | off |

Add to it with `, x a` (project), `, x f` (file picker), `, x b` (current
buffer), `, x v` (region). Toggle with `, x t`.

`_resolve_cwd` sets the provider subprocess's working directory to the first
project in the basket, so the right `CLAUDE.md` autoloads. The basket is
therefore not only *what Claude is told* but *where Claude stands*.

---

## 7. Keybindings

**Anywhere:**

| Key | Action |
|---|---|
| `SPC a T A n` | New session |
| `SPC a T A o` | Open session by id |
| `SPC a T A l` | Roster — all sessions, bucketed (§7a) |
| `SPC a T A ?` | Ask about symbol at point |
| `SPC a T A L` | Work log |
| `SPC a T A d` | Doctor (provider health) |
| `SPC a T A N` | Retitle and re-home every agent buffer (§3b) |

**In the agent buffer** — `C-c` chords and `,` major-mode leader:

| Key | Action |
|---|---|
| `C-c C-c` | Send |
| `C-c C-k` | Cancel run |
| `C-c C-r` | Resume interrupted run |
| `C-c C-q` | Close session |
| `C-c C-s` | Save user-owned sections |
| `C-c C-l` | Reload from checkout |
| `C-c C-n` | Jump to the end of `Next Prompt`, ready to type |
| `C-c u` | Remove agent entry at point |
| `, i` | Send guidance *while Claude works* |
| `, g` | Refresh buffer from DB |
| `, x a/r/t/l/f/b/v` | Context: add/remove project, toggle, list, add file/buffer/region |
| `, s n/s/l/f/q` | Session: new/switch/list/fork/close |
| `, /` | Slash command (`/compact`, `/review`, `/cost`) |
| `, P` | Plan mode (read-only) |
| `, M` | Model (sonnet/opus/haiku) |
| `, p` | Permission mode |
| `, ?` | Debug: process, stderr, pending |
| `, K` | Kill stuck process |

`, i` is worth internalising — mid-run steering without cancelling is the
main ergonomic advantage over a terminal.

There is one buffer per session and no pane variants of these keys (§3a),
so every chord above works wherever point is in the file.

---

## 7a. The roster

`SPC a T A l` (or `M-x templedb-agent-roster`) is no longer a flat list of
sessions. It is a triage buffer: every session grouped by **who is blocked**,
auto-refreshing while it is on screen.

| Bucket | Means |
|---|---|
| `NEEDS INPUT` | a *live* ask or an undecided decision — the agent is stopped, waiting on you |
| `WORKING` | `status='running'`; `⚠ stalled` when the newest event is >180s old |
| `NEEDS ATTENTION` | failed, cancelled or interrupted — an interrupted run is *resumable*, so it is not "done" |
| `DONE · your turn` | the agent finished its turn |
| `IDLE` | finished >2d ago, or never started |

The roster is a `special-mode` buffer, which evil puts in **motion
state** — and a state map outranks the major-mode map. Six of the plain
bindings name keys motion state already owns, so under evil (Spacemacs)
they move the cursor instead. Those six get an alias on a key evil
leaves free; vim motion is never stolen back, so `k`, `n`, `/`, `gg` and
`G` still do what your fingers expect. The header line in the buffer is
generated from the live keymaps, so it always shows the column that
applies to *your* config.

| Action | Vanilla / holy | Under evil |
|---|---|---|
| **guide — every key and the fleet toolset** | `?` | `g ?` |
| **chat with the fleet overseer** | `C` | `C` |
| open the session | `RET` | `RET` |
| reply without leaving the roster | `c` | `c` |
| answer a live question inline | `a` | `a` |
| dispatch a new agent (`C-u` = explicitly no isolation) | `d` | `d` |
| next session needing human attention | `!` | `!` |
| resume | `r` | `r` |
| next · previous row | `n` / `p` | `C-n` / `C-p` (or `p`) |
| kill the agent | `k` | `x` |
| reap orphaned serve processes | `K` | `R` |
| expire undeliverable asks | `X` | `X` |
| filter by project | `P` | `P` |
| filter by substring | `/` | `s` |
| fold a bucket | `TAB` | `TAB` |
| refresh | `g` | `g r` |
| toggle auto-refresh | `G` | `g A` |
| quit | `q` | `q` |

Both sets stay bound at all times; the evil column only exists because
`evil-define-key*` installs an auxiliary map that outranks the state
maps. The wiring is `templedb-agent--roster-evil-setup`, and it declares
the *whole* roster map rather than just the six — normal state binds
`c`/`d`/`r`/`a`/`p`/`x` as operators, so a roster buffer that ever
landed in normal state would otherwise lose nearly everything.

### 7b. The guide (`?` / `g ?`)

Don't memorise the table above — ask the buffer. `?` opens a guide
window listing every command, the bucket meanings, the `F`/`T`/`Q` badge
legend and the fleet toolset below. The key column is resolved with
`substitute-command-keys` against the *live* keymaps, so it prints the
bindings your config actually has: an evil user sees `x kill`, a holy
user sees `k kill`, and neither can be wrong. The two-line header inside
the roster is generated the same way.

### 7c. The fleet overseer (`C`)

`RET` chats *with* one agent. `C` chats *about* all of them. It opens a
dedicated session in a side window — the roster stays visible — seeded
with two things: a snapshot of the fleet as it stands, and the
management toolset below. So the opening answer is about the sessions
you are looking at, not an empty context. Ask it what is actually
blocked, what is worth killing, what to dispatch next.

Three deliberate choices:

- **No isolation.** The overseer reads and advises, so it is dispatched
  without a vcs session or edit workspace. Provisioning one would leave
  an unowned checkout behind for nothing — see the `checkout_matches_db`
  note in `CLAUDE.md`.
- **Always a fresh session**, never `templedb-agent-new`'s resume offer.
  That offer's candidate is the project's most recent *live* session,
  which could be any running agent; accepting it would inject the
  overseer brief into somebody else's conversation mid-run.
- **`C` returns to the running overseer**; `C-u C` starts a new one. The
  snapshot in the brief is a point-in-time read and says so — the agent
  is told to re-read the fleet rather than trust it later in the
  conversation.

Its project is `templedb-agent-roster-overseer-project` (default
`templedb`, since the fleet lives in TempleDB's own database).

### 7d. The fleet toolset

One list, `templedb-agent--fleet-tools`, with two readers: the guide
window renders it for you, and the overseer brief hands it to the agent.
They cannot drift into two accounts of how to manage a fleet.

| Command | For |
|---|---|
| `templedb --json ai agent fleet` | the roster itself — the shared vocabulary of bucket + reason |
| `templedb ai agent fleet --bucket needs_input` | just what is blocked on a human |
| `templedb ai agent sessions --project S --status running` | flat session list |
| `templedb ai agent ask list --live` | questions an answer can still reach (inside the 600s deadline) |
| `templedb ai agent log --project S` | what the fleet has been doing |
| `templedb ai agent doctor --provider claude-code` | provider health — a dead provider looks exactly like a stalled session |
| `templedb ai agent notify list --unsent` | queued email check-ins |

Everything above reads. Three entries are marked **DANGER** in the list
itself, and the brief tells the agent to propose them and wait rather
than run them to see what they do:

| Command | Why it is dangerous |
|---|---|
| `ai agent ask respond ID --answer TEXT` | answers *as you* — a human is waiting at that prompt and your text is what they get |
| `ai agent ask expire` | writes off every past-deadline ask; not reversible |
| `ai agent stop-stale` | stops stray `serve` processes — and is the **only** safe way: it excludes its own ancestor chain, where a hand-rolled `kill` can take out the server hosting the session that issued it |

The buckets, the reasons and the stall threshold all come from `templedb ai
agent fleet --json`, so the CLI, this buffer and the GUI cannot drift into
three definitions of "needs input". Bucket rules are in
`store.classify_fleet_row`, which is pure and unit-tested.

The roster is a **reader** — it shells out to the CLI and runs no `ai agent
serve` process of its own. Only the actions that talk to a session spawn or
reuse one, and `c` reuses a live buffer rather than reopening, because
`templedb-agent-open` restarts the serve process and would cut off a run in
flight.

### Two things worth knowing

**Asks are answerable from anywhere.** `templedb_ask_user` polls its *own*
`agent_pending_asks` row for the answer, so the answer only has to land in the
table — it does not have to travel back through the session that asked. Hence
`a` in the roster, and `templedb ai agent ask respond` from any shell.

**But only for 600 seconds.** That is the handler's poll deadline, after which
nothing is listening. The roster only offers *live* asks; `ask respond` refuses
an expired one without `--force`, and `ask expire` sweeps the rest. Before this
split existed, 16 asks aged 8–36 days were sitting `pending` with no reader —
a needs-input queue built on `status='pending'` alone is mostly garbage.

### Dispatch provisions isolation

`d` opens a vcs session, exports it, and *then* runs `templedb edit` — that
order, because the function stamping the `checkouts` row never creates a
session, so an `edit` that runs first leaves `session_id IS NULL`. The session
id goes into the **serve process** environment (the agent's `Bash` calls are
its grandchildren, each with a fresh shell), and the workspace is passed as the
context `cwd`, so the dispatched agent stands in its own tree. Toggle with
`templedb-agent-dispatch-isolation`.

Isolation now fails closed: if the workspace cannot be provisioned, dispatch
aborts instead of silently sharing another agent's edit tree. `C-u d` is the
explicit escape hatch for a deliberately shared run. Dispatch also always
creates a fresh agent session; it never takes the normal new-session resume
offer and injects fleet work into an older conversation.

---

## 8. Workflows

### Code review with durable output
`SPC a T A n` → add project (`, x a`) → set `Goal` to the review criteria →
ask for the review. Findings accumulate in `Findings` as they're discovered
rather than arriving as one wall of text. The modeline shows `[F:7]`. Each
finding survives buffer refresh because it is DB-backed.

### Promote arbitrary Emacs context into durable work

Select a region in any buffer and run `M-x templedb-agent-promote-region`.
Choose a project and state the task. The selected text is wrapped with its
buffer/file source and major mode, then dispatched as a fresh durable agent
session. This is intentionally package-agnostic: source buffers, Org,
compilation output and gptel conversations all use the same bridge.

### "What is this?" from a code buffer
Point at a symbol, `SPC a T A ?`. The symbol and surrounding context go to a
session without leaving the file.

### Long investigation with handoff
Work the problem; the agent files `Findings` and `Open Questions` as it goes.
`Notes` persists your own commentary to the DB. Later, `, s s` back into the
session: the buffer rebuilds from stored events, and the open-question count
tells you where you stopped.

### Branching an approach
`, s f` forks the session — explore a risky refactor without losing the
conversation that got you there.

### Read-only reconnaissance
`, P` (plan mode) before pointing the agent at something you do not want
edited. Permission mode defaults to `bypassPermissions`, so this is a
deliberate narrowing, not a default.

### Cost and context control
`, /` → `/compact` when the conversation grows; `/cost` to check spend.

---

## 9. Operational notes

### Never `kill` an `ai agent serve` PID
Use `templedb ai agent stop-stale [--dry-run]`. The source documents why
(`agent.py:297`): an agent asked "is the DB locked?" once identified three
concurrent agent servers and killed two — including its own parent. The
command excludes the current process's ancestor chain via
`TEMPLEDB_AGENT_SERVER_PID`.

### Session identity
Agent work spanning multiple shells needs a stable session, or `vcs add` in
one call and `vcs commit` in the next land in different sessions. Export
`TEMPLEDB_SESSION=<name>`. `vcs commit` detects the scattered case and prints
this advice.

### When it hangs
`, ?` first — it reports the process state, stderr tail, and pending items.
`, K` only after.

### ⚠ The layer is a composite, and one of its inputs is a stale fork

`~/.emacs.d/private/local-layers/templedb` symlinks to a nix-store
`templedb-spacemacs-layer` assembled from **both** projects. Verified
file-by-file 2026-10-01:

| Layer file | Sourced from | Status |
|---|---|---|
| `packages.el` | `system_config` | identical — this is where leader keys live |
| `local/templedb/templedb.el` | `system_config` | identical |
| `local/templedb-agent/templedb-agent.el` | **`templedb`** (3080 lines) | identical to `integrations/emacs/` |

So `system_config` supplies the layer scaffolding, but the agent client
itself comes from the templedb flake.

That matters because `system_config` *also* contains a copy of the agent
client, at
`emacs.d/layers/templedb/local/templedb-agent/templedb-agent.el` — 1781
lines, shadowed, **not loaded**. It predates agent-writable sections
entirely: zero `agent.section.*` cases in its `pcase` (the live copy has
21), and its section regex lists only
`Guide|Now|Goal|Context|Conversation|Next Prompt|Pinned|Notes|Scratch`. It
still has a `Pinned` section and a `, .` pin command, both of which the live
copy has dropped (`grep -c Pinned` → 0).

Reading it to understand current behaviour will mislead you — it is the
reason this document exists in `templedb/docs/` rather than alongside it.
Deleting it is a separate change, since the surrounding layer directory *is*
still used.

---

## 10. Where to look

| Question | File |
|---|---|
| Protocol methods | `src/agent/protocol.py` |
| Session/run lifecycle, recovery, the poll loop | `src/agent/service.py` |
| Any DB write | `src/agent/store.py` |
| Event vocabulary | `src/agent/events.py` |
| Alert drop-files (done/failed/blocked) | `src/agent/alerts.py` |
| Context basket items | `src/agent/context.py` |
| Adding a provider | `src/agent/providers/base.py` |
| MCP tools | `src/mcp_server.py` |
| Buffer rendering, keymaps, the roster | `integrations/emacs/templedb-agent.el` |
| Bucket rules, ask liveness | `src/agent/store.py` (`fleet`, `classify_fleet_row`) |
| Leader keys | `system_config/emacs.d/layers/templedb/packages.el` |
| Web views of the same data | `src/gui_pages/agent_{sections,sessions,work_log}.py` |