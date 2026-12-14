# The projection layer: one writer for the entity graph

Companion to [`ENTITY_GRAPH_DESIGN.md`](ENTITY_GRAPH_DESIGN.md) (the
framing) and [`INGEST_ADAPTERS.md`](INGEST_ADAPTERS.md) (what each
adapter reads). This one is about the *write* boundary: the single
module every node and edge goes through, and the five contracts it owns.

Landed 2026-12-13, stage 8. `src/entity_projection.py`, 
`tests/unit/services/test_entity_projection.py`.

## Why it exists

`INGEST_ADAPTERS.md` names the two layers an adapter spans — observation
(read a foreign authority) and projection (write the graph). The
projection half was not a layer. It was three copies:

| implementation | change detection | scope source | authority on conflict | returns |
|---|---|---|---|---|
| `EntityCommands._upsert_entity` | yes (since 2026-10-31) | `_SYNC_SCOPES` | adopts the new one | `bool` inserted |
| `claims_service._upsert_entity` | **no** | per-call argument | never written | row id |
| `claims_service._link` (edges) | **no** | n/a | insert-only | `None` |

The copy was deliberate and its reasoning was explicitly recorded:

> Local mirror of `EntityCommands._upsert_entity`
> (src/cli/commands/entity.py) — a service importing a CLI class would
> be the wrong direction.

The diagnosis was right. The remedy was wrong: it duplicated the policy
instead of moving it below both. Three things followed.

1. **The two halves drifted on cost.** The CLI half stopped re-stamping
   `observed_at` on 2026-10-31 after measuring what it cost;
   `claims_service` kept doing it, because a copy does not receive
   fixes. `entities_sync_fleet_upd` fires on ANY update of a
   fleet-scoped row and upserts into `sync_entities`, a cr-sqlite table,
   so one no-op re-stamp costs four physical writes and ships a CRDT
   change to every peer.

2. **The scope tables agreed by comment, not by code.** `claims_service`
   passed `sync_scope='machine-local'` by hand for its two evidence
   kinds, annotated "Registered in `EntityCommands._SYNC_SCOPES` so
   `machine_local_kinds_never_fleet_scope` enforces it." A third
   evidence kind added to `_EVIDENCE_KINDS` without the hand-passed
   argument would have landed fleet-scoped and tripped that check.

3. **`machine_local_kinds_never_fleet_scope` enforced half of what it
   described.** `_MACHINE_LOCAL_ONLY_KINDS` was a hand-written
   five-element tuple against ten classified kinds, so `Session`,
   `Checkout`, `TestRun`, `InvariantCheck` and `MirrorLocation` were
   classified machine-local and then not checked — while the check's own
   docstring said it was a "guard against accidental reclassification
   during refactors."

## Layering

```
  LAYER 1 — observation        LAYER 2 — projection      LAYER 3 — presentation
  foreign authority            relational tables          CLI / GUI
        │                            │                         │
        │ git log, nix-store -q      │ SELECT … FROM            │ argparse, colours,
        │ .scip files, SSH probe     │   vcs_commits,           │ exit codes, tables
        ▼                            │   edit_intents, …        │
  relational tables                  ▼                         │
  (vcs_commits, edit_intents,   ┌──────────────────────┐        │
   test_runs, invariant_checks) │  entity_projection   │        │
        │                       │                      │        │
        └──────────────────────▶│  upsert_entity       │        │
                                │  upsert_relation     │        │
   src/services/claims_service  │  link                │        │
   ───────────────────────────▶ │  entity_id           │        │
   (asserts claims, mirrors     │  commit_ref          │        │
    them + their evidence)      │  SYNC_SCOPES         │        │
                                │  sync_scope_for      │        │
   src/cli/commands/entity.py   └──────────┬───────────┘        │
   ───────────────────────────▶            │                    │
   (~30 adapter call sites via             ▼                    │
    _upsert_entity/_upsert_relation   entities, relations       │
    forwards; doctor checks;               │                    │
    graph explore/trace/search)            └────────────────────┘
                                                  reads
```

Imports point one way only: `entity_projection` imports `db_utils` and
`logger` and nothing else. It never imports a command module, a service,
or argparse. `no_import_cycles` and `no_undefined_names` are green with
it in place.

## The five contracts

Stated here once; the module docstring restates them at the call site
and `tests/unit/services/test_entity_projection.py` makes each one
falsifiable.

### Identity

A node is `(kind, external_ref)`. An edge is `(from_entity_id, kind,
to_entity_id)`. `source_authority` does **not** participate:
`entities` is `UNIQUE(kind, external_ref)`, so two authorities naming the
same ref collide into one row rather than coexisting.

This is load-bearing and it is also the graph's sharpest edge. It is the
shape behind the only authority flip in the graph's history
(`Machine/zMothership2`, nix → templedb, 2026-10-07) and behind the
phantom-File incident of 2026-10-04, where `_ingest_mirrors` keyed File
as `slug:path` while `_ingest_git` keyed it as `slug/path` and 1,968
nodes were created for files that already existed under the other
spelling. **Ref encoding is still per-adapter and undeclared** — see
*Remaining debt*.

