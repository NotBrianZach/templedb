"""A test run must not name a revision it did not observe.

`test_runs.commit_id` was filled by `test_runner.resolve_head_commit_id`:

    SELECT id FROM vcs_commits WHERE project_id = ?
     ORDER BY commit_timestamp DESC, id DESC LIMIT 1

-- the newest commit in the project, resolved without reference to the
tree the tests ran against, the branch it was on, the session that owned
it, or whether its files had been edited since. A clean run then
asserted a `tests-all-passed` claim at that commit, so the guess became
the scope of a proposition the system stands behind.

Every test below is a way that guess was wrong, written as the scenario
rather than as a unit of the new code: two agents with two workspaces, a
commit landing mid-run, a dirty tree, a tree outside the registry, two
byte-identical trees, a changed environment, and a slug that resolves to
nothing. Each asserts both halves -- what the new resolution says, and
that a revision is *not* pinned when one was not earned.

Isolated fixtures and the suite's own schema database throughout: the
production database holds 4 test_runs rows, 2 of them pinned by the old
resolver, and those are exactly the legacy rows this work must not
touch.
"""
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))


FILES = {
    "src/alpha.py": "print('alpha')\n",
    "src/beta.py": "print('beta')\n",
    "README.md": "# fixture\n",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _write_tree(root: Path, files=None) -> Path:
    for rel, body in (files or FILES).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return root


class _Result:
    """Minimal stand-in for test_runner.TestResult."""

    def __init__(self, passed=3, failed=0):
        self.passed = passed
        self.failed = failed
        self.errors = [("boom", "detail")] * failed


@pytest.fixture
def fixture_project(bootstrap_schema, tmp_path):
    """A project whose recorded snapshot and on-disk tree agree.

    Builds the whole chain the resolver reads -- project, default
    branch, a commit whose `vcs_file_states` rows carry exactly the
    current content hashes, `project_files` + `file_contents` +
    `content_blobs`, and a `checkouts` row pointing at a real
    directory -- because the thing under test is precisely whether those
    agree, and a mock of any link would assume the answer.
    """
    from db_utils import execute, query_one

    slug = f"exec-ident-{os.getpid()}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ? "
                    "AND branch_name = 'main'", (pid,))['id']
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, commit_timestamp) "
            "VALUES (?, ?, ?, 'test', 'seed', '2026-12-01 00:00:00')",
            (pid, bid, f"IDENT{os.getpid():010X}"))
    cid = query_one("SELECT id FROM vcs_commits WHERE project_id = ? "
                    "AND commit_message = 'seed'", (pid,))['id']
    execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
            (cid, bid))

    ftid = query_one("SELECT id FROM file_types LIMIT 1")['id']
    file_ids = {}
    for rel, body in FILES.items():
        h = _sha(body)
        execute("INSERT OR IGNORE INTO content_blobs "
                "(hash_sha256, content_text, content_type, file_size_bytes) "
                "VALUES (?, ?, 'text', ?)", (h, body, len(body)))
        execute("INSERT INTO project_files "
                "(project_id, file_type_id, file_path, file_name, status) "
                "VALUES (?, ?, ?, ?, 'active')",
                (pid, ftid, rel, rel.rsplit('/', 1)[-1]))
        fid = query_one("SELECT id FROM project_files WHERE project_id = ? "
                        "AND file_path = ?", (pid, rel))['id']
        file_ids[rel] = fid
        execute("INSERT INTO file_contents "
                "(file_id, content_hash, file_size_bytes, line_count, is_current) "
                "VALUES (?, ?, ?, ?, 1)", (fid, h, len(body),
                                           body.count('\n')))
        # The commit asserts exactly what the snapshot holds. This is
        # what makes the head a *verified* candidate rather than a
        # plausible one.
        execute("INSERT INTO vcs_file_states "
                "(commit_id, file_id, file_path, change_type, content_hash) "
                "VALUES (?, ?, ?, 'added', ?)", (cid, fid, rel, h))

    tree = _write_tree(tmp_path / "workspace")
    execute("INSERT INTO checkouts (project_id, checkout_path, branch_name, "
            "kind, is_active) VALUES (?, ?, 'main', 'edit', 1)",
            (pid, str(tree.resolve())))
    ckid = query_one("SELECT id FROM checkouts WHERE project_id = ? "
                     "AND checkout_path = ?",
                     (pid, str(tree.resolve())))['id']

    try:
        yield {"slug": slug, "project_id": pid, "branch_id": bid,
               "commit_id": cid, "tree": tree, "checkout_id": ckid,
               "file_ids": file_ids}
    finally:
        execute("DELETE FROM test_run_identity WHERE project_id = ?", (pid,))
        execute("DELETE FROM test_runs WHERE project_id = ?", (pid,))
        execute("DELETE FROM claim_evidence WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claims WHERE project_id = ?", (pid,))
        execute("DELETE FROM checkouts WHERE project_id = ?", (pid,))
        execute("DELETE FROM vcs_file_states WHERE commit_id IN "
                "(SELECT id FROM vcs_commits WHERE project_id = ?)", (pid,))
        execute("DELETE FROM file_contents WHERE file_id IN "
                "(SELECT id FROM project_files WHERE project_id = ?)", (pid,))
        execute("DELETE FROM project_files WHERE project_id = ?", (pid,))
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL "
                "WHERE project_id = ?", (pid,))
        execute("DELETE FROM vcs_commits WHERE project_id = ?", (pid,))
        execute("DELETE FROM vcs_branches WHERE project_id = ?", (pid,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))


