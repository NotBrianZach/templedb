#!/usr/bin/env python3
"""Which bytes did this run execute, and which revision is that?

Migration 158. The module exists because `test_runs.commit_id` used to
be filled by `ORDER BY commit_timestamp DESC LIMIT 1` -- the newest
commit in the project, chosen without reference to the tree the tests
ran against, the branch it was on, the session that owned it, or whether
its files had been edited since. A clean run then asserted a
`tests-all-passed` claim at that commit, so the guess became the scope
of a proposition the system stands behind.

The replacement does not guess better. It captures identity BEFORE
execution and pins a revision only when the bytes are verified to
correspond to one.

What is captured
----------------
``capture()`` returns an :class:`ExecutionIdentity` holding

  tree_path / tree_kind   where the tests will run, and what that
                          directory is (an edit workspace, the published
                          checkout, an immutable snapshot, or something
                          outside the registry)
  tree_digest             sha256 over the sorted ``path\\0hash\\n``
                          manifest of every tracked file on disk. This,
                          not the path, is the identity.
  manifest                the manifest itself, so the digest stays
                          reconstructible after the tree is gone
  checkout_id/session_id/branch
                          who owned the tree, read from `checkouts`
  host_name, env_digest   the rest of the execution conditions:
                          interpreter, architecture, resolved
                          `project_test_deps` binaries, the installed
                          templedb build, and a named allowlist of
                          environment variables
  resolution              the verdict, and the only thing that decides
                          whether a commit is pinned

How a revision is earned
------------------------
Three facts, each falsifiable and cheap:

1. The tree manifest equals the database's recorded snapshot
   (``file_contents`` where ``is_current = 1``, active files). Unequal
   means the bytes under test are not bytes this database has recorded,
   so no commit describes them -> ``dirty``.
2. A *candidate* commit is the head of the branch named by this tree's
   `checkouts` row. Not the newest commit in the project. A tree with no
   `checkouts` row has no branch and therefore no candidate ->
   ``untracked-tree``.
3. Every file the candidate commit touched still carries, in the current
   snapshot, exactly the content hash that commit recorded (and every
   file it deleted is still absent). Disagreement means the candidate
   does not describe the snapshot the tree matches ->
   ``head-not-snapshot``.

All three holding is ``matched-commit``, and only then is `commit_id`
set. Note that the branch head's known defect -- the
`update_branch_head_on_commit` trigger advances it on every insert, so it
can name a session-private commit -- is harmless here: fact 3 is a
content check, and a private commit whose content is not the snapshot
fails it rather than being trusted for being newest.

What escapes detection
----------------------
Stated here rather than in a report, because every one of these is a way
a `matched-commit` verdict can be true and still not mean what a reader
assumes.

* **Reverted-within-the-run edits.** ``verify()`` recomputes the digest
  after execution; a file edited and restored between the two reads is
  invisible to both. Catching it needs a filesystem watch, not a digest.
* **Untracked files.** The manifest covers files with an active
  `project_files` row. A new module or fixture written into the tree and
  never committed is not in it, so it changes behaviour without changing
  the digest. ``untracked_sampled`` is always False and is recorded as
  such; a bounded untracked scan is deliberately not attempted here
  because a real project tree holds `node_modules`, `__pycache__` and
  build output, and a digest over those would never be stable.
* **Everything outside the tree.** The interpreter's site-packages, the
  installed `templedb` closure, nix store paths, and the database itself
  are execution inputs that the tree digest says nothing about.
  ``env_digest`` covers the interpreter path, the resolved test-dep
  binaries and the installed build -- an allowlist, not a closure.
* **Branch-blindness of the snapshot.** ``file_contents.is_current`` is
  one snapshot per project, not per branch, so fact 1 compares the tree
  against whatever branch last wrote. Fact 3 constrains this but does not
  close it: it checks the files the candidate *touched*, and a later
  commit on another branch touching only other files leaves both facts
  satisfied. A full per-commit tree reconstruction would close it and is
  not available -- `vcs_file_states` is a delta table and the ancestry
  needed to fold it is fragmented (178 of templedb's 837 commits have
  `parent_commit_id IS NULL`, measured 2026-12-13), so folding it would
  produce a confident wrong answer rather than a missing one.
* **Equivalent trees.** Two byte-identical trees produce one identity.
  That is intended -- they are the same revision-identity -- but it means
  `tree_path` is provenance, never a discriminator.
* **A commit landing mid-run.** It changes the database, not the bytes,
  so it does not invalidate the pin and must not: the run observed what
  it observed. ``concurrent_commits`` records how many landed in the
  window so a reader can see that `HEAD` moved without having to
  reconstruct it, and claims coverage correctly reports the claim as no
  longer covering HEAD.

Immutable snapshots
-------------------
``materialize_snapshot()`` writes the database's current snapshot into a
fresh read-only directory and returns it. Running there makes `dirty`
and `mutated` unreachable by construction rather than merely detected,
which is the stronger guarantee and the reason `templedb test
--snapshot` exists.

Everything here is best-effort with respect to the work it describes: a
failure to capture or persist an identity must never fail or alter a
test run. It changes what is *claimed*, never what is *recorded*.
"""
import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from logger import get_logger

