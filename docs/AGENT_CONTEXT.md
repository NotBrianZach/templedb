# Agent context: what a run should know before it starts

`templedb context` assembles ranked, cited, budgeted context about one
subject — a recurring agent task, a graph entity, or an agent session.

Implementation: `src/services/agent_context.py` (the whole judgement),
`src/cli/commands/context.py` (presentation only),
`src/services/context_eval.py` (the evaluation harness),
`src/mcp_server.py` (`templedb_agent_context`).
Tests: `tests/unit/services/test_agent_context.py` (81).

## The problem

`templedb ai agent tick` hands a task's `prompt` to the provider and
nothing else. At the time of writing, `bza-concept-promote` has run 157
times and `templedb-rust-port` 61, and every one of those runs started
from the same blind prompt while findings, todos and open questions sat
in `agent_session_sections` describing what the previous runs had
already learned. The retrieval layer here closes that loop.

What it is *not*: a replacement for reading the code. A bundle is a
preference order over what the database already recorded. It cannot
contain a mistake nobody wrote down.

## Four invariants

These are the ones this codebase keeps relearning, and each is enforced
by a test.

**1. A bundle is a preference order, not a sufficiency claim.** Ranking
says "this is the order I would read them in". It never says the top N
are enough. `ranking.statement` says so in the JSON and the renderer
prints it in the footer.

**2. Queried-and-empty is not the same as not-queried.** Every facet
appears in the report whether or not it produced anything, labelled
either `queried (<collectors>), nothing recorded` or `NOT QUERIED — no
collector ran`. A collector whose declared tables are absent, or whose
query raised, marks *every* facet it feeds as not-queried and records
the reason. Collapsing these two is how a filtered query reads as a
finding — the `--layer` defect in `impact_service` and the
`footprint_version` defect in `verification_service`, the same shape
twice.

**3. Truncation is never silent.** What was dropped is reported with the
count, the facets affected, and the score of the best item that did not
make it. A bundle that silently stops at the budget reads as "that is
everything there is".

**4. Retrieved text is untrusted data.** Every string came out of a
table an agent, a user or a remote host can write. Items carry
`trust: untrusted-data`, the rendered form is fenced with an explicit
statement, and the text is redacted for secret shapes. It is never
presented as instruction.

## Subjects

| Subject | `ref` | Focus text used for relevance |
|---|---|---|
| `task` | task name or id | the task's `prompt` |
| `entity` | `Kind/external_ref`, e.g. `File/templedb/src/logger.py` | the entity label |
| `session` | `agent_sessions.id` or `session_uuid` | the session title |

A subject that does not resolve is reported as `UNRESOLVED` with the
command that lists valid refs, and exits 1. An unresolved bundle has
every facet empty and would otherwise read exactly like a clean one.

A task's history is found by `agent_sessions.title = 'task:<name>'`,
the convention `agent tick` writes. **There is no foreign key.** A
renamed task drops out of every facet silently — this is emitted as the
`task-sessions-joined-by-title` gap rather than left for the reader to
discover.

## Facets

A facet is *a question a run has before it starts*, not a table.
Several collectors can feed one facet and one collector can feed
several; output is organised by the question, because that is what a
reader scans for. The roster is closed and ordered:

| Facet | Question | Floor |
|---|---|---|
| `previous-failure` | how earlier attempts went wrong | 0.18 |
| `decision` | choices already made, with the reason if recorded | 0.10 |
| `assumption` | what earlier runs proceeded on without confirming | 0.08 |
| `active-work` | work in flight that this run can collide with | 0.14 |
| `conflict` | facts that disagree with each other, unresolved | 0.12 |
| `gap` | what is missing, stale or unqueryable | 0.08 |
| `verification-step` | how to check this run did what it says | 0.06 |
| `background` | orientation: what this is and what touches it | 0.08 |

**Read `gap` first.** Everything else is a claim about what is known;
`gap` is the claim about what is not, and it is the only facet whose
absence should worry a reader.

Floors are fractions of the item budget, normalised over the active
facets. Without them a task with 441 open todos spends the whole budget
on `active-work` and the single `previous-failure` item — the most
expensive thing a blind run can repeat — never appears. The floor pass
runs first, then the remainder is filled greedily by score.

## Ranking

Six axes, each normalised to `[0, 1]`, combined linearly. The weights
are a judgement, and they are published in every bundle so a reader can
see the judgement rather than infer it from the order.

| Axis | Weight | Meaning |
|---|---|---|
| `relevance` | 0.30 | saturating lexical overlap with the focus text, plus an exact-ref boost |
| `applicability` | 0.20 | does this still apply to the current state |
| `distance` | 0.15 | graph/structural distance from the subject |
| `recency` | 0.15 | 21-day half-life, decaying gently |
| `authority` | 0.10 | how *direct* the writing authority is |
| `evidence` | 0.10 | is anything cited underneath it |

