# Incremental verification

`templedb verify` runs the doctor invariants a change can actually have
moved, and argues for every check it does not run. Engine:
`src/services/verification_service.py`. Presentation:
`src/cli/commands/verify.py`. Storage: `migrations/160_verification_inputs.sql`.
Tests: `tests/unit/services/test_verification_service.py`.

Companion to [`IMPACT_ANALYSIS.md`](IMPACT_ANALYSIS.md) (where the
affected set comes from), [`CLAIMS_AND_WARRANTS.md`](CLAIMS_AND_WARRANTS.md)
(what an observation entitles the system to say) and
[`EXECUTION_IDENTITY.md`](EXECUTION_IDENTITY.md) (the same idea applied
to test runs: pin a verdict to what was actually executed, or do not pin
it).

```bash
templedb verify --plan                        # decide, execute nothing
templedb verify --plan --explain              # …and show every digest
templedb verify --affected src/logger.py      # seed from a change
templedb verify --diff "$(templedb edit templedb)" --plan
templedb verify --check no_undefined_names --explain
templedb claims stale templedb                # which claims rest on moved inputs
templedb verify --plan --json | jq '.decisions[] | select(.action=="run").reason'
```

## Read this first: three things this is not

**It is not a cache keyed on time.** `ran_at` is a clock reading, not a
statement about state. A verdict from three minutes ago is already void
if a migration landed; a verdict from three weeks ago is exactly current
if nothing the check reads has moved. Every decision here is made on
content.

**It is not a replacement for `doctor entities`.** Doctor is the
unconditional full pass and stays the thing cron runs. `verify` is the
surface that has to *argue* for each check it skips, and it skips
nothing it cannot argue for. When the two disagree the bug is here.

**`--affected` does not license a skip.** It decides what the run is
*about*. The thing that licenses carrying a verdict forward is the
content digest, which does not consult impact at all. This is not
caution for its own sake — `IMPACT_ANALYSIS.md` measures three of
impact's edge kinds as incomplete, two severely, and a skip grounded on
an incomplete reachability walk is a silent false negative.

## The two gates

```
         ┌─ attention gate ─┐        ┌─ content gate ─┐
seed ──► │  impact walk     │        │ input digest   │
         │  → affected set  │        │ env digest     │ ──► reuse / run
         │  → implicated?   │        │ code digest    │
         └──────────────────┘        │ age, prior ok  │
                  │                  └────────────────┘
                  └── can only ADD work (graph_lag) ──┘
```

A check is reused **only** when every content-gate condition holds.
The attention gate can force extra work (see `graph_lag` below) and can
never remove any. The asymmetry is the correctness argument: impact's
incompleteness costs nothing, because a check impact failed to implicate
is still protected by its digest.

When the two disagree — a check outside the affected set whose inputs
moved anyway — `verify` prints the disagreement rather than resolving it:

```
   inputs-changed — the inputs moved
    ▶ no_undefined_names
        moved: templedb-python-bytes
        ↳ NOT implicated by the affected set: either the impact walk
          missed an edge or something else changed this state concurrently
```

Both readings are worth seeing, and the command is not in a position to
tell them apart.

## What makes a check supported

Three conditions, all required:

1. **Its inputs are exactly enumerable.** Every byte and row the verdict
   depends on is named by a component. Under-declaring is the only
   failure mode that produces a wrong `ok`, so each footprint carries an
   `exactness` note arguing the case against the check's own source —
   prose on purpose, because it is a claim a reader has to be able to
   disagree with and a boolean would hide it.
2. **The digest is strictly cheaper than the check.** Otherwise this is
   a slower way to get the same answer.
3. **The verdict is a pure function of those inputs plus the declared
   environment.** No clock, no filesystem, no process table, no network.

Six of 55 checks qualify. That number is the honest result of the
analysis, not a starting point someone failed to grow:

| check | components | cost | why it qualifies |
|---|---|---|---|
| `no_undefined_names` | content hash of templedb's active `%.py` + interpreter | **794 ms** mean | the whole check is `symtable` over a path→text map |
| `nix_path_references_are_tracked` | `%.nix` content hashes + the full active path roster | 17 ms | regex over bodies, resolved against the roster |
| `no_import_cycles` | the `File→imports→File` edge set | 9 ms | pure DFS over the check's own query |
| `views_are_runnable` | `sqlite_master` tables + views | ~3 ms | `EXPLAIN` resolves names and reads no rows |
| `report_impls_reference_valid_reports` | the check's own LEFT JOIN, unfiltered | 8 ms | small, exactly projectable |
| `report_impls_reference_valid_commits` | ditto | 6 ms | ditto |

