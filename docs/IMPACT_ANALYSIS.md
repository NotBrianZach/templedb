# Impact analysis

`templedb impact` answers "if I change this, what else is implicated?"
over the entity graph. Engine: `src/services/impact_service.py`.
Presentation: `src/cli/commands/impact.py`. Tests:
`tests/unit/services/test_impact_service.py`.

Companion to [`ENTITY_GRAPH_DESIGN.md`](ENTITY_GRAPH_DESIGN.md) (what the
graph is), [`INGEST_ADAPTERS.md`](INGEST_ADAPTERS.md) (what each adapter
actually reads — the source of most of the gap register below) and
[`CLAIMS_AND_WARRANTS.md`](CLAIMS_AND_WARRANTS.md) (the evidence layer).

`impact` is the forward-looking sibling of `provenance`: the same graph,
walked in the direction impact flows rather than the direction
provenance came from.

Its first programmatic consumer is `templedb verify`
([INCREMENTAL_VERIFICATION.md](INCREMENTAL_VERIFICATION.md)), and the
way it consumes it is worth noting here: the affected set is used **only
to add work**, never to skip any. Deciding not to re-check something is
grounded on a content digest of the check's declared inputs, not on
reachability, precisely because of the gap register below. An
incomplete walk that can only over-report is safe; one that licenses a
skip is not.

```bash
templedb impact templedb src/services/claims_service.py
templedb impact templedb src/logger.py --layer code --paths
templedb impact templedb --symbol assert_claim
templedb impact templedb --commit C5055841FADA958A --layer deploy
templedb impact templedb --entity Claim/2604 --layer evidence
templedb impact templedb --diff "$(templedb edit templedb | ...)"
templedb impact templedb src/db_utils.py --json | jq '.layers.code'
```

## Read this first: three things this command is not

**It is not a dependency closure.** The result is what the *graph* can
reach along edges whose direction has been declared as impact-carrying.
The graph is a projection of TempleDB's own tables for seven of nine
adapters, so a fresh result means "consistent with the tables", never
"consistent with git". Only `doctor entities` and `reconcile` ask an
authority anything.

**It is not a ranked risk score.** There is no number. Each result
carries a *certainty*, which describes how its edges were derived, and
a *path*, which lets you check the derivation yourself. A score would
compress exactly the information a reader needs in order to disagree.

**Its silence is not evidence of absence.** Three of the edges it walks
are measurably incomplete, two severely. Every run prints the gaps that
apply, with the measurement behind each one. `--measurements` prints the
numbers inline.

## Impact direction is a property of the relation, not a flag

A blast radius that walks edges outward is wrong per edge kind. Changing
`src/logger.py` implicates the files that **import** it (inbound) and
the symbols it **defines** (outbound), and reaches deployments through
three more hops in mixed directions. So each step is declared with the
direction impact flows along that relation kind, and the walker reads
the declaration. There is no `--direction`.

The full rule table lives in `RULES` in `impact_service.py`. Its shape:

| layer | step | direction | certainty |
|---|---|---|---|
| code | `File <-imports- File` | in | likely |
| code | `File -defines-> Symbol` | out | certain |
| code | `Symbol <-defines- File` | in | certain |
| code | `Symbol <-calls- Symbol` | in | possible |
| code | `Symbol <-uses- Symbol` | in | possible |
| code | `Symbol <-inherits- Symbol` | in | possible |
| history | `File <-contains- Commit` | in | likely |
| build | `Commit <-built-from- Generation` | in | likely |
| build | `Generation <-ran- Machine` | in | certain |
| deploy | `Commit <-from-commit- Deployment` | in | likely |
| deploy | `Deployment -targets-> Machine` | out | **unreliable** |
| evidence | `Commit <-scoped-to- Claim` | in | certain |
| evidence | `Claim -rests-on-> InvariantCheck` | out | certain |
| evidence | `Claim -defeated-by-> InvariantCheck` | out | certain |
| report | `Commit <-motivated- Report` | in | possible |
| agent | `Commit <-applied-to- EditIntent` | in | certain |
| agent | `EditIntent <-proposed- Session/AgentSession` | in | certain |
| agent | `Session -opened-> Checkout` | out | certain |

A rule fires only when the current node's kind matches its anchor, which
is also what bounds the walk. `ToolCall` has no rule, so the 91,475
`invoked` edges are unreachable from any impact query — the single
largest region of the graph is correctly outside the question.

`defines` is declared in **both** directions: outward to find what a
file declares, inward to get from an implicated symbol back to the file
you have to open. The walker never immediately walks back out along the
edge it arrived on, otherwise every `defines` hop would close a
two-node loop (this was the first version's behaviour, and 13 of 13
"cycles" on the first real query were that artefact).

