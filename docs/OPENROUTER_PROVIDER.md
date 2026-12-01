# OpenRouter provider: non-Claude models in Temple Agent

Temple Agent had two providers: `fake` (a test stub) and `claude-code`.
This adds `openrouter`, which is one API key in front of ~470 models from
OpenAI, Google, DeepSeek, Meta, Mistral, xAI and others.

## The one thing to know first

**This provider has no tools.** A session on it can read the
conversation and answer; it cannot run commands, read files, edit
anything, or query the database.

That is a deliberate boundary, not an unfinished feature. Run policies
(`readonly` / `commit` / `publish`, see `src/agent/guard.py`) are
enforced by a Claude Code **PreToolUse hook** that the provider installs
via `claude --settings`. Nothing in a raw chat-completions call passes
through that hook, so a tool-calling loop here would be a second,
unguarded path to `Bash` and `Edit` — exactly what the guard exists to
prevent. Wiring tools means first giving the guard a
provider-independent enforcement point.

Consequences worth internalising:

- `templedb ai agent run --provider openrouter --policy …` is **refused**,
  rather than accepted and silently unenforced.
- Nothing in these sessions writes findings, todos or asks: those arrive
  through MCP tools, which are tools.
- Use it for a second opinion, for triaging a long paste, for comparing
  two models on one prompt. Use `claude-code` when the agent must *do*
  something.

## Setup

The API key is read in this order, first hit wins:

1. `$OPENROUTER_API_KEY`
2. the secret scoped to the session's project
3. a global secret
4. any stored `OPENROUTER_API_KEY` row

Steps 2–4 exist because the keys here are project-scoped: on 2026-12-01
both stored rows belonged to projects (`bza`, `woofs_projects`) and none
was global. A global-only lookup — which is what `backup.py` does for
its own credentials — would report "no key configured" against a
database holding two working ones.

To store one globally:

```bash
templedb env var set --global --secret OPENROUTER_API_KEY --keys <keyname> sk-or-v1-...
```

Decryption uses `age` against `~/.age/key.txt` or
`~/.config/sops/age/keys.txt`, directly rather than through
`templedb env var get --secret` — that command asks `Decrypt using
<keyfile>? [Y/n]` on a tty, and a provider under `ai agent serve` has
nobody to answer it.

Check it:

```bash
templedb ai agent doctor --provider openrouter
```

which reports the key's source, the default model, the account's
remaining budget, the catalogue size, and the no-tools caveat.

## Picking a model

```bash
templedb ai agent models                        # all ~470, with prices
templedb ai agent models --search deepseek      # narrow
templedb ai agent models --search gemini --limit 10
templedb --json ai agent models                 # for scripts
```

Prices are USD per million tokens. `*` marks the configured default.
`/models` is a public endpoint, so this works before any key is stored.

## Running

```bash
# headless, one prompt
templedb ai agent run --provider openrouter --model deepseek/deepseek-chat \
  -m "Review this design note for holes" -p templedb

# the default model from the provider config
templedb ai agent run --provider openrouter -m "..."
```

In Emacs: `M-x templedb-agent-new-openrouter` prompts for a project and
completes the model against the live catalogue (prefix argument
re-fetches). It deliberately does **not** offer to resume the project's
most recent session the way `templedb-agent-new` does — that session is
almost always a `claude-code` one, and resuming it would discard the
model you just picked.

## Where you can choose a provider and a model

| surface | how |
|---|---|
| `ai agent run` | `--provider openrouter --model X` |
| `ai agent task add` / `task update` | `--provider`, `--model` (migration 146) |
| `ai agent providers` | the list `--provider` accepts, with a tools column |
| `ai agent models` | the ~470 ids `--model` accepts, with prices |
| Emacs, new session | `C-u M-x templedb-agent-new` → prompts provider, then model |
| Emacs, non-Claude | `M-x templedb-agent-new-openrouter` |
| Emacs, live session | `templedb-agent-set-model` (`, M`) — effective next turn |
| protocol | `session.create` takes `provider`/`model`; `session.set_model` switches one |

Two behaviours worth knowing:

- **`C-u templedb-agent-new` skips the resume offer.** That offer hands
  back the project's most recent session, which carries its *own*
  provider and model — accepting it would silently discard the choice
  you just made.
- **`set-model` is refused while a run is active.** Switching under a
  turn in flight would split one turn's output and cost across two model
  ids in the work log. Cancel or wait.

