# Execution identity

Migration 158, `src/services/execution_identity.py`,
`templedb test --identity` / `--snapshot`, doctor check
`test_claims_rest_on_verified_runs`.

Companion to [CLAIMS_AND_WARRANTS.md](CLAIMS_AND_WARRANTS.md). That
document argues that a claim must carry the revision it is about. This
one is about where that revision comes from, because the first producer
it named — `test_runner.save_test_run` → `tests-all-passed` — was
getting it by guessing.

## The guess

```sql
SELECT id FROM vcs_commits WHERE project_id = ?
 ORDER BY commit_timestamp DESC, id DESC LIMIT 1
```

That was `resolve_head_commit_id`, and its answer became
`test_runs.commit_id` and the scope of every `tests-all-passed` claim.
Four things are wrong with it, and they compound:

1. **It never looked at the tree.** `templedb test` picks `project_path`
   from an FHS deployment dir, `projects.repo_url`, or the published
   checkout — three directories that can hold three different contents —
   and the pin was computed without reference to any of them. A run
   against a months-old deployment dir was attributed to this morning's
   commit.
2. **It is project-wide.** A commit on any branch becomes the revision an
   unrelated branch's tree is attributed to.
3. **It is visibility-blind.** A session-private commit with the newest
   timestamp wins. (Measured 2026-12-13: two projects' branch head was a
   private commit of a session that had ended months earlier.)
4. **A clean run asserted a claim at it.** So the guess was not merely
   recorded alongside better data — it was the scope of a proposition
   the system stands behind, and `claims list` reported it as covering
   HEAD.

An earlier fix moved the resolution from *after* the suite to *before*
it, which closed the 40–120 second race under `pytest -n 8` but left all
four of the above intact. Resolving a guess earlier does not make it an
observation.

## What replaced it

Identity is captured before execution and a revision is **earned**, not
assigned. `capture()` records:

| | |
|---|---|
| `tree_path` / `tree_kind` | where the tests will run, and what that directory is — `edit`, `published`, `snapshot`, `external` |
| `tree_digest` | sha256 over the sorted `path\0hash\n` manifest of every tracked file on disk. **This, not the path, is the identity.** |
| `manifest_json` | the manifest itself, so an identity outlives its directory |
| `checkout_id` / `session_id` / `branch_name` | who owned the tree, from `checkouts` |
| `host_name`, `env_digest`, `deps_json` | the rest of the execution conditions |
| `resolution` | the verdict, and the only thing that decides whether a commit is pinned |

### How a revision is earned

Three facts, each falsifiable, each cheap:

1. **The tree is the recorded snapshot.** The manifest equals
   `file_contents` where `is_current = 1` over active `project_files`.
   Unequal means the bytes under test are not bytes this database has
   recorded, so no commit describes them → `dirty`.
2. **The candidate is this tree's branch head** — `checkouts.branch_name`
   → `vcs_branches.head_commit_id`. Not the newest commit in the
   project. A tree with no `checkouts` row has no branch and therefore
   no candidate → `untracked-tree`.
3. **The candidate agrees with that snapshot.** Every file the candidate
   commit touched still carries, in the current snapshot, exactly the
   content hash the commit recorded; every file it deleted is still
   inactive. Disagreement → `head-not-snapshot`.

All three holding is `matched-commit`, and only then is `commit_id` set.

Note what fact 3 buys. `vcs_branches.head_commit_id` has a known defect —
the `update_branch_head_on_commit` trigger advances it on *every* insert,
so it can name a session-private commit. Here that is harmless: fact 3
is a content check, so a private commit whose content is not the
snapshot is refused rather than trusted for being newest. The resolver
is not asking the branch head to be right; it is asking it to be
consistent, and checking.

### The verdicts

| `resolution` | Meaning | Pinned? |
|---|---|---|
| `matched-commit` | all three facts hold | yes |
| `dirty` | tree differs from the recorded snapshot (or is short of a tracked file) | no |
| `mutated` | the digest changed between capture and verify | no |
| `head-not-snapshot` | candidate commit and snapshot disagree | no |
| `untracked-tree` | no `checkouts` row: the tree is detached | no |
| `no-commits` | branch has no head; nothing to name it by | no |
| `unresolved` | could not be determined (unknown slug, unreadable tree, branch row missing) | no |
| *(no identity row)* | reported by `test_run_evidence` as **`legacy`** | — |

`legacy` is deliberately not `unresolved`. A pre-158 row has no identity
because nothing captured one; an `unresolved` row had one captured and
it came out empty. Collapsing those is how a missing fact gets read as a
known absence, which is the mistake this whole surface exists to avoid.
`no-commits` and `unresolved` are separated for the same reason: the
first says the tree may be exactly right and there is nothing to name it
by, the second says we could not work it out.

### After the run

`verify()` re-reads the tree once the servers are down. A changed digest
demotes the verdict to `mutated` and the pin disappears with it, rather
than being recorded next to a caveat nobody reads.

It deliberately does **not** re-resolve the candidate commit.
Re-resolving would put the revision read after the suite instead of
before it, which is the original bug. Instead `concurrent_commits`
records how many commits landed in the project during the window — a
diagnostic, not a verdict.