## Certainty: a claim about the edge, not about the conclusion

Four values, strictly ordered, combined along a path by **minimum**:

```
certain > likely > possible > unreliable
```

- **certain** — read from the authority itself, or a foreign key inside
  the DB. `Machine -ran-> Generation` came off nix's generation list.
- **likely** — projected from a DB table with a known, measured
  shortfall. `contains` is complete for the rows it has and missing
  17.2% of the incidences it should have.
- **possible** — a heuristic match. `calls` matched by *name* with no
  type resolution; `motivated` matched from commit-message prose.
- **unreliable** — measured to be mostly absent or mostly wrong.
  `targets` fires on 1 deployment in 537.

Minimum, not product: a `certain` hop downstream of a `possible` one
does not repair it, and there is no calibrated base rate to multiply.
An unrecognised or missing certainty collapses to `unreliable` rather
than being skipped — a hop whose provenance cannot be named is not
evidence the chain is sound.

The invariant that makes the value checkable: **a node's certainty is
always the weakest hop of the path printed next to it.** `--paths`
prints that path, and a test asserts the equality over every node of a
mixed-layer walk.

One limitation, deliberate and pinned by a test: the walk is
breadth-first, so a node is reported with its **shortest** path, not its
**strongest**. Where two routes exist the shorter one usually has fewer
heuristic hops and so is also stronger, but that is a tendency, not a
guarantee. Finding the strongest path is a different algorithm (and
would want edge weights rather than a four-value order); this engine
does not attempt it.

## Layers

| layer | what it answers |
|---|---|
| `code` | static structure — imports, symbols, calls |
| `history` | which commits touched this |
| `build` | nix generations built from those commits |
| `deploy` | deployments carrying those commits |
| `evidence` | claims scoped to those commits, and their warrants |
| `report` | authored reports that motivated those commits |
| `agent` | edit intents and sessions behind those commits |

`--layer` restricts, and is repeatable. An unknown layer name is
**rejected** rather than filtering to nothing, because a typo'd filter
that returns zero rows is indistinguishable from a real empty result.
(`argparse` rejects it from the `choices` list, so the CLI exits 2
there; the engine's own `analyze()` raises `ValueError`, which is what
the `1` exit code covers for a caller that bypasses argparse.)

### A filter can make a layer unreachable, and that is reported

Restricting layers does not merely thin the result — it can close the
only route into a layer. Every layer below `code` is entered through a
`Commit`, and the single rule from a `File` to a `Commit` is `contains`,
which lives in `history`. So

```bash
templedb impact templedb src/services/claims_service.py --layer evidence
```

queries **nothing at all**. The first version of this command reported
that as

```
0 implicated node(s) … no truncation: every admissible edge
within depth 4 was followed
```

which is literally true and reads as *nothing is implicated* — the exact
failure the gap register exists to prevent, committed by the reporting
layer itself.

Reachability is therefore computed from `RULES` and the seed kinds
**before any query runs** (`layer_reachability()`, no database access),
and an unreachable layer is printed in its own section with the layers
that would have to be enabled:

```
── unreachable layers (1) ── not queried, not empty
  ∅ evidence
      every route into `evidence` from File passes through `history`
      → add --layer history
```

When the caller asked for the layer explicitly this also becomes a
recommendation, because the remedy is a flag rather than an
investigation. The no-truncation line is qualified whenever any layer
was unreachable, so "every admissible edge was followed" never stands
alone next to a layer that had no admissible edge.

`requires` is empty when no flag can help — a `Claim` seed reaches only
`evidence` however the filter is set, because no rule in any other layer
starts from `Claim` or from anything reachable from it. That is a fact
about the seed, and saying so is different from suggesting a remedy that
is not one.

Note what the `agent` layer is and is not. Reached through the graph it
means "intents that produced the implicated commits" — history, not
now. The question "is somebody editing this file *right now*" has no
graph answer at all (see `no-editintent-file-edge`) and is answered by
the agent bridge.

The `evidence` layer is wide by construction: `doctor entities` asserts
one claim per invariant at the head commit, so a recent commit carries
~55 `scoped-to` edges. That is why the per-node fan-out cap exists and
why its truncation is always reported.

## Truncation is reported, never implied

Three bounds, each reported separately when it bit:

- `--limit N` (default 12) caps fan-out **per node per relation**.
  Truncation is detected by asking for `N+1` rows and discarding the
  extra, so "exactly N edges exist" and "more than N exist" stay
  distinguishable; the exact hidden count is then fetched with a
  `COUNT(*)`. The `ORDER BY` is load-bearing: without it a capped read
  is whichever slice the planner chose, and two runs disagree.
