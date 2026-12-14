# Claims and warrants

**Phase 1 is implemented** (migration 116, `services/claims_service.py`,
`templedb claims`). Phase 2 — warrant *checking* — is designed below and
not built. Migration 116 needs a publish + nix rebuild before it applies;
until then every code path here no-ops silently.

**The reading layer is implemented too** (migration 159,
`services/claim_calculus.py`, `templedb claims status` / `claims explain`)
and is a separate document: [CLAIMS_CALCULUS.md](CLAIMS_CALCULUS.md). It
sits between phase 1 and phase 2 — it labels the *structure* of support
without re-evaluating any warrant — and it exists because phase 1's flat
evidence bag reports six genuinely different situations as one of three,
five of them in the reassuring direction. Everything below still holds;
the calculus adds the AND/OR layer, claim-to-claim support, a computed
applicability predicate, and rebutting defeat, and changes nothing about
how evidence is stored.

**A third axis exists as of migration 160**:
[INCREMENTAL_VERIFICATION.md](INCREMENTAL_VERIFICATION.md) records what a
doctor observation was taken *against*, content-addressed, so
`templedb claims stale` can answer "have the inputs this claim's
evidence rests on moved" — which is neither coverage (a revision
question) nor status (a support-structure question), and does not follow
from either. The same document explains why a reused verdict asserts no
claim: a cache hit is not an observation, and minting a claim from one
would be exactly the unearned scope this document exists to prevent.

## The problem

A TempleDB report says:

> I changed the template value from `foo` to `bar`. The Nix expression
> evaluates successfully.

Two things are stuck together in that sentence. The second is an
*observation* — an `ast_builds` row with `nix_buildable = 1`. The first
is a *conclusion* the reader is invited to draw: the agent's environment
works. The evidence doesn't support the conclusion. It supports
something much narrower: this generated expression is valid for these
inputs, on this host, at this revision.

The **claim** is what's asserted. The **warrant** is the rule connecting
evidence to claim. The **scope** is what the claim is about. Prose
collapses all three, and a reader has to re-derive the warrant by hand
every time.

## What already existed

More than you'd expect. Migration 089 built a generic proposition-shaped
substrate and reports are already nodes in it:

- `entities(kind, external_ref, source_authority, observed_at)` — 47
  rows of `kind='Report'`, plus `Commit`, `AstBuild`, `EditIntent`,
  `AgentSession`, `ToolCall`.
- `relations(from_entity_id, kind, to_entity_id, ...)` — including 67
  `Report --motivated--> Commit` edges.
- `observations_archive` — append-only entity history.

So the graph, the authority tracking, and the freshness telemetry were
all there. What was missing was a node type for a proposition, an edge
type for support, and a scope that couldn't be omitted.

## The spine is the commit, not the report

Reports are authored documents: episodic, human-paced, 47 of them total.
Claims are produced by *work*, which happens constantly. Anchoring
claims to reports would throttle claim creation to human writing speed
and lose exactly the claims most worth having — the ones from routine
runs nobody writes about.

So `claims.commit_id` is `NOT NULL` and `claims.report_ref` is a
nullable *attribution*. Reports, sessions and agents hang off the
revision, not the other way around.

## Phase 1: the two tables

`claims` — a proposition plus the scope it's about. `commit_id NOT NULL`
is the load-bearing constraint: a claim about "now" is unwritable.

`claim_evidence` — a join with a role. Evidence is never copied; it
stays in `ast_builds` / `test_runs` / `agent_work_log` and is referenced
by `(evidence_kind, evidence_ref)`, mirroring the `entities` convention
so heterogeneous ID types coexist. `role` is `supports` or `undercuts`,
so a claim can carry its own contrary evidence rather than the asserter
silently omitting it.

`evidence_hash` is captured at assertion time. It does nothing in phase
1; in phase 2 a mismatch means the evidence moved under the claim, and
the warrant must fail loudly rather than pass against different bytes
than the asserter saw.

