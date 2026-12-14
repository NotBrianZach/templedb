# The claim calculus

**Implemented**: migration 159, `src/services/claim_calculus.py`,
`templedb claims status` / `claims explain`, tests in
`tests/unit/services/test_claim_calculus.py`. Migration 159 needs a
publish + nix rebuild before it applies; until then `claim_calculus.ready()`
is False and every read returns `{}` rather than a confident empty answer.

Phase 1 is [CLAIMS_AND_WARRANTS.md](CLAIMS_AND_WARRANTS.md) — a claim, a
scope, a warrant *name*, and a flat bag of evidence. This document is the
reading layer: given those rows, what does the system actually still
assert, and how would a reader check the answer?

## The problem phase 1 leaves

`templedb claims list` has three states — covers HEAD, older revision,
defeated — and reports at least six different situations as one of them.
The six, in the order they bite:

| | | Phase 1 reports it as |
|---|---|---|
| **historical truth** | true at its own revision, silent about the current one | "older revision" — correct, and the only one it gets right |
| **inapplicability** | the question has stopped arising (host decommissioned, path deleted) | covers HEAD, or older — never distinguished |
| **defeated support** | the route from evidence to claim was cut, usually because a claim it *depends on* was defeated | covers HEAD. `depends-on` had zero writers |
| **direct contradiction** | another claim asserts the negation, and both are supported | covers HEAD. No representation at all |
| **conflicting evidence** | supporting and undercutting observations coexist, neither dominating | DEFEATED, which overstates it |
| **unknown** | no resolvable evidence; the row was swept; the support is circular | covers HEAD, which is the worst of the six |

Five of six are wrong in the reassuring direction. The structural cause
is in the schema, not the display: `claim_evidence` is a **flat bag per
claim**, and a bag cannot distinguish

```
C because (e1 AND c2)        one route, two parts
C because (e1) OR (c2)       two independent routes
```

Undercut `e1` and `C` falls in the first reading and stands in the
second. That difference *is* defeasible support, so with one bag per
claim there is no honest answer to give.

## Formal semantics

### Objects

A **claim** `c` is a proposition with an immutable scope
`σ(c) = ⟨project, commit, host, inputs⟩`. Scope never changes; this is
what makes "true at R" a permanent fact.

A **justification** (route) `j ∈ J(c)` is
`⟨warrant, S(j), U(j), A(j), ι(j)⟩`:

- `S(j)` — supporting evidence refs
- `U(j)` — undercutting evidence refs
- `A(j)` — antecedent claims
- `ι(j) ∈ {unassessed, independent, shared-cause}` — the asserter's
  judgement about whether this route shares a cause with the others.
  A judgement, recorded as one, because it is not derivable from the rows.

An **applicability predicate** `π(c)` evaluates against the *current*
world to `{⊤, ⊥, ?}`. Three-valued: `?` means no one can tell, and it
is not an error.

A **contradiction** `c ⊗ c'` is a declared, symmetric relation. Declared,
never inferred from statement text — inferring it would manufacture
conflicts nobody observed, which is the failure mode
CLAIMS_AND_WARRANTS.md's "no backfill from report prose" clause exists
to prevent.

### The strength lattice

Route verdicts are totally ordered by how strong a case the route makes:

```
inapplicable  <  undercut  <  unverifiable  <  contested  <  holds
     0              1              2              3           4
```

Conjunction is `min`, disjunction is `max`. One order serves both, which
is what makes it an order rather than two ad-hoc tables. Two readings
look surprising and both are intended:

- **AND**: `min(undercut, unverifiable) = undercut`. A route with one cut
  part and one unknown part is cut. The cut is what was *observed*; the
  unknown is the absence of an observation, and a positive observation
  outranks an absence.
- **OR**: `max(unverifiable, undercut) = unverifiable`. A claim with one
  unknown route and one cut route is **unknown**, not undercut. Only one
  of its routes suffered the defeat and the other might yet hold;
  reporting `undercut` asserts a defeat the claim as a whole has not
  suffered.

`inapplicable` sits at the bottom so one moot part makes a route moot
(AND), while a claim only becomes moot when *every* route is (OR).

### Route verdict

For `j ∈ J(c)`, with `Ŝ(j) ⊆ S(j)` the rows whose target still exists:

```
           ⎧ undercut      U(j) ≠ ∅,  Ŝ(j) = ∅
           ⎪ contested     U(j) ≠ ∅,  Ŝ(j) ≠ ∅
  ev(j)  = ⎨ holds         Ŝ(j) ≠ ∅,  U(j) = ∅
           ⎪ holds         S(j) = ∅ and A(j) ≠ ∅     (pure inference)
           ⎩ unverifiable  otherwise

  an(j)  = min over a ∈ A(j) of lift(a)

             ⎧ inapplicable   π(a) = ⊥
             ⎪ undercut       status(a) ∈ {undercut, contradicted}
  lift(a)  = ⎨ contested      status(a) = contested
             ⎪ unverifiable   status(a) = unknown, a is on a cycle,
             ⎪                or a's row no longer exists
             ⎩ holds          status(a) = standing

  v(j)   = min(ev(j), an(j))
```

`unverifiable` for a missing evidence row is the point of
`_PRESENCE_TABLES`. "The run was garbage-collected" and "the warrant
holds" must never be the same answer. A kind this module does not know
how to look up resolves to *unknown presence* and still counts as
support: inventing a defeater for a table nobody taught it about would
be worse than the gap.

### Claim status

```
  support(c) = max over j ∈ J(c) of v(j)        (unknown if J(c) = ∅)
```

then two overlays, in this order:

1. **Rebuttal.** If `∃ c' . c ⊗ c'` with
   `support(c') ∈ {standing, contested}` and
   `support(c) ∈ {standing, contested}`, then `status(c) = contradicted`.
   Evaluated against `support`, **not recursively** — see below.
2. **Applicability.** `π(c) = ⊥ ⟹ inapplicable`, unconditionally: if the
   question does not arise, neither does the answer.
   `π(c) = ? ⟹ standing` becomes `unknown`, and nothing else moves. The
   asymmetry is deliberate: an unresolved predicate cannot manufacture a
   defeat, but it does block the one reading that would otherwise be
   asserted unconditionally.

An absent `claim_applicability` row is **not** `π = ⊤`. It means nobody
declared a predicate, which is reported as such; `predicate_kind='always'`
is the way to say "checked, and no condition applies".

### Why rebuttal is not recursive

Two claims that rebut each other have no fixpoint under a recursive
reading: each defeats the other iff the other stands. The well-founded
semantics would leave both undefined; a naive traversal would pick a
winner by visit order. Neither is useful to a reader. Evaluating
rebuttal against the support labelling makes **both** parties
`contradicted`, which is the honest report — an inconsistency somebody
has to resolve, not a gap.

This is the one place the calculus deliberately declines to be a
fixpoint semantics. Support, by contrast, *is* well-founded, because
cycles are detected and broken rather than resolved.

### Cycles

`depends-on` can cycle, and a cycle must not bootstrap itself. The
labeller colours an iterative DFS (GREY = on stack, BLACK = done); a
GREY hit is a back edge, and every claim from the target onward on the
current path is recorded as a cycle member. A back-edge antecedent is
*unlabelled* when its dependant is finalised, and an unlabelled
antecedent is `unverifiable` — never "assume it holds", which is exactly
how a cycle would justify its own members.

Result: every claim on a cycle comes out `unknown`, with the cycle
printed. A **diamond** (two routes reaching one antecedent) is a BLACK
hit, not a cycle, and is perfectly fine.

Write-time rejection of cycles is deliberately *not* implemented.
`add_antecedent` warns and writes. A cycle can be completed by a second
writer who sees no cycle from where it stands, so write-time rejection
cannot be made complete — it only moves the failure somewhere harder to
see. Detection belongs to the reader, which is total.

## Comparison: what this is and isn't

### Justification-based TMS (Doyle 1979)

A JTMS labels each node IN or OUT from justifications with an inlist and
an outlist, and propagates on change. The calculus here is the same
*shape* — nodes, justifications, propagation — with three differences
that all come from the data being a database rather than a solver:

- **No stored label, no propagation.** A JTMS caches IN/OUT and
  invalidates on change. The invalidation set is exactly the transitive
  closure this module computes at read time, so caching buys nothing and
  costs a class of staleness bug. CLAIMS_AND_WARRANTS.md makes the same
  argument one level down, for coverage.
- **Five values, not two.** IN/OUT cannot express `inapplicable` or
  `unverifiable`, and collapsing either into OUT is precisely the
  conflation this exists to fix.
- **No non-monotonic outlist.** A JTMS justification can depend on a node
  being OUT ("assume no counterexample"). Nothing here does. Default
  reasoning over an incomplete database is how you get the confident
  wrong answer; absence of evidence is reported as `unknown`.

### Assumption-based TMS (de Kleer 1986)

An ATMS labels each node with a set of minimal, consistent *environments*
(sets of assumptions) under which it holds, plus a nogood database. That
is strictly more expressive, and the mapping is clean: a justification
here is one environment, and `claim_contradictions` is a two-element
nogood.