- `--max-nodes N` (default 400) is a global budget. On exhaustion the
  result is explicitly "a prefix, not the closure".
- `--depth N` (default 4). Nodes sitting at the limit were never
  expanded, and the count of them is printed — "the graph ends here" and
  "we stopped looking" are different statements.

When nothing was cut the report says so, in those words. Earlier graph
commands in this repo learned this the hard way: `entity paths` reported
"no path" across an edge that existed, because a silent cap looked like
a complete answer.

## Cycles

Revisiting a node is not a cycle — a diamond revisits too. A cycle is an
edge back to an **ancestor on the current path**, and only those are
reported. Each node still appears exactly once in the results; the loop
is named separately so that a node reached "through a loop" reads as
structure rather than as an unexplained omission.

## Bridges: a gap compensated for, and labelled as such

Where a graph edge is measurably incomplete and the typed table it was
projected from is not, `impact` reads the table too — in its own
section, with its own source named, never merged into the graph results.
Merging would make the graph look more complete than it is, which is the
failure this whole design is organised against. `--no-bridges` turns
them off.

| bridge | reads | compensates for |
|---|---|---|
| `history` | `vcs_file_states` | `contains-loses-deletions` — and *counts* the difference as `commits_missing_from_graph` |
| `agent` | `edit_intents.file_path` | `no-editintent-file-edge` — the only answer to "who is editing this now" |
| `deploy` | `deployment_history` | `targets-is-mostly-absent` — prints `target_name` verbatim, marking whether it is a Machine |
| `reports` | `report_implementations` | `motivated-is-auto-detected` — prints per-link confidence |
| `textual` | `content_blobs.content_text` | `imports-module-level-only` — a substring search, labelled `possible` and Python-only |

The `history` bridge is the one worth understanding: it does not add
commits to the graph result. It lists what `vcs_file_states` knows and
marks each row `✗` when the graph has no `contains` edge for it. A
nonzero `commits_missing_from_graph` **is** the gap, quantified for your
path rather than in aggregate.

## The gap register

Measured 2026-12-14 against the live DB. Numbers drift; the shape is the
durable part. Each entry is re-checkable — the measuring query is quoted
in `GAPS` in `impact_service.py`, and a test asserts every registered
gap is complete and that every rule's `gap` key resolves.

### `imports-module-level-only` — code

The `imports` edge covers **module-level** imports only. TempleDB's own
code imports lazily inside function bodies as a convention, so "nothing
imports this file" is usually false.

> 98 of 391 templedb `.py` File entities are the target of any inbound
> `imports` edge (25%). Spot-check: `src/services/claims_service.py` has
> **0** inbound import edges while `src/cli/commands/claims.py` imports
> `coverage` and `ready` from it inside `ClaimsCommands.list`.

```sql
SELECT (SELECT COUNT(*) FROM entities
         WHERE kind='File' AND external_ref LIKE 'templedb/%.py') AS py_files,
       (SELECT COUNT(DISTINCT r.to_entity_id) FROM relations r
          JOIN entities e ON e.id = r.to_entity_id
         WHERE r.kind='imports' AND e.external_ref LIKE 'templedb/%.py')
         AS py_imported;
```

Mitigation: the `textual` bridge runs the substring search for you, or
`templedb search content '<module>'`. This gap is raised **whenever the
code layer found no `imports` hop at all** — absence is its symptom, so
it cannot wait to be attached to a result.

### `contains-loses-deletions` — history, and everything downstream

`Commit -contains-> File` cannot be written when the File entity does not
exist, which is normal for a path that was later deleted.

> 10,197 distinct `(commit_id, file_path)` incidences in
> `vcs_file_states` vs 8,405 `contains` edges = **17.2% absent**. Of
> 1,892 `deleted` incidences, 998 (53%) have no File entity to point at;
> of 4,818 `modified`, only 217 (4.5%).

```sql
SELECT v.change_type, COUNT(*) AS n,
       SUM(CASE WHEN e.id IS NULL THEN 1 ELSE 0 END) AS no_file_entity
  FROM (SELECT DISTINCT commit_id, file_path, change_type
          FROM vcs_file_states) v
  JOIN vcs_commits c ON c.id = v.commit_id
  JOIN projects p ON p.id = c.project_id
  LEFT JOIN entities e ON e.kind='File'
       AND e.external_ref = p.slug || '/' || v.file_path
 GROUP BY v.change_type;
```