### Components, and why content is split from roster

| kind | digests | moves when |
|---|---|---|
| `content` | `(slug, path, content_hash)` | bytes change |
| `roster` | `(slug, path)` | a path is added, removed or deactivated |
| `rows` | an exact projection of the rows the check reads | any of those rows change |
| `schema` | `sqlite_master` | a migration lands |
| `env` | interpreter, host | the environment moves |

The `content`/`roster` split is observable and load-bearing. Editing
`README.md` moves no roster digest and no `%.py` or `%.nix` content
digest, so every supported check reuses. *Adding* `README.md` moves the
roster, so `nix_path_references_are_tracked` recomputes — correctly,
because the new path can satisfy a `./reference` that was dangling. One
command distinguishes the two cases, which a mtime or a row count could
not.

A `content` component hashes `content_blobs.hash_sha256`, the address
TempleDB already maintains. It is a digest of digests and reads no blob
text at all, which is why 398 files cost 4 ms.

### The code digest

A verdict is a function of the predicate as well as of the data, so
`inspect.getsource` of the check and every helper it declares is hashed
too. Editing `_check_no_undefined_names` invalidates every verdict it
produced, automatically rather than by anyone remembering. This closes
the gap that made the first version of this design unsafe: a cache keyed
only on data silently survives a change to what the data is being asked.

`footprint_version` covers the remaining case — a change to the
*declaration* that the source hash cannot see, such as adding a
component. Rows written under an older version stop matching.

### The age ceiling is an admission, not a semantic

`DEFAULT_MAX_AGE_SECONDS` is 7 days. If a footprint is exact then an
unmoved digest means the verdict still holds however old it is, so this
expiry is not required by the semantics. It is there because a footprint
can be *wrong*: an under-declared input makes the digest blind, and a
ceiling bounds how long such a blind spot can go unnoticed. It is
deliberately named for what it is.

## Decisions

Every check lands on exactly one decision with exactly one reason.
Precedence is most-structural-first, so a reader seeing
`unsupported-footprint` does not also have to wonder whether the inputs
moved — the question does not arise.

| reason | action | meaning |
|---|---|---|
| `unsupported-footprint` | run | no declared footprint; nothing to compare |
| `footprint-version-changed` | run | the declaration changed meaning |
| `component-undecidable` | run | a cost ceiling was exceeded or a query failed |
| `code-changed` | run | the predicate's own source moved |
| `environment-changed` | run | interpreter or host moved |
| `no-prior-observation` | run | nothing has ever been observed against these inputs |
| `inputs-changed` | run | a named component moved |
| `prior-not-ok` | run | the matching observation was `violated`/`error` |
| `observation-expired` | run | past the age ceiling |
| `implicated-and-lagging` | run | affected, and reads a projection that lags |
| `explicitly-selected` | run | `--check NAME --force` |
| `inputs-unchanged` | **reuse** | the only reason that ever skips anything |

Five of these are the conservative triggers the design has to get right:

- **Unknown dependencies** → `unsupported-footprint`. The planner's
  default is to compute, so a check nobody has classified runs. Failing
  to classify costs time, never correctness.
- **Changed environments** → `environment-changed`, via a separate
  digest over the interpreter and host rather than a component of the
  input digest, so `--explain` can name which one moved.
- **Nondeterminism** → never admitted to the supported class at all.
  Every `reads-host` and `reads-clock` entry in `UNSUPPORTED` is a check
  whose second call can legitimately disagree with its first, and a
  cache over such a check is a category error rather than a stale value.
- **Expired observations** → `observation-expired`.
- **A red prior verdict** → `prior-not-ok`. Carrying a `violated`
  forward would be defensible (the inputs are unmoved, so it is still
  true), but it is useless: the point of asking again is to learn
  whether it was fixed.

### `graph_lag`: the one place attention forces work

`no_import_cycles` reads the entity graph, which is a projection
refreshed by the hourly `python` and `scip` adapters. Edit an import and
the digest does not move until `ingest` runs — the digest is honest
about the graph and the graph is behind the file. So when an affected
path matches that check's globs it recomputes anyway, labelled
`implicated-and-lagging`. This is the only case where `--affected`
causes work the content gate would not, and it exists because the
content gate's subject (the projection) is not the authority the user
just changed.