# ── The baseline: a tree that earns its revision ─────────────────────

class TestVerifiedIdentity:

    def test_a_clean_registered_tree_pins_its_branch_head(self, fixture_project):
        from services import execution_identity as ei
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.resolution == ei.MATCHED, ident.resolution_detail
        assert ident.commit_id == fixture_project["commit_id"]
        assert ident.branch_name == 'main'
        assert ident.checkout_id == fixture_project["checkout_id"]
        assert len(ident.manifest) == len(FILES)
        assert ident.tree_digest and len(ident.tree_digest) == 64

    def test_the_digest_is_over_content_not_paths(self, fixture_project,
                                                 tmp_path):
        """Changing one byte must change the identity."""
        from services import execution_identity as ei
        before = ei.capture(fixture_project["slug"],
                            fixture_project["tree"]).tree_digest
        (fixture_project["tree"] / "README.md").write_text("# fixture!\n")
        after = ei.capture(fixture_project["slug"],
                           fixture_project["tree"]).tree_digest
        assert before != after


# ── Never guess from the newest commit ───────────────────────────────

class TestNeverGuessFromNewestCommit:

    def test_a_newer_commit_elsewhere_does_not_become_the_revision(
            self, fixture_project):
        """The original bug, in its simplest form.

        A commit on another branch, newer than this tree's branch head,
        is what `resolve_head_commit_id` returns for the whole project.
        The tree never saw it.
        """
        from db_utils import execute, query_one
        from services import execution_identity as ei
        from test_runner import resolve_head_commit_id

        pid = fixture_project["project_id"]
        execute("INSERT INTO vcs_branches (project_id, branch_name) "
                "VALUES (?, 'other')", (pid,))
        obid = query_one("SELECT id FROM vcs_branches WHERE project_id = ? "
                         "AND branch_name = 'other'", (pid,))['id']
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'other-agent', 'elsewhere', "
                "'2026-12-31 23:59:59')",
                (pid, obid, f"OTHER{os.getpid():010X}"))
        newest = query_one("SELECT id FROM vcs_commits WHERE project_id = ? "
                           "AND commit_message = 'elsewhere'", (pid,))['id']

        assert resolve_head_commit_id(pid) == newest, (
            "fixture does not reproduce the old resolver's answer")

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.commit_id == fixture_project["commit_id"]
        assert ident.commit_id != newest

    def test_the_runner_does_not_resolve_by_newest_commit(self, monkeypatch):
        """The pinning path must not reach the retired resolver at all.

        A behavioural assertion is not enough here: a fallback that fires
        only when capture fails would pass every other test in this file
        and still reintroduce the bug on exactly the runs least able to
        afford it.
        """
        import test_runner

        def _boom(*a, **kw):
            raise AssertionError(
                "run_tests reached resolve_head_commit_id; the pin must come "
                "from a verified execution identity")

        monkeypatch.setattr(test_runner, "resolve_head_commit_id", _boom)

        # Over the AST, not the text: the function's docstring and the
        # comment above the identity capture both name the retired
        # resolver on purpose, and a substring search reads those as
        # calls. What matters is whether anything in `run_tests` or
        # `save_test_run` *invokes* it.
        import ast
        tree = ast.parse(Path(test_runner.__file__).read_text())
        called = set()
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            if fn.name not in ("run_tests", "save_test_run", "capture_identity"):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    called.add(node.func.id)
                elif isinstance(node, ast.Call) and isinstance(node.func,
                                                               ast.Attribute):
                    called.add(node.func.attr)
        assert "resolve_head_commit_id" not in called, sorted(called)