Every layer below `history` inherits this, because they are all reached
through a Commit. Mitigation: the `history` bridge, which quantifies it
per path.

### `targets-is-mostly-absent` — deploy

> 537 Deployment entities, **1** `targets` edge.
> `deployment_history.target_name`: production 412, staging 90, default
> 27, dev 6, zMothership2 1, staging-frontend 1.

The adapter is not wrong — it can only emit the edge when `target_name`
happens to name a Machine, and it almost never does. "Not deployed
anywhere" is not a finding. Mitigation: the `deploy` bridge prints
`target_name` verbatim with a `?` when it resolves to no Machine.

### `symbol-edges-name-matched` — code

`calls`, `uses` and `inherits` are matched by name against the importing
file's import map, with no type resolution. Two same-named methods on
different classes are one node to this layer. All 25,116 such edges come
from the `python` (tree-sitter) adapter.

### `from-commit-project-blind` — deploy

`Deployment -from-commit-> Commit` resolves from
`deployment_history.commit_hash` by prefix without constraining the
project. 43 edges against 537 rows (only 44 carry a hash at all). No
collision has occurred; the risk is latent and unmonitored. `impact`'s
own `--commit` seed resolution *is* project-scoped, deliberately — see
`resolve_commit_seed`.

### `motivated-is-auto-detected` — report

91 `report_implementations` rows, 87 of them `auto-detected` from commit
message prose; 19 `motivated` edges, carrying no confidence. Mitigation:
the `reports` bridge prints the confidence per link.

### `no-editintent-file-edge` — agent

`ENTITY_GRAPH_DESIGN.md` describes EditIntent as the span
`Session <- EditIntent -> File`, but only the Session leg is projected.
There is **no** EditIntent↔File relation of any kind, so the graph
cannot answer "who is editing this file" at all. Mitigation: the agent
bridge. The graph half stays unanswerable until the File leg ships.

### `scip-is-stale` — code

The `scip` adapter last ran 2026-10-06 (22 runs, against ~1,340 for each
hourly adapter) and writes Symbol entities into the same
`UNIQUE(kind, external_ref)` namespace as `python` with no authority
discriminator. For a `.ts`/`.tsx`/`.js` path the code layer is reporting
October. Raised automatically for those extensions.

### `graph-is-a-projection` — all layers

`ingest` is layer 2 for seven of nine adapters. Always raised.

## Recommended checks

Each recommendation is tied to something the walk actually reached, so
the list shrinks to nothing on a small result rather than printing a
fixed liturgy. Current triggers:

| trigger | recommendation |
|---|---|
| any Symbol or code-layer File reached | `templedb test <slug> --snapshot` |
| a Machine reached | `templedb reconcile machine <name>` |
| deploy targets that resolve to no Machine | `templedb reconcile machine all` |
| a Claim reached | `templedb claims explain <id>` |
| an InvariantCheck that is not `ok` | `templedb doctor history --check <name>` |
| a proposed intent on a live session | `templedb vcs status <slug> --all` |
| `commits_missing_from_graph > 0` | `templedb ingest git` |
| zero `imports` hops but textual mentions | `templedb search content '<module>'` |
| a `.ts`/`.js` seed | `templedb ingest scip` |
| a seed absent from the graph | `templedb entity search <name>` |

## Cost

One indexed query per (node, applicable rule), plus one `COUNT(*)` per
read that actually hit the cap. The count is therefore bounded by
`node_budget × max_rules_per_kind × 2` and is **independent of graph
size** — which is what makes a 400-node default safe on a 172k-edge
graph. `tests/unit/services/test_impact_service.py::TestMeasuredCost`
asserts the bound, so a future batched-but-unbounded read fails the
suite.

Measured example, live DB (163,024 entities / 173,296 relations),
`templedb impact templedb src/logger.py --layer code`, a deliberately
bad case — `src/logger.py` has 118 inbound `imports` edges, the highest
in the project:

| | before the join-order fix | after |
|---|---|---|
| nodes reached | 266 | 266 |
| graph queries | 693 | 693 |
| walk | 8,021 ms (11.58 ms/query) | **47 ms (0.068 ms/query)** |
| bridges | 1.4 ms | 1.2 ms |

and for a typical file, `src/services/claims_service.py`, all layers:

| | before | after |
|---|---|---|
| nodes reached | 115 | 115 |
| graph queries | 184 | 184 |
| walk | 929 ms (5.05 ms/query) | **14 ms (0.076 ms/query)** |
| bridges | 17 ms | 12 ms |

Identical node counts and identical query counts — this was a plan
change, not a semantic one.