## Reuse does not fabricate an observation

A reused decision writes a `verification_inputs` row with
`execution='reused'` and **nothing else**: no `invariant_checks` row, no
claim, no reconciliation episode. `invariant_check_id` is NULL on such a
row by construction, and the reported verdict carries the *original*
run's `ran_at` and row id.

This is the hinge the whole design turns on. `doctor entities` asserts
`invariant <name> holds` at the head commit on every `ok`, and those
claims are what other readers act on. A verifier that minted a fresh
claim out of a cache hit would be asserting a proposition nobody
observed at a revision nobody checked — precisely the unearned scope
`CLAIMS_AND_WARRANTS.md` exists to prevent, and the same defect migration
158 removed from the test runner's pin.

So reuse produces a *report*, not evidence. The bridge back to the claims
layer is `claims stale`.

A check that `verify` *does* compute goes through
`EntityCommands._record_check_result` — the same seam `doctor entities`
uses, extracted rather than copied — so a verdict reached here is
indistinguishable from one reached there: same `invariant_checks` row,
same claim, same reconciliation. That is a correctness requirement. If
`verify` recorded results its own way, the comparison below would be
comparing two different systems.

## `claims stale`: the content axis

`claims list` asks "does this claim still cover HEAD" — about revisions.
`claims stale` asks "are the inputs its evidence was observed against
still the inputs that are there" — about content. **Neither implies the
other**, in both directions:

- A claim covers HEAD and is input-stale whenever a `file set` lands
  without a commit, which on this project is most of the time.
- A claim is input-current while covering nothing, two commits later, if
  neither commit touched what the check reads.

Five verdicts, and `unknown` is first-class:

| verdict | meaning |
|---|---|
| `stale` | the inputs moved; the claim has not been re-observed since |
| `current` | every declared input is byte-identical to what the supporting observation saw |
| `unknown` | no input digest was recorded, or the check has no footprint, or a component is undecidable now. **Not** the same as current |
| `defeated` | undercutting evidence is already attached; inputs are not the live question |
| `out-of-scope` | not a `doctor-invariant` claim |

Measured on a disposable copy of the live database, after one `verify`
run over the supported class: `stale=1, current=5, unknown=114`. The
unknown majority is the correct answer and the useful one — every claim
`doctor entities` ever asserted is unknown, because doctor records no
input digest. A surface that reported those as `current` would be
reassuring and wrong.

## Correctness: measured against full verification

The property that matters is that incremental and full verification
agree. Three checks pin it:

1. `test_incremental_agrees_with_full_on_every_supported_check` runs
   each supported check directly, then through `verify`, and asserts the
   status and issue count are identical.
2. `test_a_reused_verdict_equals_a_recomputed_one` computes, mutates
   nothing, forces a recomputation with `--force`, and asserts the two
   verdicts match — i.e. that reuse would not have lied.
3. `test_every_mutation_to_a_declared_input_is_detected` mutates one
   input per component (a blob, a path's status, an import edge, a view,
   an impl row) and asserts the corresponding check leaves the reuse set
   — the under-declaration test, run per component rather than per
   check.

And measured end to end on a copy of the live database: `templedb
doctor entities` (all 55) and `templedb verify` (all 55, six of them
reused) produce **identical verdicts for all 55 checks** — same status,
same order, zero disagreements. The comparison is worth re-running
after any footprint change:

```bash
templedb doctor entities > /tmp/d.txt
templedb verify          > /tmp/v.txt
# then compare the per-check glyphs; 55 of 55 agreed on 2026-12-14
```

## Cost, honestly

Measured on a copy of the live database (163k entities, 2,688 active
files, 230 tables and views), templedb's own project:

| | ms |
|---|---|
| digesting all six supported footprints | **24–28** |
| running all six | 911 |
| of which `no_undefined_names` | 889 |
| impact walk for one path seed, code+history, no bridges | 3–6 |
| planning all 55 checks (digest + roster + history) | 28–84 |
| full roster, from recorded history | ~6,000–12,400 |

Whole-command wall clock on the same copy, same machine, back to back:

| command | wall |
|---|---|
| `templedb doctor entities` (55 checks) | **6,720 ms** |
| `templedb verify` (55 checks, 6 reused) | **5,053 ms** |