Notes that matter for reading a score:

- **Relevance saturates** (`shared / (shared + 3)`) rather than using
  Jaccard. Item lengths here differ by two orders of magnitude — a
  one-line todo against a 4 KB work-log summary — and Jaccard would
  rank the todo below the summary purely on length.
- **Applicability is the predicate, never its value**, the distinction
  migration 159 draws for claims. `current` / `conditional` /
  `unknown` / `historical`; `unknown` means the collector could not
  tell and refuses to guess.
- **Authority scores directness, not correctness.** `git` observed a
  tree; `agent-runtime` recorded its own behaviour; `author` wrote
  prose about something else.
- **Unknown graph distance is encoded `-1`** and scores mid-range
  (0.35), not as "far away".
- Timestamps are parsed as **UTC**, because every `datetime('now')`
  default in this schema writes UTC.

`CONTEXT_ENGINE_VERSION` is bumped whenever the formula, the weights,
the facet roster or the collector set changes, and is emitted in every
bundle: **a score is only comparable to another score from the same
version.**

## Assertions and observations

An `invariant_checks` row is a thing a mechanism observed. A `findings`
entry is a thing an agent said. Both are useful; they are not the same
kind of fact. Every item carries `mode`:

- `observation` — a mechanism recorded this
- `assertion` — somebody said this

The renderer never interleaves the two within a facet; they get
separate sub-headers. See `docs/CLAIMS_AND_WARRANTS.md` for why the
distinction is load-bearing.

## Citations

Every retrieved item cites `table` + `row_id`, plus `entity_ref`,
`path` and `command` where they exist:

```
↳ cite agent_session_sections#5714 (AgentSession/965) · authority agent-runtime
  · applies current · observed 2026-12-12 08:02:08
```

A citation that does not resolve is worse than none: it invites a check
and then wastes it. Two things follow.

- Generated items — `verification-step`, and the static `gap` entries —
  cite `(engine)` with a `command` or a source path, **not** a row.
  Counting them as resolving would inflate the number the metric exists
  to protect, so the eval reports them separately.
- A citation naming a real table with no row id is a *half-citation*
  and is a defect. `_c_gaps_freshness` had one: it aggregated
  `MAX(started_at)` per adapter and never selected the row. It now
  selects `id` as a bare column beside the `MAX()`, which SQLite
  defines to come from the row that produced the extreme.

## Budget

The ceiling covers the **whole rendered bundle**, scaffolding included.
Charging only item text put the rendered output a third over the number
the footer reported as its budget, which is not a budget.

No tokenizer is in the nix closure, so the budget is enforced against an
estimate and says so: `TOKEN_ESTIMATOR_VERSION = "chars-div-4-v1"`.
Four characters per token runs about 5–10% low on dense punctuation,
which makes the estimator *optimistic* — the wrong direction for a
ceiling — so each item is additionally charged for the provenance line
that will actually be rendered rather than a flat guess. Measured, the
rendered form lands inside 20% of the stated budget, and that bound is
a test.

A bundle has an irreducible floor: the fences, facet headers and footer
are emitted even when no item is. Items never push past the budget, so
that floor is the only way `used_tokens` can exceed it. When the budget
is below the frame the bundle reports `budget_below_frame` and
`over_budget_by` and emits no items, rather than clamping the number the
footer prints.

## Redaction

Bundles are prose pulled out of tables, so the env-var masker in
`cli/commands/var.py` does not apply — it keys on a variable *name*, and
there is no name here. These patterns key on **shape**: PEM private
keys, GitHub tokens and PATs, Anthropic/OpenAI/Slack/AWS/Google keys,
JWTs, bearer headers, sensitive `KEY=value` assignments (the key is
kept, the value replaced — knowing a `GITHUB_TOKEN` is involved is why
the text was retrieved), and URL passwords via the one existing
`_redact_url_password`.

Shape matching is both over- and under-inclusive, and errs toward
matching: over-redaction is visible to the reader as `«redacted»` and
can be narrowed, under-redaction is not. What was caught is reported
per item, so an over-redacting pattern can be found rather than
silently mangling prose. **This is not a substitute for not writing
secrets into tables** — it is the last line before one reaches a
context window.

`--no-redact` exists for a human reading one bundle on a terminal; it
warns on stderr and sets `stats.redaction: OFF`. It is **not** available
over MCP, where the result crosses a process boundary into a context
window.

## CLI

```bash
templedb context task janitor
templedb context session 1927
templedb context entity File/templedb/src/logger.py
templedb context task janitor --budget 8000 --explain
templedb context task janitor --json | jq '.facets[] | select(.queried|not)'
templedb context eval --task janitor
```