**Read the per-query number, not the total**, and get an `EXPLAIN`
before you explain it. The first version of this document asserted that
~12 ms for a two-index lookup was WAL contention on a busy database with
17 active sessions and an hourly ingest, and told the reader to
benchmark against a quiet copy. That was wrong, and the check was cheap:
a quiet `backup()` copy of the same database measured **10.463
ms/query** against the live DB's **11.575** — contention accounted for
about a tenth of a cost that was almost entirely query plan.

What it actually was: `ORDER BY e.kind, e.external_ref` lets SQLite
satisfy the sort for free by driving the query from
`sqlite_autoindex_entities_1 (kind, external_ref)` — walking *every
entity of the peer kind* in ref order and probing `relations` per row.
For `Symbol` that is 23,297 rows scanned to return one.

```
plain JOIN                       CROSS JOIN
  SEARCH e USING INDEX             SEARCH r USING INDEX idx_relations_to
    sqlite_autoindex_entities_1      (to_entity_id=? AND kind=?)
    (kind=?)                       SEARCH e USING INTEGER PRIMARY KEY
  SEARCH r USING COVERING INDEX      (rowid=?)
    … (from_entity_id=? …)         USE TEMP B-TREE FOR ORDER BY
```

`CROSS JOIN` is SQLite's documented barrier against join reordering, so
`relations` stays the outer loop and the temp B-tree sorts the handful
of rows the relation really has. Per-hop, 50 iterations on the quiet
copy: `Symbol <-calls- Symbol` 11.743 ms → 0.064 ms (**183×**),
`File <-imports- File` 1.04 ms → 0.234 ms.

`TestMeasuredCost::test_the_hop_query_drives_from_relations_not_entities`
pins this as a *plan* rather than a duration — it reads
`EXPLAIN QUERY PLAN` for every hop query the walk issues and fails if
`relations` stops being the driver or `entities` is reached by anything
but rowid. A wall-clock threshold over a seven-row fixture would be
noise; the plan is what regresses if someone tidies the `CROSS JOIN`
back to a `JOIN`.

The `textual` bridge is the one genuinely expensive read — a `LIKE` over
every current blob in the project, with no index. It is timed in
`bridge_ms` rather than in the walk for exactly that reason, and
`--no-bridges` removes it.

## Seed forms, and what is not supported

| form | notes |
|---|---|
| `<path>` | the common case. `./` prefix tolerated |
| `--symbol` | full `<slug>:<file>:<name>` ref, or a bare name. A bare name that matches several symbols reports the ambiguity and analyses the first — it does not pick silently |
| `--commit` | hash or prefix, **project-scoped** |
| `--entity Kind/ref` | any kind, for `Claim`, `Deployment`, `Machine`, … |
| `--diff WORKSPACE` | every tracked path whose bytes differ from the DB snapshot, deletions included. Hashes on disk against `file_contents.content_hash` |

Known gaps in the seed surface, all deliberate for now:

- **A diff seeds many files and the bridges only run for the first.**
  The graph walk is seeded from every changed path (and dedupes
  correctly across them), but `history`/`agent`/`textual` are per-path
  reads and only the first File seed gets them. Running them per path
  would multiply the expensive textual read by the size of the diff.
- **No line-range seeding.** `Symbol` nodes carry a line in their label
  but no range, so "impact of lines 40–80" cannot be answered. It would
  need the symbol extractor to emit end lines.
- **No `--diff <commit>..<commit>`.** The diff form compares a workspace
  against the DB snapshot, not two revisions. `--commit` covers the
  revision question from the other side.
- **No cross-project traversal.** Every seed resolver is slug-scoped.
  The graph contains cross-project edges in principle; no rule follows
  one, because no measured case exists to validate it against.
- **Claim status is not computed.** The evidence layer reports which
  claims are scoped to an implicated commit; whether each one *stands*
  is `templedb claims explain`, recommended rather than inlined. Folding
  `claim_calculus.label()` in would be the obvious next step and would
  make the evidence layer answer "what did this change invalidate".

## Exit codes

| code | meaning |
|---|---|
| 0 | analysis ran |
| 1 | bad arguments the command checks itself — unknown project, no seed form |
| 2 | no seed exists in the graph. Reported with a note and a search recommendation, not crashed: "this path is not in the graph" is itself the answer. Also argparse's own code for a rejected `--layer` |

Note that `2` is overloaded: argparse exits 2 for any malformed
invocation before `impact()` is entered, so a rejected `--layer`
and an absent seed share a code. Distinguish them by the output —
an absent seed prints a full report with a `○` seed marker.