# ── Two agents ───────────────────────────────────────────────────────

class TestTwoAgents:

    def test_each_agent_is_attributed_to_the_tree_it_ran_in(
            self, fixture_project, tmp_path):
        """Two sessions, two workspaces, two branches, one project.

        Agent B commits to its own branch, so B's commit is the newest in
        the project. A's run must still be attributed to A's branch head,
        and B's to B's -- which the old resolver could not do, because it
        returned the same commit for both.
        """
        from db_utils import execute, query_one
        from services import execution_identity as ei

        pid = fixture_project["project_id"]
        execute("INSERT INTO vcs_sessions (name, author, host) "
                "VALUES ('agent-a', 'a', 'h')")
        sid_a = query_one("SELECT id FROM vcs_sessions WHERE name='agent-a'")['id']
        execute("INSERT INTO vcs_sessions (name, author, host) "
                "VALUES ('agent-b', 'b', 'h')")
        sid_b = query_one("SELECT id FROM vcs_sessions WHERE name='agent-b'")['id']
        execute("UPDATE checkouts SET session_id = ? WHERE id = ?",
                (sid_a, fixture_project["checkout_id"]))

        # B's branch, B's newer commit, B's workspace -- identical bytes,
        # because B has not written anything yet.
        execute("INSERT INTO vcs_branches (project_id, branch_name) "
                "VALUES (?, 'feature-b')", (pid,))
        bid_b = query_one("SELECT id FROM vcs_branches WHERE project_id = ? "
                          "AND branch_name = 'feature-b'", (pid,))['id']
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'b', 'b-work', '2026-12-20 00:00:00')",
                (pid, bid_b, f"BWORK{os.getpid():010X}"))
        cid_b = query_one("SELECT id FROM vcs_commits WHERE project_id = ? "
                          "AND commit_message = 'b-work'", (pid,))['id']
        execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
                (cid_b, bid_b))
        for rel, fid in fixture_project["file_ids"].items():
            execute("INSERT INTO vcs_file_states (commit_id, file_id, "
                    "file_path, change_type, content_hash) "
                    "VALUES (?, ?, ?, 'unmodified', ?)",
                    (cid_b, fid, rel, _sha(FILES[rel])))
        tree_b = _write_tree(tmp_path / "workspace-b")
        execute("INSERT INTO checkouts (project_id, checkout_path, "
                "branch_name, kind, is_active, session_id) "
                "VALUES (?, ?, 'feature-b', 'edit', 1, ?)",
                (pid, str(tree_b.resolve()), sid_b))

        ident_a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        ident_b = ei.capture(fixture_project["slug"], tree_b)

        assert ident_a.commit_id == fixture_project["commit_id"]
        assert ident_b.commit_id == cid_b
        assert ident_a.commit_id != ident_b.commit_id
        assert (ident_a.session_id, ident_b.session_id) == (sid_a, sid_b)
        assert ident_a.branch_name == 'main'
        assert ident_b.branch_name == 'feature-b'

    def test_one_agents_edits_do_not_unpin_the_other(self, fixture_project,
                                                     tmp_path):
        """B writing into B's tree says nothing about A's."""
        from db_utils import execute
        from services import execution_identity as ei

        tree_b = _write_tree(tmp_path / "workspace-b2")
        (tree_b / "src/alpha.py").write_text("print('b edited this')\n")
        execute("INSERT INTO checkouts (project_id, checkout_path, "
                "branch_name, kind, is_active) "
                "VALUES (?, ?, 'main', 'edit', 1)",
                (fixture_project["project_id"], str(tree_b.resolve())))

        a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        b = ei.capture(fixture_project["slug"], tree_b)
        assert a.resolution == ei.MATCHED
        assert b.resolution == ei.DIRTY
        assert b.commit_id is None
        assert "src/alpha.py" in b.dirty_files


# ── A commit landing mid-run ─────────────────────────────────────────