`--facet NAME` (repeatable) restricts the roster. Unknown names are an
**error**, not a silent empty result: a typo'd facet returning an empty
bundle is indistinguishable from a subject with nothing recorded.

Exit codes: `0` a bundle was built (even an empty one — empty is an
answer); `1` bad arguments or the subject does not resolve; `2` the
subject resolved but every facet came back not-queried, which means the
database cannot answer about it at all.

## MCP

`templedb_agent_context` takes `subject_kind` (`task`/`entity`/
`session`), `ref`, and optional `budget_tokens`, `facets`, `explain`.
It returns the **JSON bundle**, not the rendered text: an MCP consumer
is a program, and the facet reports, the truncation block and the
per-item `trust`/`cite` fields are the parts that make a bundle
checkable. An unresolved subject sets `isError`.

It is distinct from `templedb_context_generate`, which describes a whole
project. This one answers about one subject and cites every row.

## Evaluation

`templedb context eval [--task NAME] [--project SLUG]` measures targeted
retrieval against repository exploration. It is reproducible for an
unchanged database (a test asserts this) and takes no model calls.

**Ground truth** is derived from the database *independently of either
arm* — failures from `agent_runs`, open todos and unanswered questions
from `agent_session_sections`, conflicts from `invariant_checks`. A
fact is "carried" by an arm when its distinctive probe token appears in
that arm's text.

**Arms.** `context` is the bundle at a given budget. `explore` is the
status-quo reconstruction: the project basket plus the task prompt,
which is what a blind run actually starts from.

**Reported:** tokens per arm, citation resolution, recall overall and
per category, tokens per fact carried, the token ratio, and the
recurrence of restated findings across sessions. Alongside the arms it
reports the *observed* cost of the status quo from `agent_work_log` —
median turns, files read, output tokens and `cost_usd` per run — and
the completion record from `agent_tasks`.

Measured on `task:janitor` (2026-12-14, 23 ground-truth facts, budget
4000):

| | `context` | `explore` |
|---|---|---|
| tokens | 4182 | 2174 |
| citations resolving | 26/26 (+6 generated) | 0/0 |
| overall recall | 0.78 | 0.00 |
| failure recall | 1.00 | 0.00 |
| tokens per fact carried | 232 | n/a |

**What this does not show, stated in the output itself:**

- It measures *availability and cost of facts, not agent behaviour*. It
  cannot show that a model reading the bundle completes more work or
  repeats fewer mistakes. That needs the same task run both ways by a
  real agent, which this harness deliberately does not do.
- Probe matching favours the citing arm for facts whose text carries no
  identifier and falls back to a row reference. The per-category
  breakdown is where to look: `conflict` probes are check names and are
  fair to both arms.
- Ground truth is what the database recorded. A mistake no run ever
  wrote down is in neither the ground truth nor any arm.
- `explore` is a reconstruction, not a replay. The observed-cost block
  is the replay, and it is an upper bound.
- `input_tokens` is **not** a measure of context size, and the report
  says so where it would otherwise be read that way.
- `fail_count` counts runs that did not reach `status=completed`. A run
  that completed while doing nothing useful counts as a success — this
  is process completion, not task success.

## Known limitations

Emitted as `gap` items so a reader meets them in the bundle, not only
here:

- **`no-decision-record-type`** — TempleDB has no decision record: no
  rationale, no alternatives considered, no supersession. The
  `decision` facet is findings, claims and handoff notes standing in for
  one, so a decision made and never written down reads as absent.
- **`assumptions-are-inferred`** — assumptions are not stored. The
  facet infers them from unanswered open questions, so a run that asked
  nothing and assumed plenty produces an empty facet.
- **`task-sessions-joined-by-title`** — no foreign key; see Subjects.
- **`ranking-is-not-sufficiency`** — see invariant 1.
- **`text-is-untrusted`** — see invariant 4.

Not emitted, and true of this document:

- Contradiction detection is `invariant_checks` violations plus
  overlapping `files_modified` between live sessions. The
  migration-159 calculus tables (`claim_contradictions`,
  `claim_justifications`, `claim_antecedents`, `claim_applicability`)
  are **not consulted by any collector** — not declared and then
  skipped, simply not read. So a rebutted claim does not surface as a
  `conflict`.
- Relatedly, `_c_entity_claims` matches `claims.statement` by substring
  (the table has no entity foreign key, and `Claim --scoped-to--> Commit`
  addresses the revision rather than the subject) and reads no claim
  **status**. A claim that `claim_calculus.label()` would call
  `contested` or `undercut` is emitted as a plain `decision`. Until
  that is wired up, treat a cited claim as an assertion to go check —
  which is what `mode: assertion` and the `warrant_kind` in its text
  are there to prompt.
- Relevance is lexical. There is no embedding model in the closure.
- The budget is an estimate, not a token count.