logger = get_logger(__name__)

# Cap on the stored manifest. 661 tracked files cost roughly 50 KB, so
# this is ~20x headroom; above it the digest and file_count still carry
# the identity and `manifest_truncated` says the reconstruction was
# dropped rather than never attempted.
MANIFEST_BYTE_CAP = 1_048_576

# Environment variables that change what a test run does. An allowlist,
# because the full environment is neither stable (it carries pids and
# socket paths) nor meaningful as a whole. PATH is included by digest
# only -- its value is long and machine-specific, but which binaries
# resolve is exactly the thing it decides.
ENV_KEYS = (
    "TEMPLEDB_PATH",
    "TEMPLEDB_DEV_MODE",
    "TEMPLEDB_DEV_SRC",
    "TEMPLEDB_SESSION",
    "TEMPLEDB_SESSION_ID",
    "TEMPLEDB_AUTHOR",
    "PYTHONPATH",
    "DISPLAY",
    "CHROME_PATH",
    "NODE_PATH",
    "VIRTUAL_ENV",
)

# Verdicts. Mirrors the CHECK constraint in migration 158 -- kept as
# module constants so a caller comparing against one gets a NameError
# rather than silently testing a string that can never match.
MATCHED = 'matched-commit'
DIRTY = 'dirty'
MUTATED = 'mutated'
HEAD_NOT_SNAPSHOT = 'head-not-snapshot'
UNTRACKED_TREE = 'untracked-tree'
NO_COMMITS = 'no-commits'
UNRESOLVED = 'unresolved'