class TestMidRunCommit:

    def test_a_commit_during_the_run_does_not_move_the_pin(
            self, fixture_project):
        """The race that motivated resolving before the suite.

        Under `pytest -n 8` the old read happened 40-120s after the
        tests started, so anything landing in that window became the
        revision. Here the window is explicit: capture, commit, verify.
        """
        from db_utils import execute, query_one
        from services import execution_identity as ei

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        pinned_before = ident.commit_id
        assert pinned_before == fixture_project["commit_id"]

        pid = fixture_project["project_id"]
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'other-agent', 'landed mid-run', "
                "'2026-12-30 12:00:00')",
                (pid, fixture_project["branch_id"], f"MIDRN{os.getpid():010X}"))
        mid = query_one("SELECT id FROM vcs_commits WHERE project_id = ? "
                        "AND commit_message = 'landed mid-run'", (pid,))['id']

        ident.verify()

        assert ident.commit_id == pinned_before, (
            "the pin moved to a commit the run never saw")
        assert ident.commit_id != mid
        assert ident.concurrent_commits == 1, (
            "a commit landed in the window and nothing recorded it")
        assert ident.resolution == ei.MATCHED

    def test_an_edit_during_the_run_drops_the_pin(self, fixture_project):
        """A commit changes the database; an edit changes the bytes.

        Only the second one invalidates the run, and the verdict has to
        move rather than being recorded as a caveat next to a pin.
        """
        from services import execution_identity as ei

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.resolution == ei.MATCHED
        (fixture_project["tree"] / "src/beta.py").write_text("print('mid')\n")
        ident.verify()

        assert ident.resolution == ei.MUTATED
        assert ident.commit_id is None
        assert ident.tree_digest_after != ident.tree_digest
        assert 'matched-commit' in (ident.resolution_detail or ''), (
            "the demotion must say what it was demoted from")

    def test_a_revert_within_the_run_escapes_detection(self, fixture_project):
        """The documented blind spot, asserted so it stays documented.

        Two digest reads cannot see a change that was undone between
        them. This test exists to make the limitation a fact of record
        rather than a sentence in a docstring -- if someone later adds a
        filesystem watch, it should fail and be deleted.
        """
        from services import execution_identity as ei

        f = fixture_project["tree"] / "src/beta.py"
        original = f.read_text()
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        f.write_text("print('transient')\n")
        f.write_text(original)
        ident.verify()

        assert ident.resolution == ei.MATCHED
        assert ident.tree_digest_after == ident.tree_digest


# ── Dirty, detached, equivalent ──────────────────────────────────────

class TestTreeShapes:

    def test_a_dirty_tree_is_recorded_and_unpinned(self, fixture_project):
        from services import execution_identity as ei
        (fixture_project["tree"] / "src/alpha.py").write_text("print('wip')\n")
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])

        assert ident.resolution == ei.DIRTY
        assert ident.commit_id is None
        assert ident.dirty_files == ["src/alpha.py"]
        # The candidate is kept for diagnosis even though it is not used.
        assert ident.candidate_commit_id == fixture_project["commit_id"]
        assert "not pinned" in ident.resolution_detail

    def test_a_missing_file_makes_the_tree_dirty(self, fixture_project):
        """Absent is not clean. A tree short of a tracked file is not the
        snapshot, whatever the remaining files say."""
        from services import execution_identity as ei
        (fixture_project["tree"] / "README.md").unlink()
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.resolution == ei.DIRTY
        assert ident.commit_id is None
        assert "absent from the tree" in ident.resolution_detail

    def test_a_detached_tree_resolves_to_nothing(self, fixture_project,
                                                 tmp_path):
        """A directory outside the checkouts registry.

        `templedb test` can hand the runner an FHS deployment dir or a
        `repo_url` path, neither of which need a `checkouts` row. The
        bytes may be perfect; there is still no branch to name them by,
        and inheriting `resolve()`'s newest-active-tree fallback would
        attribute the run to a branch it never read.
        """
        from services import execution_identity as ei
        detached = _write_tree(tmp_path / "detached")
        ident = ei.capture(fixture_project["slug"], detached)

        assert ident.resolution == ei.UNTRACKED_TREE
        assert ident.commit_id is None
        assert ident.tree_kind == 'external'
        # Byte-perfect and still unpinned -- that is the point.
        assert ident.dirty_files == []

    def test_equivalent_trees_share_one_identity(self, fixture_project,
                                                 tmp_path):
        """Two directories, identical bytes, one revision-identity."""
        from db_utils import execute
        from services import execution_identity as ei

        twin = _write_tree(tmp_path / "twin")
        execute("INSERT INTO checkouts (project_id, checkout_path, "
                "branch_name, kind, is_active) "
                "VALUES (?, ?, 'main', 'edit', 1)",
                (fixture_project["project_id"], str(twin.resolve())))

        a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        b = ei.capture(fixture_project["slug"], twin)

        assert a.tree_digest == b.tree_digest
        assert a.commit_id == b.commit_id == fixture_project["commit_id"]
        assert a.tree_path != b.tree_path, "tree_path is provenance, not identity"

    def test_a_head_that_disagrees_with_the_snapshot_is_refused(
            self, fixture_project):
        """The branch head's known defect, rendered harmless.

        `update_branch_head_on_commit` advances the head on every insert,
        including a session-private commit, so the head can name a
        revision the shared snapshot never had. A content check refuses
        it instead of trusting it for being the head.
        """
        from db_utils import execute, query_one
        from services import execution_identity as ei

        pid = fixture_project["project_id"]
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'private', 'private tip', "
                "'2026-12-25 00:00:00')",
                (pid, fixture_project["branch_id"], f"PRIVT{os.getpid():010X}"))
        priv = query_one("SELECT id FROM vcs_commits WHERE project_id = ? "
                         "AND commit_message = 'private tip'", (pid,))['id']
        # It wrote content nothing in the snapshot carries.
        execute("INSERT INTO vcs_file_states (commit_id, file_id, file_path, "
                "change_type, content_hash) VALUES (?, ?, ?, 'modified', ?)",
                (priv, fixture_project["file_ids"]["src/alpha.py"],
                 "src/alpha.py", _sha("print('never landed')\n")))
        execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
                (priv, fixture_project["branch_id"]))

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.resolution == ei.HEAD_NOT_SNAPSHOT
        assert ident.commit_id is None
        assert "src/alpha.py" in (ident.resolution_detail or '')