## What escapes detection

Every item here is a way a `matched-commit` verdict can be true and
still not mean what a reader assumes. They are listed in the module
docstring too, and
`test_a_revert_within_the_run_escapes_detection` asserts the first one
so that the limitation is a fact of record rather than a sentence.

* **Reverted-within-the-run edits.** Two digest reads cannot see a change
  that was undone between them. Catching it needs a filesystem watch.
* **Untracked files.** The manifest covers files with an active
  `project_files` row. A new module or fixture written into the tree and
  never committed changes behaviour without changing the digest. A
  bounded untracked scan is deliberately not attempted: a real project
  tree holds `node_modules`, `__pycache__` and build output, and a
  digest over those would never be stable. `untracked_sampled` is always
  false and recorded as such.
* **Everything outside the tree.** site-packages, the installed
  `templedb` closure, nix store paths, and the database itself are
  execution inputs the tree digest says nothing about. `env_digest`
  covers the interpreter realpath, the architecture, the resolved
  `project_test_deps` binaries, the installed build and a named
  environment allowlist (`ENV_KEYS`) — an allowlist, not a closure. PATH
  is included by digest only.
* **Branch-blindness of the snapshot.** `file_contents.is_current` is one
  snapshot *per project*, not per branch, so fact 1 compares the tree
  against whatever branch last wrote. Fact 3 constrains this but does not
  close it: it checks the files the candidate *touched*, and a later
  commit on another branch touching only other files leaves both facts
  satisfied. See "Why the commit's tree is not reconstructed" below.
* **Equivalent trees.** Two byte-identical trees produce one identity.
  That is intended — they are the same revision-identity — but it means
  `tree_path` is provenance and never a discriminator.
* **A commit landing mid-run.** It changes the database, not the bytes,
  so it does not invalidate the pin and must not: the run observed what
  it observed. Coverage then correctly reports the claim as no longer
  covering HEAD.

### Why the commit's tree is not reconstructed

The strongest possible fact 3 would be "the tree equals the full tree of
commit C". TempleDB cannot answer that. `vcs_file_states` is a *delta*
table — one row per file a commit changed — so a commit's full tree is
only recoverable by folding every ancestor's deltas, and the ancestry is
fragmented: **178 of templedb's 837 commits have
`parent_commit_id IS NULL`** (measured 2026-12-13), as do 47 of 326 in
`system_config`. Folding a broken chain would produce a confident wrong
answer instead of a missing one, which is strictly worse than the
documented weaker check.

Closing this properly means populating a per-commit tree digest at
commit time. That is a schema change to `vcs_commits` and a write on the
commit path, not something to retrofit from a reader.

## Immutable snapshots

`templedb test --snapshot` materializes the recorded snapshot into a
fresh directory, chmods it `0444`/`0555`, runs there, and removes it.

The difference is not convenience. Against a live workspace `dirty` and
`mutated` are *detected*; against a read-only tree nothing else knows
the path of, they are **unreachable**. A green run there is the
strongest evidence this command can produce, which is why the flag
exists rather than being a hidden default — it also means the tests run
against the DB's content rather than whatever the workspace holds, which
is a different thing to be testing and should be chosen deliberately.

A snapshot has no `checkouts` row and does not need one: its provenance
is that it was written *from* the snapshot, so `tree_kind='snapshot'`
makes the default branch the candidate. Declaring the label cannot
manufacture a match — facts 1 and 3 still run, so a caller mislabelling
an arbitrary directory gets a verdict about that directory's actual
bytes (`test_declaring_snapshot_cannot_manufacture_a_match`).

## Claims

Three changes, all in service of the same thing.

**The statement carries its own scope.** It was
`"<slug>: all N tests pass."`, and `claims` is
`UNIQUE(project_id, commit_id, statement)` — so the same suite run on
two hosts, or against two trees that happen to agree on the test count,
upserted into *one* row whose `host_name` and `inputs_json` were
whoever wrote last. It is now
`"<slug>: all N tests pass on <host> against tree <digest12>."`, with
`host_name` and `inputs_json` (tree digest, env digest, branch, session,
resolution) populated. Equivalent trees on one host still collapse into
a re-observation, which is correct.

Each run keeps its own `claim_evidence` row and its own
`test_run_identity` row, so a changed environment is a re-observation of
the same proposition whose differing conditions stay recoverable through
the evidence rather than being lost to the upsert.

**No identity, no claim.** `save_test_run` still accepts `commit_id=`
for callers predating this work and still records it on the row — a
caller that resolved HEAD before its own suite has a real, if weaker,
observation. What it does not have is a statement about the bytes, so it
**never founds a claim**.

**A verified failing run undercuts.** `undercut_claim` matches on the
exact statement, which works for doctor (`invariant <name> holds` is a
fixed string) and cannot work here, because the runner's statement
embeds what it measured — a green run of 1,539 tests and a red run of
1,540 are different statements at the same commit, and the red one had
no claim to find. `undercut_claims_by_warrant` keys on `warrant_kind`
instead, which is also what the phase-2 registry will dispatch on.