class ExecutionIdentity:
    """What a test run executed. Construct with :func:`capture`."""

    def __init__(self, project_slug: str, tree_path: str):
        self.project_slug = project_slug
        self.tree_path = tree_path
        self.project_id: Optional[int] = None
        self.tree_kind: str = 'unknown'
        self.tree_digest: Optional[str] = None
        self.tree_digest_after: Optional[str] = None
        self.manifest: Dict[str, str] = {}
        self.manifest_truncated = False
        self.untracked_sampled = False
        self.checkout_id: Optional[int] = None
        self.session_id: Optional[int] = None
        self.branch_id: Optional[int] = None
        self.branch_name: Optional[str] = None
        self.host_name: str = _hostname()
        self.env: Dict[str, Any] = {}
        self.env_digest: Optional[str] = None
        self.deps: Dict[str, str] = {}
        self.resolution: str = UNRESOLVED
        self.resolution_detail: Optional[str] = None
        self.dirty_files: List[str] = []
        self.candidate_commit_id: Optional[int] = None
        self.concurrent_commits = 0
        self.captured_at: Optional[str] = None
        self.verified_at: Optional[str] = None
        self._commits_at_capture: Optional[int] = None
        # The paths the manifest covers, fixed at capture. `verify()`
        # re-hashes exactly this set rather than re-reading the tracked
        # list: a file added to `project_files` mid-run would otherwise
        # change the manifest's *domain*, and the two digests would
        # differ for a reason that is not a change to the bytes that ran.
        self._tracked: List[str] = []

    # ---- what the caller actually asks -----------------------------

    @property
    def commit_id(self) -> Optional[int]:
        """The revision to pin, or None.

        A single gate rather than a flag each caller re-derives: the
        candidate commit is kept whatever the verdict, because
        `resolution_detail` naming the commit it *would* have pinned is
        what makes a `dirty` or `head-not-snapshot` row diagnosable, and
        a caller reading `candidate_commit_id` directly would reintroduce
        exactly the unearned pin this module exists to remove.
        """
        return self.candidate_commit_id if self.resolution == MATCHED else None

    @property
    def is_verified(self) -> bool:
        return self.resolution == MATCHED

    def claim_inputs(self) -> Dict[str, Any]:
        """The SCOPE of the claim, for `claims.inputs_json`.

        "The part a reader needs to tell two claims apart" has always
        been this method's stated job. It used to return rather more
        than that — tree_path, tree_kind, env_digest, branch, session_id
        and resolution — which was harmless while `inputs_json` carried
        no identity: migration 116 keyed claims on
        (project, commit, statement) and `assert_claim` overwrote inputs
        on every re-assertion, so whatever was in here was decoration.

        Migration 165 makes scope identity-bearing, and decoration in an
        identity key is not harmless. `session_id` is the clearest case:
        it is provenance of one observation, not a condition of the
        proposition, so leaving it here would mint a NEW claim for every
        session that ever runs the suite — thousands of claims asserting
        the same thing, which is a worse failure than the collapse 165
        removed.

        So what remains is what genuinely individuates the proposition
        and is not already spelled out in the statement: the full tree
        digest (the statement carries only its first 12 chars, and host
        in full). Everything dropped stays recoverable — and stays
        per-run rather than per-claim, which is the more accurate
        place for it — through claim_evidence -> test_runs ->
        test_run_identity, exactly the join this docstring already
        pointed at.

        `env_digest` in particular is deliberately NOT scope. A changed
        environment is a re-observation of the same proposition, with
        both environments recoverable from the two evidence rows; that
        is the decision EXECUTION_IDENTITY.md made and
        test_two_runs_differing_only_in_environment_keep_both_records
        pins. `resolution` is not scope either: how well the tree was
        verified qualifies the WARRANT, and it is already stated there
        in `warrant_gloss`.
        """
        return {"tree_digest": self.tree_digest}

    def describe(self) -> str:
        """One line, for the runner's stdout and for `--identity`."""
        rev = '-'
        if self.candidate_commit_id:
            rev = _commit_hash(self.candidate_commit_id) or str(
                self.candidate_commit_id)
        pinned = 'pinned' if self.is_verified else 'UNPINNED'
        return (f"{self.resolution} ({pinned})  tree={_short(self.tree_digest)} "
                f"kind={self.tree_kind} branch={self.branch_name or '-'} "
                f"candidate={rev[:12]} env={_short(self.env_digest)} "
                f"host={self.host_name}")

    # ---- the post-execution half -----------------------------------

    def verify(self) -> None:
        """Re-read the tree after execution and downgrade if it moved.

        A mid-run edit is the case `matched-commit` would otherwise get
        wrong in the most expensive direction: the pin and the claim
        would name a revision whose bytes were only partly what ran. So
        a changed digest demotes the verdict to `mutated` and the pin
        disappears with it, rather than being recorded alongside a
        caveat nobody reads.

        Does not re-resolve the candidate commit. Re-resolving would put
        the revision read after the suite instead of before it, which is
        the original bug; `concurrent_commits` records that the window
        was not empty without letting it change the verdict.
        """
        self.verified_at = _now()
        try:
            self.tree_digest_after, _, _ = self._manifest_now()
        except Exception as e:
            logger.debug("identity verify failed to re-read tree: %s", e)
            self.tree_digest_after = None
        try:
            if self._commits_at_capture is not None:
                self.concurrent_commits = max(
                    0, _commit_count(self.project_id) - self._commits_at_capture)
        except Exception:
            self.concurrent_commits = 0

        if (self.tree_digest and self.tree_digest_after
                and self.tree_digest_after != self.tree_digest):
            prior = self.resolution
            self.resolution = MUTATED
            self.resolution_detail = (
                f"tree changed during execution: {_short(self.tree_digest)} -> "
                f"{_short(self.tree_digest_after)} (was {prior})")
            logger.warning(
                "test tree %s changed during the run; the revision pin is "
                "dropped rather than naming a tree only partly under test",
                self.tree_path)

    # ---- persistence -----------------------------------------------

    def persist(self, test_run_id: int) -> bool:
        """Write the identity row for a saved run. Never raises."""
        try:
            from db_utils import execute
            manifest_json = None
            if self.manifest:
                blob = json.dumps(self.manifest, sort_keys=True)
                if len(blob) <= MANIFEST_BYTE_CAP:
                    manifest_json = blob
                else:
                    self.manifest_truncated = True
            execute(
                """INSERT INTO test_run_identity
                       (test_run_id, project_id, tree_path, tree_kind,
                        tree_digest, tree_digest_after, file_count,
                        manifest_json, manifest_truncated,
                        checkout_id, session_id, branch_id, branch_name,
                        host_name, env_digest, env_json, deps_json,
                        resolution, resolution_detail, dirty_file_count,
                        sample_dirty_json, concurrent_commits,
                        captured_at, verified_at)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(test_run_id) DO UPDATE SET
                        tree_digest_after  = excluded.tree_digest_after,
                        resolution         = excluded.resolution,
                        resolution_detail  = excluded.resolution_detail,
                        concurrent_commits = excluded.concurrent_commits,
                        verified_at        = excluded.verified_at""",
                (test_run_id, self.project_id, self.tree_path, self.tree_kind,
                 self.tree_digest, self.tree_digest_after, len(self.manifest),
                 manifest_json, 1 if self.manifest_truncated else 0,
                 self.checkout_id, self.session_id, self.branch_id,
                 self.branch_name, self.host_name, self.env_digest,
                 json.dumps(self.env, sort_keys=True) if self.env else None,
                 json.dumps(self.deps, sort_keys=True) if self.deps else None,
                 self.resolution, self.resolution_detail,
                 len(self.dirty_files),
                 json.dumps(self.dirty_files[:20]) if self.dirty_files else None,
                 self.concurrent_commits,
                 self.captured_at or _now(), self.verified_at))
            return True
        except Exception as e:
            # Best-effort: the run is the observation, the identity is
            # metadata about it. Warning rather than debug for the reason
            # _assert_invariant_claim gives -- a provenance path that
            # silently stops recording is invisible work, and a run with
            # no identity row reads as 'legacy' forever.
            logger.warning("execution identity not recorded for test_run %s: %s",
                           test_run_id, e)
            return False

    # ---- internals ---------------------------------------------------

    def _manifest_now(self) -> Tuple[str, Dict[str, str], List[str]]:
        """(digest, manifest, missing) for the tree as it is right now."""
        root = Path(self.tree_path)
        manifest: Dict[str, str] = {}
        missing: List[str] = []
        for rel in self._tracked:
            f = root / rel
            try:
                manifest[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
            except OSError:
                missing.append(rel)
        return _digest_manifest(manifest), manifest, missing


# ── Capture ──────────────────────────────────────────────────────────

def capture(project_slug: str, tree_path, tree_kind: Optional[str] = None,
            extra_env: Optional[Dict[str, str]] = None) -> ExecutionIdentity:
    """Identity of the tree a run is about to execute. Never raises.

    Call this BEFORE the work. Everything it reads -- the files on disk,
    the recorded snapshot, the branch head, the environment -- is read at
    one point in time, and that point has to be before the thing whose
    revision it names.
    """
    ident = ExecutionIdentity(project_slug, str(Path(tree_path).resolve()))
    try:
        _capture(ident, tree_kind, extra_env or {})
    except Exception as e:
        ident.resolution = UNRESOLVED
        ident.resolution_detail = f"capture failed: {e}"
        logger.warning("execution identity capture failed for %s at %s: %s",
                       project_slug, tree_path, e)
    ident.captured_at = ident.captured_at or _now()
    return ident


def _capture(ident: ExecutionIdentity, tree_kind: Optional[str],
             extra_env: Dict[str, str]) -> None:
    from db_utils import query_all, query_one

    ident.captured_at = _now()
    ident.env, ident.env_digest, ident.deps = _environment(
        ident.project_slug, extra_env)

    project = query_one("SELECT id FROM projects WHERE slug = ?",
                        (ident.project_slug,))
    if not project:
        ident.resolution = UNRESOLVED
        ident.resolution_detail = (
            f"no projects row for slug {ident.project_slug!r}; nothing to "
            "resolve a revision against")
        return
    ident.project_id = project["id"]
    ident._commits_at_capture = _commit_count(ident.project_id)

    # --- the recorded snapshot, and the tree against it ---------------
    rows = query_all("""
        SELECT pf.file_path AS path, fc.content_hash AS hash
          FROM project_files pf
          JOIN file_contents fc ON fc.file_id = pf.id AND fc.is_current = 1
         WHERE pf.project_id = ? AND pf.status = 'active'
    """, (ident.project_id,))
    db_manifest = {r["path"]: r["hash"] for r in rows}
    ident._tracked = sorted(db_manifest)

    ident.tree_digest, ident.manifest, missing = ident._manifest_now()
    ident.untracked_sampled = False

    differing = [p for p, h in db_manifest.items()
                 if ident.manifest.get(p) != h]
    ident.dirty_files = sorted(differing)

    # --- who owned the tree ------------------------------------------
    ck = _checkout_for(ident.project_id, ident.tree_path)
    if ck:
        ident.checkout_id = ck["id"]
        ident.session_id = ck["session_id"]
        ident.branch_name = ck["branch_name"]
        ident.tree_kind = tree_kind or _kind_of(ck["kind"])
    else:
        ident.tree_kind = tree_kind or 'external'

    if not db_manifest:
        ident.resolution = UNRESOLVED
        ident.resolution_detail = (
            "project has no active files with current content; there is no "
            "snapshot to compare the tree against")
        return

    # --- the candidate commit: this tree's branch, not the newest ------
    if ident.tree_kind == 'snapshot':
        # A materialized snapshot has no `checkouts` row and does not
        # need one: its provenance is that it was written FROM the
        # recorded snapshot, so the branch it represents is the default
        # one. Asserting 'snapshot' cannot manufacture a match -- facts 1
        # and 3 still run, so a caller mislabelling an arbitrary
        # directory gets a verdict about that directory's actual bytes.
        branch = query_one(
            """SELECT id, branch_name, head_commit_id FROM vcs_branches
                WHERE project_id = ? AND is_default = 1""",
            (ident.project_id,))
        if branch:
            ident.branch_name = branch["branch_name"]
    elif not ck:
        ident.resolution = UNTRACKED_TREE
        ident.resolution_detail = (
            f"no active checkouts row for {ident.tree_path}; the tree is not "
            "registered to a branch, so no commit describes it. "
            f"{len(differing)} of {len(db_manifest)} tracked files differ from "
            "the recorded snapshot")
        return
    else:
        branch = query_one(
            """SELECT id, branch_name, head_commit_id FROM vcs_branches
                WHERE project_id = ? AND branch_name = ?""",
            (ident.project_id, ident.branch_name))

    if not branch:
        # The checkout names a branch the project does not have, or the
        # project has no default branch. Reported rather than silently
        # falling back: a fallback would pin the run to a branch it was
        # never on.
        ident.resolution = UNRESOLVED
        ident.resolution_detail = (
            f"no vcs_branches row for branch {ident.branch_name!r}"
            if ident.tree_kind != 'snapshot'
            else "project has no default branch to name a snapshot by")
        return
    ident.branch_id = branch["id"]
    if not branch["head_commit_id"]:
        ident.resolution = NO_COMMITS
        ident.resolution_detail = (
            f"branch {ident.branch_name!r} has no head commit; the tree may "
            "be correct but there is no revision to name it by")
        return
    ident.candidate_commit_id = branch["head_commit_id"]

    # --- fact 1: the tree is the recorded snapshot --------------------
    if differing or missing:
        ident.resolution = DIRTY
        detail = (f"{len(differing)} of {len(db_manifest)} tracked files differ "
                  f"from the recorded snapshot")
        if missing:
            detail += f"; {len(missing)} absent from the tree"
        detail += (f". Candidate was {_short(_commit_hash(ident.candidate_commit_id))}"
                   f" on {ident.branch_name}, not pinned")
        ident.resolution_detail = detail
        return

    # --- fact 3: the candidate agrees with that snapshot --------------
    disagreements = _commit_disagrees_with_snapshot(ident.candidate_commit_id)
    if disagreements:
        ident.resolution = HEAD_NOT_SNAPSHOT
        ident.resolution_detail = (
            f"branch head {_short(_commit_hash(ident.candidate_commit_id))} "
            f"disagrees with the current snapshot on {len(disagreements)} "
            f"file(s) (e.g. {', '.join(disagreements[:3])}); the tree matches "
            "the snapshot, so the snapshot is not this commit's state and the "
            "commit is not this tree's revision")
        ident.dirty_files = disagreements[:20]
        return

    ident.resolution = MATCHED
    ident.resolution_detail = (
        f"tree is byte-identical to the recorded snapshot across "
        f"{len(db_manifest)} tracked files, and every file branch head "
        f"{_short(_commit_hash(ident.candidate_commit_id))} touched carries "
        "the content that commit recorded")


# ── Verification helpers ─────────────────────────────────────────────

def _commit_disagrees_with_snapshot(commit_id: int) -> List[str]:
    """Files where this commit and the current snapshot disagree.

    Necessary, not sufficient -- see the module docstring on
    branch-blindness. It is the strongest check the schema supports:
    `vcs_file_states` records a commit's *changes*, so the only thing a
    commit asserts about content is the hash of what it wrote, and this
    asks whether the snapshot still carries exactly that.
    """
    from db_utils import query_all
    rows = query_all("""
        SELECT vfs.file_path     AS path,
               vfs.change_type   AS change_type,
               vfs.content_hash  AS committed_hash,
               fc.content_hash   AS current_hash,
               pf.status         AS status
          FROM vcs_file_states vfs
          LEFT JOIN project_files pf ON pf.id = vfs.file_id
          LEFT JOIN file_contents fc
                 ON fc.file_id = vfs.file_id AND fc.is_current = 1
         WHERE vfs.commit_id = ?
    """, (commit_id,))
    out = []
    for r in rows:
        path = r["path"] or f"file#{r['change_type']}"
        if r["change_type"] == 'deleted':
            # A deletion is satisfied by the file not being active. A
            # still-active row means the deletion was undone after this
            # commit, so the commit does not describe the snapshot.
            if r["status"] == 'active':
                out.append(path)
        elif r["committed_hash"] and r["current_hash"] != r["committed_hash"]:
            out.append(path)
    return sorted(out)


def _checkout_for(project_id: int, tree_path: str) -> Optional[dict]:
    """The active `checkouts` row for this exact directory, or None.

    Exact path match after resolution, deliberately. `checkouts` holds
    one row per directory and `resolve()`'s newest-active-wins fallback
    is the behaviour that makes an unpinned agent adopt someone else's
    tree -- inheriting it here would let a run be attributed to a branch
    whose files it never read.
    """
    from db_utils import query_one
    row = query_one(
        """SELECT id, checkout_path, branch_name, kind, session_id
             FROM checkouts
            WHERE project_id = ? AND is_active = 1 AND checkout_path = ?""",
        (project_id, tree_path))
    if row:
        return row
    # A row may have been written with an unresolved path (a symlinked
    # home, say). One extra comparison on the resolved form, still exact.
    from db_utils import query_all
    for r in query_all(
            """SELECT id, checkout_path, branch_name, kind, session_id
                 FROM checkouts WHERE project_id = ? AND is_active = 1""",
            (project_id,)):
        try:
            if str(Path(r["checkout_path"]).resolve()) == tree_path:
                return r
        except OSError:
            continue
    return None


def _kind_of(checkout_kind: Optional[str]) -> str:
    """`checkouts.kind` in this module's vocabulary.

    The three roles are whatever `CheckoutRepository.classify_path`
    returns -- canonical | edit | scratch -- and that is the authority,
    not this mapping. 'canonical' is renamed to 'published' only because
    it is what the rest of the surface calls that tree; an unrecognised
    kind becomes 'unknown' rather than being guessed into a role, for
    the same reason classify_path refuses to guess 'edit'.
    """
    return {'edit': 'edit', 'canonical': 'published',
            'scratch': 'external'}.get(checkout_kind or '', 'unknown')


# ── Environment ──────────────────────────────────────────────────────

def _environment(project_slug: str,
                 extra: Dict[str, str]) -> Tuple[Dict[str, Any], str, Dict[str, str]]:
    """(inputs, digest, resolved deps).

    An allowlist, not a closure. What is in it is what has been observed
    to change a test outcome: the interpreter (which on NixOS names a
    store path and therefore a whole dependency set), the architecture,
    the resolved `project_test_deps` binaries, the installed templedb
    build, and the environment variables the runner and db_utils read.
    PATH is reduced to a digest -- its value is long and machine-specific
    but which binaries resolve is exactly what it decides.
    """
    import platform
    import shutil

    deps: Dict[str, str] = {}
    try:
        from test_runner import resolve_test_deps
        deps = {k: _realpath(v)
                for k, v in resolve_test_deps(project_slug).items()}
    except Exception as e:
        logger.debug("test deps not resolved for env digest: %s", e)

    env: Dict[str, Any] = {
        "python": _realpath(sys.executable),
        "python_version": sys.version.split()[0],
        "machine": platform.machine(),
        "host": _hostname(),
        "deps": deps,
    }
    try:
        cli = shutil.which("templedb")
        env["templedb_build"] = _realpath(cli) if cli else None
    except Exception:
        env["templedb_build"] = None
    for key in ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[f"env.{key}"] = val
    path = os.environ.get("PATH")
    if path:
        env["env.PATH.sha256"] = hashlib.sha256(path.encode()).hexdigest()
    env.update({f"extra.{k}": v for k, v in extra.items()})

    digest = hashlib.sha256(
        json.dumps(env, sort_keys=True, default=str).encode()).hexdigest()
    return env, digest, deps


# ── Immutable snapshot ───────────────────────────────────────────────

def materialize_snapshot(project_slug: str, dest=None) -> Optional[Path]:
    """Write the recorded snapshot to a fresh read-only tree.

    The stronger half of this module. `capture()` *detects* a dirty or
    mid-run-mutated tree; running from here makes both unreachable --
    nothing else knows the path, and every file is mode 0444 under 0555
    directories.

    Returns the directory, or None if nothing could be written. The
    caller owns cleanup (`chmod -R u+w` first; the tree is read-only by
    design).
    """
    import stat
    import tempfile
    from db_utils import query_all, query_one

    project = query_one("SELECT id FROM projects WHERE slug = ?",
                        (project_slug,))
    if not project:
        logger.warning("cannot snapshot unknown project %s", project_slug)
        return None
    rows = query_all("""
        SELECT pf.file_path AS path, cb.content_text AS text,
               cb.content_blob AS blob
          FROM project_files pf
          JOIN file_contents fc ON fc.file_id = pf.id AND fc.is_current = 1
          JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
         WHERE pf.project_id = ? AND pf.status = 'active'
    """, (project["id"],))
    if not rows:
        logger.warning("no current content to snapshot for %s", project_slug)
        return None

    root = Path(dest) if dest else Path(tempfile.mkdtemp(
        prefix=f"templedb-snapshot-{project_slug}-"))
    written = 0
    for r in rows:
        target = root / r["path"]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if r["blob"] is not None:
                target.write_bytes(r["blob"])
            else:
                target.write_text(r["text"] or "")
            written += 1
        except OSError as e:
            logger.warning("snapshot could not write %s: %s", r["path"], e)
    if not written:
        return None
    # Read-only last, so the walk does not fight its own chmods.
    for path in sorted(root.rglob("*"), reverse=True):
        try:
            path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
                       if path.is_file()
                       else stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP
                       | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        except OSError:
            pass
    logger.debug("snapshot of %s: %d files at %s", project_slug, written, root)
    return root


# ── Small helpers ────────────────────────────────────────────────────

def _digest_manifest(manifest: Dict[str, str]) -> str:
    """sha256 over the sorted manifest.

    `path\\0hash\\n` rather than JSON: the separator cannot occur in
    either field, so no pair of distinct manifests can serialise
    identically, and the format does not change when a json library does.
    """
    h = hashlib.sha256()
    for path in sorted(manifest):
        h.update(path.encode("utf-8"))
        h.update(b"\0")
        h.update(manifest[path].encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _commit_count(project_id: Optional[int]) -> int:
    if project_id is None:
        return 0
    from db_utils import query_one
    row = query_one("SELECT COUNT(*) AS n FROM vcs_commits WHERE project_id = ?",
                    (project_id,))
    return row["n"] if row else 0


def _commit_hash(commit_id: Optional[int]) -> Optional[str]:
    if not commit_id:
        return None
    try:
        from db_utils import query_one
        row = query_one("SELECT commit_hash FROM vcs_commits WHERE id = ?",
                        (commit_id,))
        return row["commit_hash"] if row else None
    except Exception:
        return None


def _realpath(p: Optional[str]) -> Optional[str]:
    if not p:
        return None
    try:
        return str(Path(p).resolve())
    except OSError:
        return p


def _hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return "unknown"


def _now() -> str:
    from db_utils import query_one
    try:
        return query_one("SELECT datetime('now') AS t")["t"]
    except Exception:
        import datetime
        return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _short(h: Optional[str]) -> str:
    return (h or '-')[:12]