# ── Environment ──────────────────────────────────────────────────────

class TestEnvironment:

    def test_a_changed_environment_changes_the_digest(self, fixture_project,
                                                      monkeypatch):
        from services import execution_identity as ei
        monkeypatch.delenv("TEMPLEDB_DEV_MODE", raising=False)
        a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        monkeypatch.setenv("TEMPLEDB_DEV_MODE", "1")
        b = ei.capture(fixture_project["slug"], fixture_project["tree"])

        assert a.tree_digest == b.tree_digest, "the tree did not change"
        assert a.env_digest != b.env_digest, (
            "running under a different TEMPLEDB_DEV_MODE is a different "
            "execution and must not hash the same")
        assert json.loads(json.dumps(b.env))["env.TEMPLEDB_DEV_MODE"] == "1"

    def test_an_irrelevant_variable_does_not_change_the_digest(
            self, fixture_project, monkeypatch):
        """The allowlist has to actually exclude things, or the digest is
        noise and two runs are never comparable."""
        from services import execution_identity as ei
        a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        monkeypatch.setenv("SOME_UNRELATED_THING", "x")
        b = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert a.env_digest == b.env_digest

    def test_two_runs_differing_only_in_environment_keep_both_records(
            self, fixture_project, monkeypatch):
        """One claim, two pieces of evidence.

        The claim's statement is scoped by host and tree, so a changed
        environment is a re-observation of the same proposition -- but
        each run keeps its own identity row, so the conditions of both
        stay recoverable through claim_evidence rather than being
        overwritten by the later upsert.
        """
        from db_utils import query_all
        from test_runner import save_test_run
        from services import execution_identity as ei

        monkeypatch.delenv("TEMPLEDB_DEV_MODE", raising=False)
        first = ei.capture(fixture_project["slug"], fixture_project["tree"])
        first.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "", identity=first)

        monkeypatch.setenv("TEMPLEDB_DEV_MODE", "1")
        second = ei.capture(fixture_project["slug"], fixture_project["tree"])
        second.verify()
        save_test_run(fixture_project["slug"], _Result(), 11, "", identity=second)

        claims = query_all("SELECT id, inputs_json FROM claims WHERE "
                           "project_id = ? AND warrant_kind = 'tests-all-passed'",
                           (fixture_project["project_id"],))
        assert len(claims) == 1, "same host, same tree, same count: one claim"
        evidence = query_all(
            "SELECT evidence_ref FROM claim_evidence WHERE claim_id = ? "
            "AND role = 'supports'", (claims[0]['id'],))
        assert len(evidence) == 2, "each run is its own observation"
        digests = {r['env_digest'] for r in query_all(
            "SELECT env_digest FROM test_run_identity WHERE project_id = ?",
            (fixture_project["project_id"],))}
        assert len(digests) == 2, (
            "both environments must stay recoverable from the evidence")