What is not implemented is **label minimality** — the ATMS's expensive
part, which keeps each node's label as the minimal environments and
prunes subsumed ones. Here, two routes that happen to be
`{e1}` and `{e1, e2}` both survive and are reported. That is a
deliberate trade: minimisation would silently drop a route somebody
declared, and the point of `independence` is that whether two routes are
*really* alternatives is a judgement, not a set-inclusion fact. A reader
who wants minimality has the routes in front of them.

Nogoods beyond pairs (three claims jointly inconsistent, no two of them
so) are unrepresentable. No instance has been observed; recorded as a
limit rather than designed around.

### Defeasible reasoning (Pollock; Dung's argumentation frameworks)

Pollock's undercutting/rebutting distinction is the one load-bearing
import, and migration 159 exists partly to make it representable:

- **undercutting** attacks the *inference*. "The tree was dirty" does not
  assert the tests failed; it says the run licenses nothing. This is
  `claim_evidence.role = 'undercuts'`.
- **rebutting** attacks the *conclusion*. Another claim asserts the
  negation. This is `claim_contradictions`, and phase 1 had no
  representation for it at all.

Collapsing them, which phase 1 did by having only one of them, is wrong
in both directions: an undercut claim has no support, a rebutted claim
has support that something else's support denies. The second is an
inconsistency; the first is a gap.

Dung's grounded extension is close to what the support pass computes:
`standing` ≈ in the grounded extension, `undercut` ≈ attacked by it,
`unknown` ≈ undecided. The divergence is the rebuttal pass, which
refuses to iterate to a fixpoint on mutual attack and reports both as
`contradicted` instead. A grounded semantics would call both undecided,
which loses the fact that each has its own intact support — the thing
that makes the conflict worth a human's attention.

### Provenance semirings (Green, Karvounarakis & Tannen 2007)

The tempting framing: annotate each claim with an element of a
commutative semiring `(K, +, ·, 0, 1)`, with `·` for joining (AND within
a route) and `+` for union (OR across routes). Then one algebra gives
you trust, confidence, lineage and "why" for free by choosing `K`.

It genuinely fits the AND/OR part. The lattice above *is* the semiring
`(V, max, min, inapplicable, holds)` — the fuzzy/access-control semiring
on five totally ordered values — and that is not a coincidence, it is
where the shape came from.

It stops fitting at defeat, and the reason is worth stating precisely:
**semiring provenance is monotone**. Adding a tuple can only add
derivations; `K`-annotation has no element meaning "this derivation was
retracted". An undercutter is not a missing input, it is a *negative*
one, and semiring provenance for queries with negation needs
`m`-semirings / provenance for difference, which do not have the clean
"choose your `K`" property. So:

- the AND/OR fold is semiring-shaped and implemented as one,
- defeat is **not** folded into the annotation. It is a separate axis
  (`role`, `claim_contradictions`) applied on top.

The practical payoff of noticing this: the claim-level status is not
"compute an annotation and read it off". It is a monotone fold plus two
explicitly non-monotone overlays, and the overlays are where every
subtlety lives.

One semiring property **is** preserved and is load-bearing:
`claim_evidence` rows are never deleted by the calculus. Defeat is
additive — a defeater is a new row with `role='undercuts'`, exactly as
migration 155 established. Nothing here retracts evidence, so the
underlying provenance stays monotone and the history of what was ever
believed stays intact.

## SQLite design

```
claims                   (116)  statement + immutable scope + warrant name
  claim_evidence         (116)  (kind, ref, role, hash)
    + justification_id   (159)  NULL = the synthesised default route
  claim_justifications   (159)  the OR layer
    claim_antecedents    (159)  claim-to-claim support, per route
  claim_applicability    (159)  the predicate, never its value
  claim_contradictions   (159)  symmetric, declared, one row per pair
```

### The default justification

`claim_evidence.justification_id` is nullable and **all 11,515 pre-159
rows keep NULL**. NULL is a named reading, not "unassigned": those rows
constitute the claim's `default` route, appealing to the claim's own
`claims.warrant_kind`. `_label_one` synthesises that route rather than
requiring a row, so every existing claim gets a status with no backfill.

No backfill is deliberate. Materialising 2,533 justification rows would
assert that somebody chose that grouping, and nobody did — the
synthesised route is visibly synthesised (`justification_id IS NULL` in
`RouteLabel`, printed as "synthesised default"). A wide backfill would
also collapse `*_at` to one timestamp and make
`no_new_unmaintained_columns` abstain on the whole table, the way
migration 148's did.

### Free-floating defeaters