Only on a verified identity: a red run against a dirty tree says nothing
about the commit, and defeating a claim with it would be the same
unearned attribution in the other direction.

## Doctor

`test_claims_rest_on_verified_runs` is the fourth revision-scope
invariant and watches the direction the other three do not — an
*observation* attached to a revision it did not observe.

* `pinned-unverified` — a run carries a `commit_id` while its own
  identity says dirty / mutated / detached / unresolvable. Only reachable
  by writing `test_runs` directly or by passing `commit_id` past
  `save_test_run`, which is exactly why it is watched.
* `claim-unverified` — a `tests-all-passed` claim resting on an
  unverified run, or on a run verified against a *different* commit than
  the claim is scoped to.

Runs with no identity row are counted (logged) and not judged, so the
check starts green and reports only what is new.

## Known gaps

**`claims_service.coverage` still resolves HEAD by newest timestamp.**
Its `head` subquery is `ORDER BY vc2.commit_timestamp DESC` over the
whole project — the same guess removed from the pin. It is not the same
question (coverage asks "is this claim about the current revision", not
"which revision did this work observe"), and changing it would silently
re-tag every claim in the table, so it is named here rather than quietly
altered. Fixing it means one resolver with an explicit `visibility=`
argument, shared with `resolve_head_commit_id` and `_claim_scope`, which
remains the right next step and is still larger than any one change.

**The build producer has the identical defect and is not fixed.**
`ast_build_service._assert_build_claim` resolves its scope with

```sql
SELECT id FROM vcs_commits WHERE project_id = ?
 ORDER BY commit_timestamp DESC, id DESC LIMIT 1
```

— the same query, run *after* the build, inside the claim path. So
`build-exit-zero` claims carry the newest-commit guess exactly as
`tests-all-passed` used to. It is not fixed here because the fix is a
different fix: a build's "tree" is the *generated* AST output, not a
checkout, so what it needs is `ast_builds.ast_snapshot_hash` populated
with the AST state the output was generated from. That column is
declared and has always been NULL (`migrations/079_ast_builds.sql:11`,
"reserved; NULL in phase 1"), which is also what blocks the
`build-exit-zero` warrant checker — it can only return `unverifiable`
until the column is real. Two gaps, one cause.

Doing it would look like this: generate → hash the AST inputs →
`ast_snapshot_hash` → verify that hash against the AST at the candidate
commit using the same three-fact shape as above. The machinery in
`execution_identity.py` is reusable for facts 1 and 3; what is missing is
the hash itself.

**Per-commit tree digests.** See "Why the commit's tree is not
reconstructed". Until a commit records a digest of its own tree, fact 3
is a consistency check rather than an equality check.

**`test_run_identity` will eventually trip
`no_new_unmaintained_columns`.** On a single-host machine `host_name`
and `tree_kind` will be constant, and `manifest_truncated` /
`concurrent_commits` will be 0 on nearly every row, so once the table
passes `UNMAINTAINED_MIN_ROWS` the check will flag them. That is the
check working: it should see a constant column and say so. They are
deliberately **not** pre-baselined — baselining a column before it has
had a chance to vary is exactly the ratchet abuse migration 157 had to
clean up, and the honest answer when it fires is to look at whether the
column really is constant on this fleet rather than to pre-accept that
it will be.

**`templedb test` for the `nextjs`/unknown project types.** Those code
paths `return` out of `run_tests` before `save_test_run`, so they record
no run at all and therefore no identity. Pre-existing, unchanged here,
and worth noting because "no identity row" for those is a third thing
again — not legacy, not unresolved, just never recorded.

## `templedb test` did not exist

Worth recording, because it is why none of the above was noticed. The
command module `src/cli/commands/test.py` has a complete `register()`
that `cli/__init__.py` never called, so `templedb test` resolved to
"Unknown command" and the runner was reachable only by importing
`run_tests` in-process or through `run_tests.sh`. Identical history to
`nix`, whose own registration comment in that file says the same thing
about `nix scan` and the generations it could never record. Both are now
registered; `test` is grouped under *Health & Diagnostics* so
`help_groups_cover_all_commands` stays green.

The first thing the command says when you run it is the point:

```
$ templedb test templedb --identity
  resolution    dirty
  would pin     (nothing — unpinned)
  because       39 of 862 tracked files differ from the recorded
                snapshot; 15 absent from the tree. Candidate was
                D58226655C91 on main, not pinned
```

That tree is `/home/zach/templeDB` — what `templedb test templedb`
selects via `projects.repo_url`, and what the old resolver would have
attributed to `D58226655C91` while asserting that all its tests passed
at that revision.

## Reading it

```bash
templedb test <slug> --identity      # what would this run be attributed to?
templedb test <slug> --snapshot      # run against an immutable tree
templedb doctor entities --check test_claims_rest_on_verified_runs
```

```sql
SELECT revision_confidence, COUNT(*) FROM test_run_evidence
 GROUP BY revision_confidence;

SELECT test_run_id, revision, revision_confidence, tree_digest,
       resolution_detail
  FROM test_run_evidence WHERE project_slug = 'templedb'
 ORDER BY test_run_id DESC LIMIT 10;
```