# ── Unresolved identity ──────────────────────────────────────────────

class TestUnresolvedIdentity:

    def test_an_unknown_project_resolves_to_unresolved_not_a_crash(
            self, bootstrap_schema, tmp_path):
        from services import execution_identity as ei
        ident = ei.capture("no-such-project-anywhere", _write_tree(tmp_path / "t"))
        assert ident.resolution == ei.UNRESOLVED
        assert ident.commit_id is None
        assert "no projects row" in ident.resolution_detail

    def test_a_branch_with_no_head_is_no_commits_not_unresolved(
            self, fixture_project):
        """Three ways to have no revision, and they are not the same fact.

        'no-commits' means the tree may be exactly right and there is
        simply nothing to name it by; 'unresolved' means we could not
        work out the answer. Collapsing them is how a missing fact gets
        read as a known absence.
        """
        from db_utils import execute
        from services import execution_identity as ei
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (fixture_project["branch_id"],))
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        assert ident.resolution == ei.NO_COMMITS
        assert ident.commit_id is None

    def test_an_unresolved_run_is_still_recorded_without_a_claim(
            self, fixture_project, tmp_path):
        """The whole point of separating the row from the claim."""
        from db_utils import query_all, query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        detached = _write_tree(tmp_path / "detached2")
        ident = ei.capture(fixture_project["slug"], detached)
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 42, "out",
                      identity=ident)

        run = query_one("SELECT * FROM test_runs WHERE project_id = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (fixture_project["project_id"],))
        assert run is not None, "the observation was discarded"
        assert run['commit_id'] is None
        assert run['passed'] == 3
        identity_row = query_one(
            "SELECT * FROM test_run_identity WHERE test_run_id = ?",
            (run['id'],))
        assert identity_row['resolution'] == 'untracked-tree'
        assert identity_row['tree_digest'] == ident.tree_digest
        assert query_all(
            "SELECT id FROM claims WHERE project_id = ? AND "
            "warrant_kind = 'tests-all-passed'",
            (fixture_project["project_id"],)) == []

    def test_a_caller_passed_commit_id_never_founds_a_claim(
            self, fixture_project):
        """The compatibility parameter must not be a back door.

        `commit_id=` is kept for callers predating this work, and a
        caller that resolved HEAD before its own suite has a real if
        weaker observation. What it does not have is a statement about
        the bytes, so it records a pinned row and no claim.
        """
        from db_utils import query_all, query_one
        from test_runner import save_test_run

        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      commit_id=fixture_project["commit_id"])
        run = query_one("SELECT * FROM test_runs WHERE project_id = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (fixture_project["project_id"],))
        assert run['commit_id'] == fixture_project["commit_id"]
        assert query_all("SELECT id FROM claims WHERE project_id = ?",
                         (fixture_project["project_id"],)) == []


# ── Claims ───────────────────────────────────────────────────────────

class TestClaims:

    def test_a_verified_clean_run_asserts_a_scoped_claim(self,
                                                         fixture_project):
        from db_utils import query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=ident)

        claim = query_one(
            "SELECT * FROM claims WHERE project_id = ? AND "
            "warrant_kind = 'tests-all-passed'",
            (fixture_project["project_id"],))
        assert claim is not None
        assert claim['commit_id'] == fixture_project["commit_id"]
        assert claim['host_name'] == ident.host_name
        # inputs_json is SCOPE, not provenance (migration 165 made it
        # identity-bearing; see ExecutionIdentity.claim_inputs). It
        # carries the full tree digest and nothing that merely describes
        # one observation -- env_digest, resolution and session_id would
        # each mint a separate claim for the same proposition.
        inputs = json.loads(claim['inputs_json'])
        assert inputs == {"tree_digest": ident.tree_digest}

        # The dropped conditions stay recoverable, per-run, through the
        # evidence join claim_inputs' docstring points at.
        identity_row = query_one(
            "SELECT env_digest, resolution FROM test_run_identity "
            "WHERE project_id = ?", (fixture_project["project_id"],))
        assert identity_row['env_digest'] == ident.env_digest
        assert identity_row['resolution'] == 'matched-commit'

        # Host and tree are in the statement too. That predates 165 and
        # stays: they genuinely make it a different proposition, and the
        # statement is what a human reads.
        assert ident.host_name in claim['statement']
        assert ident.tree_digest[:12] in claim['statement']

    def test_two_hosts_at_one_revision_do_not_collapse(self, fixture_project):
        """The UNIQUE-key collision the old statement wording caused."""
        from db_utils import query_all
        from test_runner import save_test_run
        from services import execution_identity as ei

        a = ei.capture(fixture_project["slug"], fixture_project["tree"])
        a.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "", identity=a)

        b = ei.capture(fixture_project["slug"], fixture_project["tree"])
        b.verify()
        b.host_name = "some-other-box"
        save_test_run(fixture_project["slug"], _Result(), 10, "", identity=b)

        rows = query_all(
            "SELECT host_name FROM claims WHERE project_id = ? AND "
            "warrant_kind = 'tests-all-passed'",
            (fixture_project["project_id"],))
        assert len(rows) == 2
        assert {r['host_name'] for r in rows} == {a.host_name,
                                                  "some-other-box"}

    def test_a_verified_failing_run_undercuts_the_passing_claim(
            self, fixture_project):
        """The asymmetry this producer still had after the defeater work.

        `undercut_claim` matches on the exact statement, and the runner's
        statement embeds the test count, so a red run at the same
        revision had no claim to find. Keyed on warrant_kind it does.
        """
        from db_utils import query_all, query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        green = ei.capture(fixture_project["slug"], fixture_project["tree"])
        green.verify()
        save_test_run(fixture_project["slug"], _Result(passed=3, failed=0),
                      10, "", identity=green)
        claim = query_one(
            "SELECT id FROM claims WHERE project_id = ? AND "
            "warrant_kind = 'tests-all-passed'",
            (fixture_project["project_id"],))
        assert claim is not None

        red = ei.capture(fixture_project["slug"], fixture_project["tree"])
        red.verify()
        save_test_run(fixture_project["slug"], _Result(passed=2, failed=1),
                      10, "", identity=red)

        under = query_all(
            "SELECT * FROM claim_evidence WHERE claim_id = ? AND "
            "role = 'undercuts'", (claim['id'],))
        assert under, "the failing run left the claim standing"
        assert query_one(
            "SELECT * FROM claims WHERE id = ?", (claim['id'],)) is not None, (
            "the claim must be defeated, not deleted: it was true earlier at "
            "this revision and that history is what the table keeps")

    def test_an_unverified_failing_run_does_not_undercut(self,
                                                         fixture_project):
        """A red run against a dirty tree says nothing about the commit.

        Defeating a claim with it would be the same unearned attribution
        in the other direction.
        """
        from db_utils import query_all, query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        green = ei.capture(fixture_project["slug"], fixture_project["tree"])
        green.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=green)
        claim = query_one(
            "SELECT id FROM claims WHERE project_id = ? AND "
            "warrant_kind = 'tests-all-passed'",
            (fixture_project["project_id"],))

        (fixture_project["tree"] / "src/alpha.py").write_text("print('wip')\n")
        red = ei.capture(fixture_project["slug"], fixture_project["tree"])
        red.verify()
        assert red.commit_id is None
        save_test_run(fixture_project["slug"], _Result(passed=2, failed=1),
                      10, "", identity=red)

        assert query_all(
            "SELECT * FROM claim_evidence WHERE claim_id = ? AND "
            "role = 'undercuts'", (claim['id'],)) == []