### Authority

`source_authority` names the chart a row was read out of. On insert it is
always written. On conflict the caller declares a policy:

- `ADOPT` — a later writer relabels the node. The ingest adapters'
  historical behaviour, and still the default for
  `EntityCommands._upsert_entity`. A File first seen by `git` and then
  described by `python` should read as python-authored.
- `PRESERVE` — the first writer's authority is final. For side-channel
  projectors that upsert a node another adapter owns: `claims_service`
  creates the `Commit` node `ingest git` owns, and asserting a claim
  must not relabel git's node as templedb's.

A **relation's** authority is insert-only under every policy. Several
adapters prune edges scoped by `source_authority` ("cannot touch
python-authored edges on shared entities"), so a late relabel would move
an edge out of its owner's prune scope and strand it forever.

### Observation vs derivation time

`observed_at` means **last-CHANGED, not last-seen**. A write that would
change nothing is not performed at all.

Derivation time is deliberately not recorded on the row. For almost
every adapter `ingest` is layer 2 — it projects TempleDB's own
relational tables rather than re-reading the authority — so the moment a
row was *derived* is the moment the ingest ran, and that belongs to the
`ingestion_runs` row, which is what `templedb summary` and `ingest
history` read. Keeping it off the entity is what makes a no-op
re-projection a true no-op.

Corollary worth stating plainly: **a fresh `observed_at` does not mean
the fact was re-checked against its authority, and a stale one does not
mean it was not.** `doctor entities` and `reconcile` are the only things
that interrogate an authority.

### Idempotency

Re-projecting an unchanged graph is a no-op at the storage layer, not
merely at the logical layer. Measured, not asserted — see *Regression
results*.

### Failure

| | unresolved endpoint | database error |
|---|---|---|
| `upsert_entity` / `upsert_relation` | raises (FK) | raises |
| `link` | drops the edge, `inserted=False` | raises |

The asymmetry is intentional. The adapters resolve their endpoints
first, so a `None` reaching `upsert_relation` is an adapter bug and the
FK is the right place to catch it. On the claims path an unresolved
endpoint is the *normal* case — a `Report` entity exists only if the
reports adapter has run — and must stay a silent drop, because claim
mirroring is a side channel that may never fail the work that produced
the evidence.

Neither swallows a database error. Callers that must not fail on a graph
write wrap the call themselves, as `_mirror_to_graph` does.

## Adding an adapter

The projection half is now mechanical; the thinking is all in the
observation half. Minimum viable adapter:

1. **Write the method** on `EntityCommands`, named `_ingest_<name>`,
   taking `args` and returning an exit code. Read the authority (layer 1)
   or the relational tables (layer 2) — `INGEST_ADAPTERS.md` is explicit
   about which you are doing, and getting it wrong is how a green
   `ingest history` comes to mean the wrong thing.

2. **Declare the ref encoding** for every kind you emit, and check it
   against what other adapters already use for that kind before you
   invent one. `File` is `<slug>/<path>`. `Commit` is
   `<slug>/<commit_hash>`, resolved through `vcs_branches` — use
   `entity_projection.commit_ref(commit_id)` rather than joining
   `vcs_commits.project_id`, which can disagree. There is no enforcement
   here yet; this step is the one that has actually gone wrong.

3. **Classify each new kind** in `entity_projection.SYNC_SCOPES`. Omitting
   it is not an error — it means `fleet`, which is the conservative
   reading — but it is a decision, so make it on purpose.
   `MACHINE_LOCAL_KINDS` and `doctor entities` derive from that one
   table, so classifying is enforcing.

4. **Project**, counting inserts:

   ```python
   added_e = added_r = 0
   for row in rows:
       if self._upsert_entity('Thing', f"{slug}/{row['key']}", 'my-authority',
                              label=row['title']):
           added_e += 1
       from_id = self._entity_id('Project', slug)
       to_id = self._entity_id('Thing', f"{slug}/{row['key']}")
       if from_id and to_id and self._upsert_relation(
               from_id, 'contains', to_id, 'my-authority'):
           added_r += 1
   self._last_counts = {'e': added_e, 'r': added_r, 'x': 0}
   ```

   The bool is *inserted*, not *written*: a relabel returns `False`, so
   `ingestion_runs.entities_added` counts what is new rather than what
   was touched. If you want "did this touch the disk", call
   `entity_projection.upsert_entity(...).changed` directly.

5. **Register it** in the `adapters` dict in `EntityCommands.ingest` and
   give it a version in `_ADAPTER_VERSIONS`. Bump the version whenever
   the emitted shape changes, so cross-machine drift is queryable.

6. **Say what you prune.** An adapter that emits edges must either never
   remove them or prune them scoped to its own `source_authority`. See
   the two-pass discipline in `_ingest_python` / `_ingest_scip`.

7. **Add a doctor check** that can actually fail, if the adapter claims
   a correspondence with its source. `_check_entity_counts_match_sources`
   is the pattern for dual-write pairs.

## Regression results

Suite: `nix develop` → `pytest -n 8` from the edit workspace.
**1,647 passed, 2 skipped, 1 xfailed, 0 failed** (40.7 s). Baseline
before this change was 1,613; the 34 new tests are
`tests/unit/services/test_entity_projection.py`.

The extraction was characterised before it was performed. A scratch
probe asserted nine behaviours of the pre-extraction code — six of the
CLI half, three of the claims copy — and all nine passed against it.
After the extraction, the six CLI behaviours still pass and exactly the
three claims-copy behaviours fail, which is the evidence that the
extraction closed those three divergences and changed nothing else:
no-op re-stamping of nodes, no-op re-stamping of edges, and the
hand-passed sync scope.

End-to-end, through the real CLI against a disposable copy of the
production database (`TEMPLEDB_DEV_MODE=1`, `TEMPLEDB_PATH` pointed at
the copy):

- `ingest git` on an already-projected graph: `+0 entities, +0 relations`.
- All 2,603 `EditIntent` nodes and their edges deleted, then
  `ingest intent`: `+2603 entities, +2109 relations` — exactly the
  pre-delete counts. Second run: `+0, +0`. The 1,697 `proposed` edges
  were restored by `ingest agent`, which owns them, not by
  `ingest intent`.
- Claim mirroring still live: each `doctor entities` run adds 45
  `InvariantCheck` nodes and 45 `rests-on` edges, 11,796 of 11,796
  `InvariantCheck` nodes machine-local — the shared table gives the same
  answer the hand-passed argument did.

The idempotency contract, measured A/B on two copies of the same
database, one running the old `claims_service` and one the new, over two
identical `doctor entities` runs:

| per identical run | nodes re-stamped with nothing changed | edges re-stamped |
|---|---|---|
| before | **46** (45 `Claim`, 1 `Commit`) | **45** (`scoped-to`) |
| after | **0** | **0** |

All 91 were fleet-scoped, so each fired `entities_sync_fleet_upd` /
`relations_sync_fleet_upd` and shipped a `sync_entities` CRDT change to
every peer. The ingest timer runs hourly and `doctor entities` is part of
it.

Doctor, under dev mode against the live database (read-only checks):
`machine_local_kinds_never_fleet_scope` **OK** with the widened kind
list, `no_import_cycles` **OK**, `no_undefined_names` **OK**,
`cli_help_is_populated` **OK**.

Widening `_MACHINE_LOCAL_ONLY_KINDS` from five kinds to all ten was
verified safe before it was done: 0 of the 151,186 entities in those ten
kinds carry `sync_scope='fleet'` today, so it enforces an invariant that
already holds rather than lighting a new red.

## Remaining debt

Named rather than fixed. Each is a thing this extraction *revealed* or
deliberately left alone.

1. **Ref encoding is still per-adapter and undeclared.** The projection
   layer takes `external_ref` as an opaque string. Nothing checks that
   two adapters spell the same object the same way, which is exactly how
   `_ingest_mirrors` created 1,968 phantom `File` nodes under
   `slug:path` while `ingest git` used `slug/path`. One declared encoder
   per kind — `ref_for('File', slug, path)` — is the fix, and it belongs
   in this module. It is not here because migrating the existing refs is
   a data change, not a refactor.

2. **2,709 isolated `MirrorLocation` nodes.** Collateral from the same
   incident: the `mirrored-at` edges are gone, the nodes are not, and no
   orphan rule covers the kind. `entity prune-orphans` has
   `_ORPHAN_SOURCES` per kind and `MirrorLocation` is absent from it.

3. **`EntityCommands` is still 8,800 lines.** This extraction took the
   projection primitives and the scope table. The observer adapters
   (`_ingest_*`, ~2,300 lines), the invariant checks (~4,000 lines
   across 54 `_check_*` methods), the claim assertion glue
   (`_claim_scope`, `_assert_invariant_claim`,
   `_undercut_invariant_claim`) and the query surface (`graph_explore`,
   `graph_trace`, `graph_paths`) are all still mixed with argparse and
   output formatting in one class. The checks are the natural next
   extraction — they are pure functions of the database returning a list
   of issue strings, and `_run_checks` is the only thing that knows about
   presentation.

4. **`_claim_scope` still resolves HEAD its own way.** Four incompatible
   HEAD definitions remain in the tree, two of them inside one claim
   pipeline. `claims_service.coverage` documents its own guess in place.
   Migration 158 fixed this for the test runner's *pin* only. See
   `EXECUTION_IDENTITY.md`.

5. **`attributes={}` is stored as NULL.** `json.dumps(attributes) if
   attributes else None` treats an empty dict as absent, so an adapter
   passing `{}` to mean "annotated, with nothing in it" gets the same
   row as one passing `None` to mean "clear the annotation".
   Characterised in the tests rather than endorsed. No adapter currently
   passes `{}`.

6. **`relations.sync_scope` is NULL on all 172,197 rows.** Nodes are
   classified; edges are not. An edge between two machine-local nodes is
   machine-local by construction and nothing derives that.

7. **`ast_build_service` has the defect migration 158 fixed for test
   runs** — it needs an `ast_snapshot_hash` and a verified pin rather
   than a resolved-after-the-fact HEAD.