Claim-to-claim edges need no new table — claims are mirrored as
`kind='Claim'` entities and reuse `relations`:

| Edge | Meaning |
|---|---|
| `Claim --scoped-to--> Commit` | the revision the claim is about (written in phase 1) |
| `Claim --rests-on--> AstBuild` | evidence that has an entity (written when one exists) |
| `Report --asserts--> Claim` | a report cites this claim (optional) |
| `Claim --depends-on--> Claim` | inherits the other's defeaters |
| `Claim --defeated-by--> TestRun` | concrete contrary observation |

The last row read `TestRun --defeats--> Claim` until the edge acquired a
writer. The implemented direction wins: every other claim edge
(`scoped-to`, `rests-on`) leaves the claim, so emitting this one inbound
would make a claim's defeaters the only thing `entity explore <Claim>`
could not show without walking backwards. Same relation, and one
convention is worth more than the arrow reading better in prose.

`depends-on` is what makes "this fixes the bug" tractable: the broad
claim depends on the narrow one ("test T passes at R"), and when the
narrow one loses coverage so does the broad one, transitively, without
anyone restating either.

That paragraph described something that did not exist until migration
159. `depends-on` had **zero writers and zero rows** — the transitive
half of the design was a sentence. Its authority is now
`claim_antecedents`, per *justification* rather than per claim (a
dependency belongs to one argument, not to the claim as a whole), and the
graph edge above is written from there as a mirror. A second edge kind,
`Claim --contradicts--> Claim`, is new in 159 and is the only claim edge
emitted in both directions, because the relation genuinely has no
preferred end. See [CLAIMS_CALCULUS.md](CLAIMS_CALCULUS.md).

## Why there is no `valid` flag

The temptation is a boolean that a sweep flips to false when things
change. That reintroduces the exact problem this design exists to solve:
it makes a true statement false because time passed.

"Config for host H builds at revision R" does not stop being true when
R+1 lands. It stops *covering HEAD*. Coverage is a relation between a
claim's scope and the question being asked right now, so it's computed
at read time (`claims_service.coverage`) and never stored. An old report
is then never "wrong" — it's a set of claims that still hold at their own
revisions and have stopped speaking about this one.

## Assertion is automatic, and that is the whole design

This is the part that decides whether any of the rest matters. If
asserting a claim is a step someone has to remember, you get a dozen
claims and then nothing, and the schema stores nothing.

So the code paths that already produce evidence assert their own claims:

| Path | Warrant | Condition |
|---|---|---|
| `test_runner.save_test_run` | `tests-all-passed` | `failed == 0 and total > 0` |
| `ast_build_service.build` | `build-exit-zero` | `nix_buildable == 1` |

Both only assert on success. A failing run stays in `test_runs` as
evidence; a claim is a proposition the system stands behind, so there's
no "the suite fails" claim to make. Both are best-effort and wrapped so
that a claims failure can never fail the work that produced the
evidence. Hand-authored claims are the exception, not the mechanism.

**Where the `commit_id` comes from matters more than this table
suggests.** Asserting automatically is only as good as the scope the
asserting path hands down, and both rows above were handing down
`ORDER BY commit_timestamp DESC LIMIT 1` — the newest commit in the
project, chosen without looking at what was actually executed.
`test_runner` no longer does: it captures the tree's content digest,
branch, session, host and environment *before* the suite and pins a
revision only when the bytes verify against one, recording the run
unpinned otherwise. See
[EXECUTION_IDENTITY.md](EXECUTION_IDENTITY.md). `ast_build_service`
still does, and that document says why its fix is a different fix.

A failing run also now *undercuts* a passing claim at the same revision,
via `undercut_claims_by_warrant` — keyed on `warrant_kind`, because the
runner's statement embeds the test count and so a red run's statement
never matched the green one's.

## Phase 2: warrant checking

A warrant kind names a predicate over `(claim, its evidence)`. Phase 1
records the name; phase 2 adds the registry and `warrant_checks`, an
append-only log of re-evaluations with outcome `holds` / `fails` /
`unverifiable`.