# ── Doctor ───────────────────────────────────────────────────────────

class TestDoctorAlignment:

    @pytest.fixture
    def cmd(self, bootstrap_schema):
        from cli.commands.entity import EntityCommands
        return EntityCommands()

    def test_a_verified_run_is_green(self, fixture_project, cmd):
        from test_runner import save_test_run
        from services import execution_identity as ei
        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=ident)
        assert cmd._check_test_claims_rest_on_verified_runs() == []

    def test_a_pin_without_a_verdict_is_flagged(self, fixture_project, cmd):
        """The shape only reachable by writing test_runs directly."""
        from db_utils import execute, query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        detached_tree = fixture_project["tree"]
        (detached_tree / "src/alpha.py").write_text("print('wip')\n")
        ident = ei.capture(fixture_project["slug"], detached_tree)
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=ident)
        run = query_one("SELECT id FROM test_runs WHERE project_id = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (fixture_project["project_id"],))
        # Someone pins it anyway.
        execute("UPDATE test_runs SET commit_id = ? WHERE id = ?",
                (fixture_project["commit_id"], run['id']))

        issues = cmd._check_test_claims_rest_on_verified_runs()
        assert any(f"test_runs#{run['id']}" in i and 'dirty' in i
                   for i in issues), issues

    def test_legacy_rows_are_not_judged(self, fixture_project, cmd):
        """A pre-158 row has no identity because nothing captured one.

        Judging it would make this check a permanent red reporting one
        migration, which is the failure mode the baseline tables exist to
        escape.
        """
        from db_utils import execute, query_one
        execute("INSERT INTO test_runs (project_id, commit_id, total_tests, "
                "passed, failed) VALUES (?, ?, 5, 5, 0)",
                (fixture_project["project_id"], fixture_project["commit_id"]))
        run = query_one("SELECT id FROM test_runs WHERE project_id = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (fixture_project["project_id"],))
        assert cmd._check_test_claims_rest_on_verified_runs() == []
        row = query_one("SELECT revision_confidence FROM test_run_evidence "
                        "WHERE test_run_id = ?", (run['id'],))
        assert row['revision_confidence'] == 'legacy', (
            "'legacy' and 'unresolved' are different facts")

    def test_the_check_is_in_the_roster(self, cmd):
        assert 'test_claims_rest_on_verified_runs' in cmd.CHECK_NAMES


# ── Immutable snapshot ───────────────────────────────────────────────

class TestImmutableSnapshot:

    def test_a_materialized_snapshot_is_read_only_and_verified(
            self, fixture_project, tmp_path):
        import stat
        from services import execution_identity as ei

        root = ei.materialize_snapshot(fixture_project["slug"],
                                       dest=tmp_path / "snap")
        assert root is not None
        try:
            for rel, body in FILES.items():
                f = root / rel
                assert f.read_text() == body
                assert not (f.stat().st_mode & stat.S_IWUSR), (
                    "a snapshot that can be written to is not a snapshot")

            ident = ei.capture(fixture_project["slug"], root,
                               tree_kind='snapshot')
            assert ident.resolution == ei.MATCHED
            assert ident.commit_id == fixture_project["commit_id"]
            assert ident.tree_kind == 'snapshot'
        finally:
            for p in sorted(root.rglob("*"), reverse=True):
                p.chmod(p.stat().st_mode | stat.S_IWUSR)

    def test_declaring_snapshot_cannot_manufacture_a_match(
            self, fixture_project, tmp_path):
        """The label asserts provenance, not correctness.

        A caller mislabelling an arbitrary directory still gets a verdict
        about that directory's actual bytes.
        """
        from services import execution_identity as ei
        liar = _write_tree(tmp_path / "liar")
        (liar / "src/beta.py").write_text("print('not the snapshot')\n")
        ident = ei.capture(fixture_project["slug"], liar,
                           tree_kind='snapshot')
        assert ident.resolution == ei.DIRTY
        assert ident.commit_id is None


# ── Persistence ──────────────────────────────────────────────────────

class TestPersistence:

    def test_the_identity_row_reconstructs_the_tree(self, fixture_project):
        """The manifest is stored so identity outlives the directory."""
        from db_utils import query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=ident)
        row = query_one("SELECT * FROM test_run_identity WHERE project_id = ? "
                        "ORDER BY test_run_id DESC LIMIT 1",
                        (fixture_project["project_id"],))
        manifest = json.loads(row['manifest_json'])
        assert manifest == {rel: _sha(body) for rel, body in FILES.items()}
        assert row['file_count'] == len(FILES)
        assert row['manifest_truncated'] == 0
        assert row['verified_at'] is not None
        assert json.loads(row['env_json'])['host'] == ident.host_name

    def test_the_evidence_view_separates_confidence_from_revision(
            self, fixture_project):
        from db_utils import query_one
        from test_runner import save_test_run
        from services import execution_identity as ei

        ident = ei.capture(fixture_project["slug"], fixture_project["tree"])
        ident.verify()
        save_test_run(fixture_project["slug"], _Result(), 10, "",
                      identity=ident)
        row = query_one("SELECT * FROM test_run_evidence WHERE project_slug = ? "
                        "ORDER BY test_run_id DESC LIMIT 1",
                        (fixture_project["slug"],))
        assert row['revision_confidence'] == 'matched-commit'
        assert row['revision'] is not None
        assert row['tree_digest'] == ident.tree_digest