A 1,667 ms (24.8%) saving on a full pass, from six checks out of 55 —
because one of those six is `no_undefined_names`. The internal
accounting agrees: `avoided by reuse 800 ms, spent deciding 72 ms, net
+728 ms`, with the remainder of the wall-clock difference being the 49
claims doctor asserts that `verify` does not have to re-assert for a
reused check.

So the arithmetic:

- **Where it pays**: a clean reuse of the supported class avoids ~800 ms
  for ~70 ms of deciding. Net **+734 ms** per run, measured.
- **Where it does not**: if `no_undefined_names` recomputes, the other
  five save ~18 ms against ~70 ms of deciding — a net **loss of ~55 ms**.
  `verify` prints that as a loss rather than hiding it.
- **Where it cannot**: the roster's real cost is
  `blob_orphans_within_budget` (6.2 s) and
  `no_new_unmaintained_columns` (2.7 s), 73% of a full pass between
  them, and both are `digest-costlier` by construction — their input *is*
  the whole database, so no digest over it can be cheaper than the scan.

The honest summary: **incremental verification is worth it for one check
in this roster, and the explanation is worth more than the
milliseconds.** `--explain` answers "what would a change to this file
force me to re-check", which nothing else in the system answers at all.
The cost footer says `net: -55 ms (a net LOSS …)` when that is what
happened, because a performance feature that only reports its wins is
not measuring anything.

## Unsupported cases, named

All 49 remaining checks are classified in `UNSUPPORTED`, with a reason
code and a one-line gloss each, so "unsupported" is a judgement on the
record rather than an absence. Codes:

| code | count | meaning |
|---|---|---|
| `reads-host` | 15 | filesystem, process table, systemd, nix store or network. Genuinely nondeterministic between two calls a second apart |
| `digest-costlier` | 12 | the input is a whole large table, or every table |
| `reads-clock` | 8 | the verdict is a function of elapsed time: a budget, a recency window, an expiry |
| `derived-wide` | 12 | input spans several loosely-coupled tables whose exact projection has not been established. Supportable in principle |
| `reads-code` | 2 | reads the running interpreter's own module tree, which in dev mode is a workspace rather than DB content |

`derived-wide` is the honest growth path: those twelve are not
*impossible*, only unestablished, and claiming a footprint before
reading the check carefully is how a wrong `ok` gets shipped.
`reads-clock` and `reads-host` will never move — a cache over a check
whose input is "now" is a category error, not a stale value.

## Known limitations

1. **The claim→check link is parsed from prose.** `claims stale`
   recovers the check name by splitting `invariant <name> holds`,
   because that string is the only thing `_assert_invariant_claim`
   leaves behind. A `check_name` column on `claims` is the right fix and
   is a schema change, so it is named here rather than smuggled in.
2. **Content digests address text blobs only.** The components filter
   `content_text IS NOT NULL`, mirroring the checks' own queries. A
   binary-only blob is invisible to both, so the digest agrees with the
   check — but a check that *did* read binary content could not use
   these components as written.
3. **`verify` computes no claims for reused checks, by design, and
   therefore cannot make a stale claim current without recomputing.**
   That is the intended shape, but it means a long reuse streak leaves
   the claims table saying less than the verifier knows.
4. **One digest per component, not per row.** `--explain` can name which
   *component* moved, never which file inside it. Per-row attribution
   would need the component to store its full row digest set rather than
   a fold over it; the storage is linear in the input and was not worth
   it for a first version.
5. **No cross-project scoping.** `verify` takes a project slug for
   consistency with the rest of the CLI, but the invariants describe
   templedb's own database and the footprints are written that way.
   Passing another slug validates the slug and then verifies the same
   things.
6. **`--affected` runs one impact walk per seed path.** A large
   `--diff` is linear in the number of changed paths. Layers are
   restricted to `code`+`history` and bridges are off, so each walk is
   3–6 ms, but a 200-file diff is a second of walking before any check
   runs.
7. **The age ceiling is global per footprint, not per component.** A
   footprint whose cheap components are exact and whose expensive one is
   approximate cannot express "re-check the approximate part sooner".
8. **Reuse chains are flat by construction but unbounded in time.**
   `last_matching_observation` only matches `execution='computed'` rows,
   so a reuse never grounds on another reuse; but an unmoved digest can
   be reused indefinitely until the age ceiling, and the ceiling is the
   only bound.
9. **Migration 160 is inert until an operator applies it.** Until then
   `ready()` is false, nothing is reusable, every check computes, and
   `verify` says so in its header. That is the correct degradation and it
   is also the state the live database is in as this is written.