`templedb-agent-set-model` previously assigned `templedb-agent-default-model`
and nothing else — a global consulted only at session-*create* time. So
pressing `, M` in a live buffer changed nothing about that session while
printing `Model: opus`, which is worse than having no key at all. It now
goes through `session.set_model`.

### Policies and tool-less providers

A run policy is a Claude Code PreToolUse hook, so it means nothing on a
provider with no tools. `--policy` is refused in `run` and in
`task add`, and moving an existing task onto a tool-less provider
**clears** its policy (and moving back sets `commit`, because running
unguarded is the wrong default). A task row outlives the shell that
wrote it; whoever reads `task show` in a month would otherwise see
`policy: readonly` and reasonably believe it.

The stored value for "no policy" is the string `none`, not NULL:
`agent_tasks.policy` is `TEXT NOT NULL` (migration 144), and SQLite
cannot drop a NOT NULL without rebuilding a table the deployed binary
is still writing to. `tick` translates `none` back to `None` before the
provider sees it, and `--policy` does not accept it.

### What this does not make true

A tool-less provider cannot do a task that needs tools. The existing
task rows (`janitor`, `nightly-doctor`, the bza authoring tasks) all
read, edit and commit, so pointing them at `openrouter` would produce a
run that talks about the work instead of doing it. The useful target is
a *new* kind of task: summarise, triage, review a paste, second-opinion
a decision.

## Configuration

Per-provider settings live in `agent_providers.config_json`:

| key | meaning |
|---|---|
| `default_model` | model when a session names none |
| `api_base` | override the endpoint (proxy, test) |
| `max_tokens` | cap the reply length |
| `temperature` | sampling temperature |
| `system_prompt` | replace the built-in system prompt |
| `extra_system` | append to the built-in system prompt |
| `referer`, `title` | OpenRouter attribution headers |

Re-pointing the default model is an `UPDATE`, not a code edit plus a nix
rebuild — which matters because model ids get retired, and a retired
default is an HTTP 400 on the first message of every new session.

`config_json` had existed and never been read: every call site
instantiated providers with `config=None`, which was invisible because
`ClaudeCodeProvider`'s only config key (`executable`) has a correct
fallback. `service._provider_config` decodes it now.

## Cost accounting

Requests send `usage: {"include": true}`, so the final SSE chunk carries
a real `cost` in USD off the account's credit. It is mapped onto
`agent_work_log`'s column names (`cost_usd`, `input_tokens`,
`output_tokens`, `duration_ms`, `turns`) and shows up in
`templedb ai agent log` like any other run.

Absent values are left NULL rather than written as 0, the same rule
`claude_code` follows: 0 claims a run was free, and a cost report cannot
tell that apart from a cheap run.

## Model persistence

`agent_sessions.model` was NULL across all 560 rows — nothing ever wrote
to it, and `no_new_unmaintained_columns` had been reporting exactly that.
It matters here because "which model is this session?" has 470 possible
answers and the provider default can move under a config edit, so
reopening a session could silently land on a different model.
`create_session` now writes back whatever the provider settled on, and
Emacs sends `model` on `session.create` (it previously sent it from one
of two byte-identical copies of that call and not the other; the copies
are now one function).

## Deploying it

The provider row is `migrations/145_openrouter_provider.sql`. After
landing the code in the DB:

```bash
templedb admin db migrate --from-db      # applies 145 without a rebuild
templedb publish run templedb -m "..."   # then a rebuild for the code
```

The Python changes are inert until a rebuild, since the installed
package is what `ai agent serve` runs. `TEMPLEDB_DEV_MODE=1` with
`TEMPLEDB_DEV_SRC` pointed at a workspace runs DB-current code in the
meantime.

## What tests cover

`tests/agent/test_openrouter_provider.py` (22 tests) pins the three
places this provider has to agree with something outside itself: the SSE
shape (deltas, late usage chunk, `[DONE]`, non-JSON keepalive comments),
the stats key mapping, and the message filter that drops the service's
empty assistant placeholder — several upstreams answer 400 to an
empty-content message, which would break a session from its second turn
onward.

The live endpoint was exercised by hand on 2026-12-01: `doctor`, a real
streamed completion, a retired model id (400, not 404) and a rejected
key (401). The fixtures are copied from what it returned.