`unverifiable` is a first-class outcome, not an error. "The evidence row
was garbage-collected" and "the warrant holds" must never be the same
answer.

| `warrant_kind` | Predicate |
|---|---|
| `tests-all-passed` | a `TestRun` evidence row has `failed = 0` and `commit_id = claims.commit_id` — checkable now, via migration 115, and since migration 158 also that the run's `test_run_identity.resolution` is `matched-commit`, which is what makes the `commit_id` equality mean anything. The doctor check `test_claims_rest_on_verified_runs` already enforces both. |
| `build-exit-zero` | an `AstBuild` row has `nix_buildable = 1`, matching `host_name`, and `ast_snapshot_hash` equal to the AST state at `claims.commit_id` — **not yet checkable** |
| `file-content-is` | the blob for a path at `claims.commit_id` hashes to the value in `inputs_json` |
| `asserted` | no predicate, ever. An agent's say-so, recorded as such so it stays distinguishable from a checked claim. |

`build-exit-zero` is the one that closes the stale-generated-file
defeater, and it's blocked: `ast_builds.ast_snapshot_hash` is declared
and never populated (`migrations/079_ast_builds.sql:11`, "reserved; NULL
in phase 1"). Until that's fixed the checker can only return
`unverifiable`. Phase 1 records these claims anyway so the history
exists by the time the column is real.

## The read surface

`templedb claims list <slug>` — a coverage table, HEAD-covering first.
`templedb claims show <id>` — one claim's scope, warrant and evidence.

Deliberately a table rather than a graph visualization. Claim graphs are
shallow (a claim rests on one or two evidence rows) and wide (thousands
of claims), which is the shape node-link diagrams handle worst; the
result is a hairball. Edge browsing is already free via the entity
surfaces — claims are mirrored as `kind='Claim'` entities, so `/entities`
and `templedb entity` render them with no new display code.

The visual worth building later is a **per-claim timeline strip**:
revisions on the x-axis, colored by coverage and check outcome. That
makes "true at R, silent about R+1" legible at a glance, which is the
idea people otherwise fail to internalize.

If report integration is wanted, do it as a render-time join in
`gui_pages/reports.py` — a footer listing claims whose `report_ref`
matches. The report HTML never changes and the two systems stay
uncoupled.

## Remaining work

1. Publish + nix rebuild so migrations 115, 116 and 159 apply.
2. Populate `ast_builds.ast_snapshot_hash` — unblocks `build-exit-zero`,
   and is also what would give the build producer the execution identity
   the test producer now has. Two gaps, one cause; see
   [EXECUTION_IDENTITY.md](EXECUTION_IDENTITY.md).
3. Phase 2: `warrant_checks` + the checker registry + `templedb claims check`.
4. One HEAD resolver with an explicit `visibility=` argument, shared by
   `claims_service.coverage`, `test_runner.resolve_head_commit_id` and
   `EntityCommands._claim_scope`. Migration 158 removed the
   newest-timestamp guess from the test runner's *pin*; coverage and the
   doctor scope still each answer "what is HEAD" their own way.
5. A per-commit tree digest written on the commit path. Without it the
   `matched-commit` verdict is a consistency check against the recorded
   snapshot rather than an equality check against the commit's own tree —
   `vcs_file_states` is a delta table and the ancestry needed to fold it
   is fragmented.
6. Route-aware undercut writers. `undercut_claim` and
   `undercut_claims_by_warrant` attach a defeater to the claim rather
   than to the argument it attacks, because they predate justifications.
   The calculus lifts that shape to the claim level so the existing
   defeaters keep working, but which inference a failing run actually
   cuts is information the producer has and currently discards. See
   "Free-floating defeaters" in [CLAIMS_CALCULUS.md](CLAIMS_CALCULUS.md).
7. No backfill of claims from existing report prose. An extraction pass
   would manufacture scopes that were never observed, which is the
   failure mode this design exists to prevent. Old reports stay
   claim-free until someone asserts against them by hand.