`claims_service.undercut_claim` and `undercut_claims_by_warrant` write
into the default bag; they predate routes and cannot know which argument
an observation attacks. On a claim that *has* declared routes, the result
is a "route" of nothing but contrary evidence — which the OR fold would
discard, since `max` takes the best route and a pure defeater is the
worst.

So that shape is detected and **lifted to the claim level**: it applies
to every route. `holds → contested`, anything else → `undercut`. Without
this, declaring a second justification would silently neutralise every
defeater doctor has ever written, which is the opposite of what adding
routes is for. The alternative — teaching the undercut writers about
routes — is the right long-term fix and is a different change; this one
makes the existing 2 defeaters keep working unchanged.

### Why a relational table and not just the graph

`Claim --depends-on--> Claim` is written to `relations` as a mirror, but
the authority is `claim_antecedents`, because:

- the graph is a **projection** rebuilt by ingest from relational tables
  ([ENTITY_PROJECTION.md](ENTITY_PROJECTION.md)). Support that lives only
  in `relations` has nothing to be re-derived from, and a graph prune
  would silently delete it.
- cycle detection must be exact, and `relations` mixes thirty-odd edge
  kinds across 172k rows — walking it means filtering a huge table on
  every hop.

`contradicts` is mirrored in **both** directions, the only claim edge
that is, because the relation genuinely has no preferred end and
`entity explore` walks outbound: one direction would leave exactly one of
the two parties unable to show the conflict it is in.

## Worked examples

### 1. Dependent claims — defeat propagates

```
#10 "the stale-config bug is fixed"      route 'regression-test'
      depends-on #11
#11 "test_stale_config passes at R"      route default, TestRun 7 supports
```

`#11` standing ⟹ `#10` standing. A failing re-run undercuts `#11`
(`role='undercuts'`, nothing deleted) ⟹ `#11` contested or undercut ⟹
`#10`'s only route takes `min(holds, ·)` ⟹ `#10` undercut, with the
reason naming `#11`. Nobody restated `#10`. This is the thing
CLAIMS_AND_WARRANTS.md said `depends-on` was for, and which had no
writer.

### 2. Alternative independent justifications

```
#20 "config for host H builds"
      route 'nix-eval'   AstBuild evidence   independence=independent
      route 'deployed'   Deployment evidence independence=independent
```

Undercut `nix-eval` ⟹ `max(undercut, holds) = holds` ⟹ `#20` still
standing, and `claims explain` prints both routes with the cut one
visible. Under phase 1 the same data read as DEFEATED.

If both routes were `independence='unassessed'`, the claim is still
standing, with an added reason: *no surviving route is marked
independent, so the alternatives may share a cause.* Two routes quoting
different evidence can both rest on the same stale checkout, and a
calculus that counted them as independent would report a claim as doubly
supported when it is supported once.

### 3. Cycle

```
#30 depends-on #31
#31 depends-on #30
```

Both `unknown`, both carrying
`support is circular: claims #30 -> #31 -> #30`. Not `standing` (which a
naive memoised walk gives you, because each finds the other already
"being computed"), and not an exception.

### 4. Computed applicability

```
#40 "config for host zMothership9 builds at R"
      predicate host-is-known
```

`zMothership9` leaves the fleet ⟹ `π = ⊥` ⟹ `inapplicable`, *not*
defeated, with the reason naming the host. The claim's supporting
AstBuild row is untouched; it was and remains a true observation about a
machine that no longer exists.

With `predicate_kind='fleet-membership'` (nothing in `APPLICABILITY`)
⟹ `applicability = unknown`, and a claim that would otherwise be
`standing` is reported `unknown`. A predicate nobody implemented must not
read as a satisfied one — including when a newer build wrote the
predicate and an older one is reading it.

### 5. Direct contradiction vs conflicting evidence

Two claims at the same commit, one asserting an invariant holds and one
asserting it does not, each with its own supporting InvariantCheck row
and a declared `claim_contradictions` row: **both** `contradicted`.
Something must give and the database cannot say which.

One claim at the same commit carrying both a supporting and an
undercutting InvariantCheck row on one route: `contested`. Nothing in
the data says which observation is later evidence and which is a stale
reading, so neither side is given precedence — and crucially this is a
*weaker* statement than `contradicted`, which phase 1 rendered as the
same word (DEFEATED).

### 6. Historical truth

A `standing`/`historical` claim: true at its own revision, silent about
HEAD. The pair of axes is why this does not collide with `undercut`/
`covers` — both are "not green", and conflating them is how an old true
report comes to read as a wrong one.

## Cost

`label()` is **five query shapes plus an in-memory fold**, not a query
per claim:

| Phase | Queries | Cost |
|---|---|---|
| claim set | 1 | index on `claims(project_id, commit_id)` |
| antecedent closure | 2 per BFS round | `idx_claim_justifications_claim`, `idx_claim_antecedents_justification` |
| evidence / applicability / contradictions | 3 per 400-id chunk | `idx_claim_evidence_claim`, PK, `idx_claim_contradictions_other` |
| evidence presence | 1 per evidence *kind* | PK lookups, chunked at 400 refs |
| labelling | 0 | `O(V + E)` |

- **BFS rounds** = the depth of the dependency graph, not its size. Today
  that is 1 (no antecedents exist on live data); a chain of depth *d*
  costs *d* rounds. Each round only adds unseen ids, so it terminates on
  cyclic input too — which is why the closure is iterative.
- **Labelling** is one DFS, `O(V + E)`, each claim finalised exactly once.
  Memory is the loaded rows: ~6 dicts over the claim set.
- **Live scale**: 2,533 claims, 11,515 evidence rows, 0 antecedents. A
  full `claims status templedb` is ~10 queries and a fold over 14k rows.
- **Pathological case**: a claim set whose antecedents fan out to the
  whole table. `limit` bounds the *requested* set, **not** the closure —
  the closure is unbounded by design, because truncating it would
  silently label a dependant from an incomplete dependency set, and a
  wrong `standing` is worse than a slow answer. If this ever bites, the
  fix is to report truncation, not to cap silently.
- **Not incremental.** A status is recomputed per read. The incremental
  version is the JTMS propagation this deliberately does not do; the
  footprint-indexing idea from the stage-7 analysis would apply here if
  it ever matters.

## Rollout

1. **Now, inert.** Migration 159 ships; `ready()` is False until a
   publish + nix rebuild, and every read returns `{}`. No existing
   command changes behaviour.
2. **After the rebuild.** `claims status templedb` labels the existing
   2,533 claims through the synthesised default route. Expected shape:
   the ~2,531 `doctor-invariant` claims come out `standing`/`historical`,
   the 2 with migration 155 defeaters come out `contested` (phase 1 said
   DEFEATED, which overstated it), and nothing is `undercut`,
   `contradicted` or `inapplicable` because nothing has declared routes,
   contradictions or predicates yet.
3. **First real producer.** The natural one is `doctor entities`: a
   check whose issues all name one subsystem could depend on a claim
   about that subsystem. Deliberately not done here — `_assert_invariant_claim`
   is the most-exercised claim writer in the system, and changing its
   shape in the same change that introduces the calculus would make a
   regression in either indistinguishable from one in the other.
4. **`claims list`.** Unchanged. Its three states are a documented read
   of phase 1 and other text cites them; the calculus is a second,
   finer reading of the same rows. Converging them is a later, separate
   decision.
5. **A doctor invariant.** `claim_support_is_acyclic` is the obvious
   one, and is *not* added here: adding a check changes the roster
   `summary` derives from `EntityCommands.CHECK_NAMES` and starts writing
   `invariant_checks` rows, and this change should be reviewable without
   that coupling.

## Limits

1. **No warrant checking.** This labels the *structure* of support;
   phase 2's `warrant_checks` — actually re-evaluating
   `tests-all-passed` against its `TestRun` row — is still unbuilt. A
   route with a live supporting row reads `holds` without anyone having
   re-checked that the row still says what it said. `evidence_hash` is
   captured and still unread.
2. **Evidence presence covers two kinds.** `TestRun` and
   `InvariantCheck`, the only two with writers. `AstBuild` and `WorkLog`
   resolve to unknown presence and count as support.
3. **No `n`-ary nogoods.** Contradiction is pairwise. Three claims
   jointly inconsistent with no two of them so is unrepresentable.
4. **No label minimality.** Subsumed routes are reported, not pruned —
   see the ATMS comparison.
5. **Independence is unverified.** `ι(j)` is the asserter's judgement.
   Nothing cross-checks that two routes really have no common cause, and
   `unassessed` is the default precisely so the gap is visible.
6. **HEAD is still asked three ways.** `claim_calculus.head_commit_id`
   uses the default branch's head — `EntityCommands._claim_scope`'s
   definition, chosen because it is the one the claims in the database
   were scoped to. It is *not* `claims_service.coverage`'s
   newest-timestamp guess. This is a fourth call site of an existing
   definition, not a fourth definition, and item 4 of
   CLAIMS_AND_WARRANTS.md's remaining work still stands.
7. **The free-floating-defeater lift is a compatibility shim.** The
   right fix is route-aware undercut writers; this keeps the existing
   two defeaters correct until then.
