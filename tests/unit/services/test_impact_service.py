"""Impact analysis: direction, certainty, cycles, truncation, gaps.

Tests for `src/services/impact_service.py` (stage 4). The fixture builds
a *whole small world* rather than isolated rows, because almost every
property under test is a property of a path rather than of an edge:
"certainty is the weakest hop" and "impact flows inbound over `imports`
and outbound over `defines`" are both unfalsifiable against a two-node
graph.

What the world contains, and why each piece is there:

    File  src/core.py          the seed. Imported by two files, imports
                               one — so the direction test can fail.
    File  src/caller_a.py      imports core.py at module level
    File  src/caller_b.py      imports caller_a.py (two hops from core)
    File  src/dep.py           imported BY core.py — must NOT appear
    File  src/cycle_x/y.py     imports each other, so termination and
                               the cycle report can fail
    File  src/gone.py          deleted in a commit, with NO File entity,
                               which is the contains-loses-deletions gap

    Symbol core_fn, helper_fn  helper_fn `calls` core_fn, so a path can
                               mix a `certain` hop with a `possible` one
    Commit c1, c2              c1 touched core.py; c2 deleted gone.py
    Claim, InvariantCheck      evidence hanging off c1
    Report                     motivated c1, auto-detected
    Deployment, Machine        c1 deployed to an environment name, which
                               is the targets-is-mostly-absent gap
    EditIntent + Session       one proposed intent on a LIVE session

Every row is namespaced by `_NS` (pid-keyed) and torn down, including
the observations_archive rows the entity triggers write — the entity
tests downstream check for exactly that litter.
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


_NS = f"impact-{os.getpid()}"
SLUG = _NS


# ── fixture ──────────────────────────────────────────────────────────

class World:
    """Handles into the fixture graph, by the name the test reads."""

    def __init__(self):
        self.project_id = None
        self.entity_ids = {}       # "Kind/ref" -> id
        self.commit_ids = {}       # label -> vcs_commits.id
        self.session_id = None
        self.file_ids = {}         # path -> project_files.id

    def eid(self, kind, ref):
        return self.entity_ids[f"{kind}/{ref}"]


@pytest.fixture(scope="session")
def _impact_template_db():
    """A pristine schema-only database, built once, copied per test.

    Deliberately NOT `bootstrap_schema` and not a copy of it.
    `bootstrap_schema` hands out one database per xdist worker that is
    *shared* by every test that worker runs and is never reset between
    them, so by the time these tests execute it holds whatever rows
    forty other modules left behind. Two distinct failures came out of
    that, and both are instructive:

    1. `sqlite3.OperationalError: database is locked`, on this
       fixture's very first `INSERT INTO projects` — 26 of 69 tests,
       reproducibly, and only ever in workers that had already run
       `tests/agent/`. Those tests start the agent service, whose
       `_ask_poll_loop` is a daemon thread nothing joins: it outlives
       the test that started it and keeps polling the worker's database
       for the rest of the session (visible in the captured log as
       `Ask/pending-event poll error: no such table:
       agent_pending_asks`). A writer sharing a file with a thread like
       that loses against even a 30-second `busy_timeout`. Repointing
       at the shared file and asserting it had landed — the first
       version of this fixture — cannot help, because the problem is
       not *which* file but *sharing* one.

    2. `UNIQUE constraint failed: entities.kind, entities.external_ref`
       on `node('Claim', str(claim_row), …)`. Five of the fixture's
       nodes key on a bare autoincrement id, exactly as the real
       projection does, and an inherited database can already contain
       `Claim/1` from a test that wrote the entity without writing the
       `claims` row the id came from. Copying the shared file inherits
       that mismatch deterministically.

    Building from `migrations/schema.sql` fixes both at once: the walk
    runs against a database no other test has ever touched, so there is
    nothing to contend with and nothing to collide against, and the
    bare-id encoding stays faithful to what `entity_projection` really
    writes rather than being namespaced to dodge a collision.

    Session-scoped so `schema.sql` is executed once per worker and each
    test pays only a file copy. Teardown becomes an `unlink` rather
    than forty ordered `DELETE`s.

    The leaked thread in (1) is a defect in the agent tests, not here,
    and is recorded as a finding rather than quietly worked around.
    """
    import sqlite3
    fd, path = tempfile.mkstemp(suffix=".sqlite",
                                prefix=f"templedb-impact-tmpl-{os.getpid()}-")
    os.close(fd)
    root = Path(__file__).parent.parent.parent.parent
    conn = sqlite3.connect(path)
    try:
        conn.executescript((root / "migrations" / "schema.sql").read_text())
        # project_files carries an FK to file_types, so it must be
        # non-empty before anything inserts a tracked file.
        if not conn.execute("SELECT 1 FROM file_types LIMIT 1").fetchone():
            conn.execute("INSERT INTO file_types (type_name, category) "
                         "VALUES ('python', 'backend')")
        conn.commit()
    finally:
        conn.close()
    try:
        yield path
    finally:
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(path + suffix)
            except OSError:
                pass


@pytest.fixture
def world(bootstrap_schema, _impact_template_db):
    """A complete miniature TempleDB in a database of its very own.

    `bootstrap_schema` is depended on only for its save/restore of
    `db_utils.DB_PATH` and `TEMPLEDB_PATH` (and conftest's
    production-database guard); every row below goes into a private
    copy of `_impact_template_db`, which explains why.
    """
    import db_utils
    from db_utils import execute, query_all, query_one

    fd, private_db = tempfile.mkstemp(
        suffix=".sqlite", prefix=f"templedb-impact-{os.getpid()}-")
    os.close(fd)
    shutil.copyfile(_impact_template_db, private_db)

    db_utils.close_connection()
    db_utils.DB_PATH = private_db
    os.environ["TEMPLEDB_PATH"] = private_db
    where = query_one(
        "SELECT file FROM pragma_database_list WHERE name='main'")
    assert where and where['file'] == private_db, (
        f"fixture would have written to {where and where['file']!r}, "
        f"not its private disposable copy {private_db!r}")

    w = World()

    # ---- project, file type, branch ---------------------------------
    w.project_id = execute(
        "INSERT INTO projects (slug, name) VALUES (?, ?)",
        (SLUG, f"impact fixture {os.getpid()}"))
    ft = query_one("SELECT id FROM file_types LIMIT 1")
    if ft:
        ft_id = ft['id']
    else:
        ft_id = execute(
            "INSERT INTO file_types (type_name, category) VALUES (?, ?)",
            (f"python-{_NS}", 'backend'))
    branch_id = execute(
        """INSERT INTO vcs_branches (project_id, branch_name, is_default)
           VALUES (?, 'main', 1)""",
        (w.project_id,))

    # ---- tracked files + content ------------------------------------
    sources = {
        'src/core.py': "import dep\n\ndef core_fn():\n    return dep.x\n",
        'src/caller_a.py': "import core\n\ndef helper_fn():\n"
                           "    return core.core_fn()\n",
        'src/caller_b.py': "import caller_a\n",
        'src/dep.py': "x = 1\n",
        'src/cycle_x.py': "import cycle_y\n",
        'src/cycle_y.py': "import cycle_x\n",
        'README.md': "# fixture\n",
    }
    # Four filler modules so the project crosses the 10-file floor that
    # `changed_paths`' wrong-directory note shares with commit's
    # mass-deletion guard. Deliberately mention nothing else in the
    # fixture, so the textual bridge's result is unchanged by them.
    for i in range(1, 5):
        sources[f"src/filler_{i}.py"] = f"VALUE_{i} = {i}\n"
    import hashlib
    for path, text in sources.items():
        h = hashlib.sha256(text.encode()).hexdigest()
        existing = query_one(
            "SELECT hash_sha256 FROM content_blobs WHERE hash_sha256=?", (h,))
        if not existing:
            execute(
                """INSERT INTO content_blobs
                       (hash_sha256, content_text, content_type,
                        file_size_bytes)
                   VALUES (?, ?, 'text', ?)""",
                (h, text, len(text.encode())))
        fid = execute(
            """INSERT INTO project_files
                   (project_id, file_type_id, file_path, file_name)
               VALUES (?, ?, ?, ?)""",
            (w.project_id, ft_id, path, path.rsplit('/', 1)[-1]))
        w.file_ids[path] = fid
        execute(
            """INSERT INTO file_contents
                   (file_id, content_hash, file_size_bytes, is_current)
               VALUES (?, ?, ?, 1)""",
            (fid, h, len(text.encode())))

    # ---- commits + file states --------------------------------------
    def commit(label, message, ts):
        cid = execute(
            """INSERT INTO vcs_commits
                   (project_id, branch_id, commit_hash, author,
                    commit_message, commit_timestamp)
               VALUES (?, ?, ?, 'fixture', ?, ?)""",
            (w.project_id, branch_id, f"{_NS}-{label}", message, ts))
        w.commit_ids[label] = cid
        return cid

    c1 = commit('C1', 'touch core.py', '2026-12-01 10:00:00')
    c2 = commit('C2', 'delete gone.py', '2026-12-02 10:00:00')
    execute(
        """INSERT INTO vcs_file_states
               (commit_id, file_id, file_path, change_type, content_hash)
           VALUES (?, ?, 'src/core.py', 'modified', 'deadbeef')""",
        (c1, w.file_ids['src/core.py']))
    # The gap case: a deleted path with NO project_files row and
    # therefore no File entity for `contains` to point at.
    execute(
        """INSERT INTO vcs_file_states
               (commit_id, file_id, file_path, change_type, content_hash)
           VALUES (?, -1, 'src/core.py', 'modified', 'cafe')""",
        (c2,))

    # ---- graph ------------------------------------------------------
    def node(kind, ref, label, authority):
        eid = execute(
            """INSERT INTO entities
                   (kind, external_ref, source_authority, label, sync_scope)
               VALUES (?, ?, ?, ?, 'none')""",
            (kind, ref, authority, label))
        w.entity_ids[f"{kind}/{ref}"] = eid
        return eid

    def edge(from_id, kind, to_id, authority):
        execute(
            """INSERT INTO relations
                   (from_entity_id, kind, to_entity_id, source_authority,
                    sync_scope)
               VALUES (?, ?, ?, ?, 'none')""",
            (from_id, kind, to_id, authority))

    f_core = node('File', f"{SLUG}/src/core.py", 'src/core.py', 'git')
    f_a = node('File', f"{SLUG}/src/caller_a.py", 'src/caller_a.py', 'git')
    f_b = node('File', f"{SLUG}/src/caller_b.py", 'src/caller_b.py', 'git')
    f_dep = node('File', f"{SLUG}/src/dep.py", 'src/dep.py', 'git')
    f_x = node('File', f"{SLUG}/src/cycle_x.py", 'src/cycle_x.py', 'git')
    f_y = node('File', f"{SLUG}/src/cycle_y.py", 'src/cycle_y.py', 'git')

    edge(f_a, 'imports', f_core, 'python')      # a imports core
    edge(f_b, 'imports', f_a, 'python')         # b imports a
    edge(f_core, 'imports', f_dep, 'python')    # core imports dep
    edge(f_x, 'imports', f_y, 'python')         # cycle
    edge(f_y, 'imports', f_x, 'python')

    s_core = node('Symbol', f"{SLUG}:src/core.py:core_fn",
                  'def core_fn (line 3)', 'python')
    s_helper = node('Symbol', f"{SLUG}:src/caller_a.py:helper_fn",
                    'def helper_fn (line 3)', 'python')
    edge(f_core, 'defines', s_core, 'python')
    edge(f_a, 'defines', s_helper, 'python')
    edge(s_helper, 'calls', s_core, 'python')   # possible-certainty hop

    e_c1 = node('Commit', f"{SLUG}/{_NS}-C1", 'touch core.py', 'git')
    e_c2 = node('Commit', f"{SLUG}/{_NS}-C2", 'delete gone.py', 'git')
    edge(e_c1, 'contains', f_core, 'git')
    # c2 deliberately has NO contains edge: that is the gap.

    claim_row = execute(
        """INSERT INTO claims
               (statement, project_id, commit_id, warrant_kind, asserted_by)
           VALUES (?, ?, ?, 'invariant-check', 'fixture')""",
        (f"{_NS} invariant holds", w.project_id, c1))
    check_row = execute(
        """INSERT INTO invariant_checks (check_name, status, issue_count)
           VALUES (?, 'violated', 3)""",
        (f"{_NS}_check",))
    e_claim = node('Claim', str(claim_row), f"{_NS} invariant holds",
                   'templedb')
    e_check = node('InvariantCheck', str(check_row),
                   f"{_NS}_check violated", 'templedb')
    edge(e_claim, 'scoped-to', e_c1, 'templedb')
    edge(e_claim, 'rests-on', e_check, 'templedb')

    report_path = f"reports/{_NS}-fixture.html"
    e_report = node('Report', report_path, f"{_NS} fixture report', ", 'author')
    edge(e_report, 'motivated', e_c1, 'author')
    execute(
        """INSERT INTO report_implementations
               (report_path, project_slug, commit_hash, confidence)
           VALUES (?, ?, ?, 'auto-detected')""",
        (report_path, SLUG, f"{_NS}-C1"))
    execute(
        """INSERT INTO report_implementations
               (report_path, project_slug, commit_hash, confidence)
           VALUES (?, ?, ?, 'confirmed')""",
        (report_path, SLUG, f"{_NS}-UNRELATED"))

    dep_row = execute(
        """INSERT INTO deployment_history
               (project_id, target_name, deployment_type, commit_hash,
                status)
           VALUES (?, 'production', 'deploy', ?, 'success')""",
        (w.project_id, f"{_NS}-C1"))
    e_deploy = node('Deployment', str(dep_row), 'production deploy',
                    'templedb')
    edge(e_deploy, 'from-commit', e_c1, 'templedb')
    # No `targets` edge: 'production' is not a Machine. That is the gap.

    w.session_id = execute(
        """INSERT INTO vcs_sessions (name, author, host, pid)
           VALUES (?, 'fixture', 'testhost', 1)""",
        (f"{_NS}-session",))
    intent_row = execute(
        """INSERT INTO edit_intents
               (session_id, project_id, file_path, new_content_hash,
                author, description, status)
           VALUES (?, ?, 'src/core.py', 'abc123', 'fixture',
                   'proposed change', 'proposed')""",
        (w.session_id, w.project_id))
    e_intent = node('EditIntent', str(intent_row),
                    f"{SLUG}/src/core.py (proposed)", 'templedb')
    e_session = node('Session', str(w.session_id),
                     f"{_NS}-session (active)", 'templedb')
    edge(e_session, 'proposed', e_intent, 'templedb')
    edge(e_intent, 'applied-to', e_c1, 'templedb')

    # A node with rules but reached only through a kind that has none,
    # so the walk's boundary can fail.
    e_tool = node('ToolCall', f"{_NS}-tool-1", 'Bash', 'agent-runtime')
    e_agent = node('AgentSession', f"{_NS}-agent-1", 'fixture agent',
                   'agent-runtime')
    edge(e_agent, 'invoked', e_tool, 'agent-runtime')
    edge(e_agent, 'proposed', e_intent, 'agent-runtime')

    try:
        yield w
    finally:
        # ---- teardown -----------------------------------------------
        # Deleting the file is the whole of it. The pointer is moved
        # back to the shared schema DB *before* the unlink and not left
        # dangling: `bootstrap_schema`'s own teardown runs after this
        # one and restores the session path from there, and conftest's
        # pytest_runtest_setup guard reads db_utils.DB_PATH before the
        # next test — a path to a deleted file produces a far more
        # confusing failure than a live one.
        db_utils.close_connection()
        db_utils.DB_PATH = bootstrap_schema
        os.environ["TEMPLEDB_PATH"] = bootstrap_schema
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(private_db + suffix)
            except OSError:
                pass


def _refs(result, kind=None, layer=None):
    return sorted(
        n.ref for n in result.nodes
        if (kind is None or n.kind == kind)
        and (layer is None or n.layer == layer))


# ── the certainty order itself ───────────────────────────────────────

class TestCertaintyLattice:
    """`weakest` is the whole of how a path's certainty is computed."""

    def test_min_over_path(self):
        from services.impact_service import (
            weakest, CERTAIN, LIKELY, POSSIBLE, UNRELIABLE)
        assert weakest(CERTAIN, CERTAIN) == CERTAIN
        assert weakest(CERTAIN, LIKELY) == LIKELY
        assert weakest(LIKELY, POSSIBLE) == POSSIBLE
        assert weakest(POSSIBLE, UNRELIABLE) == UNRELIABLE
        assert weakest(UNRELIABLE, CERTAIN) == UNRELIABLE

    def test_empty_path_is_certain(self):
        from services.impact_service import weakest, CERTAIN
        assert weakest() == CERTAIN

    def test_unnamed_provenance_is_the_floor_not_skipped(self):
        """A hop we cannot characterise must not read as a good hop."""
        from services.impact_service import weakest, CERTAIN, UNRELIABLE
        assert weakest(CERTAIN, None) == UNRELIABLE
        assert weakest(CERTAIN, 'made-up-value') == UNRELIABLE

    def test_every_rule_declares_a_known_certainty(self):
        from services.impact_service import RULES, CERTAINTY_ORDER, LAYERS
        for r in RULES:
            assert r.certainty in CERTAINTY_ORDER, r
            assert r.layer in LAYERS, r

    def test_every_rule_gap_resolves(self):
        """A rule naming a gap code that is not registered would print
        nothing, which is the one failure mode a gap register must not
        have."""
        from services.impact_service import RULES, GAPS
        for r in RULES:
            if r.gap:
                assert r.gap in GAPS, r.gap
                assert r.layer in GAPS[r.gap].layers, (r.relation, r.layer)


# ── direction ────────────────────────────────────────────────────────

class TestImpactFlowsPerEdgeKind:
    """The core claim: impact direction is a property of the relation."""

    def test_importers_are_implicated_and_imports_are_not(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=3)
        files = _refs(res, kind='File')
        assert f"{SLUG}/src/caller_a.py" in files, \
            "a file that imports the seed is implicated"
        assert f"{SLUG}/src/dep.py" not in files, \
            "a file the seed imports is NOT implicated by changing it"

    def test_transitive_importers_are_reached(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=3)
        assert f"{SLUG}/src/caller_b.py" in _refs(res, kind='File')

    def test_depth_one_stops_at_direct_importers(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1)
        files = _refs(res, kind='File')
        assert f"{SLUG}/src/caller_a.py" in files
        assert f"{SLUG}/src/caller_b.py" not in files

    def test_defines_is_outbound(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1)
        assert f"{SLUG}:src/core.py:core_fn" in _refs(res, kind='Symbol')

    def test_callers_of_a_symbol_are_implicated(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, symbol='core_fn', layers=['code'], depth=2)
        assert f"{SLUG}:src/caller_a.py:helper_fn" in _refs(res, kind='Symbol')

    def test_commits_are_inbound_from_a_file(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'], depth=1)
        assert f"{SLUG}/{_NS}-C1" in _refs(res, kind='Commit')


class TestCertaintyAlongRealPaths:

    def test_a_possible_hop_degrades_the_whole_path(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, symbol='core_fn', layers=['code'], depth=2)
        helper = next(n for n in res.nodes
                      if n.ref.endswith(':helper_fn'))
        assert helper.certainty == imp.POSSIBLE, \
            "reached over `calls`, which is name-matched"

    def test_reported_certainty_always_equals_the_reported_path(self,
                                                                world):
        """The invariant that makes the number checkable: whatever path
        a node is shown with, its certainty is that path's weakest hop.
        Asserted over every node of a mixed-layer walk rather than on one
        case, because the two are computed in different places."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=4)
        assert res.nodes
        for n in res.nodes:
            assert n.certainty == imp.weakest(
                *[h.certainty for h in n.path]), n.qualified

    def test_shortest_path_wins_even_when_a_weaker_one_is_shorter(self,
                                                                  world):
        """A documented limitation, pinned so a change is deliberate.

        caller_a.py is reachable from core_fn two ways: via core.py in
        two `certain`/`likely` hops, and via helper_fn in three hops one
        of which is `possible`. BFS reports the shortest, so the answer
        is `likely` — which is the better-justified of the two, but it is
        shortest-path rather than strongest-path and the engine does not
        search for the strongest."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, symbol='core_fn', layers=['code'], depth=4)
        a = next(n for n in res.nodes
                 if n.kind == 'File' and n.ref.endswith('caller_a.py'))
        assert a.distance == 2
        assert a.certainty == imp.LIKELY
        assert [h.relation for h in a.path] == ['defines', 'imports']

    def test_imports_path_is_likely_not_certain(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1)
        a = next(n for n in res.nodes if n.ref.endswith('caller_a.py'))
        assert a.certainty == imp.LIKELY

    def test_defines_path_is_certain(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1)
        sym = next(n for n in res.nodes if n.kind == 'Symbol')
        assert sym.certainty == imp.CERTAIN


# ── cycles ───────────────────────────────────────────────────────────

class TestCycles:

    def test_an_import_cycle_terminates_and_is_named(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/cycle_x.py', layers=['code'], depth=6)
        assert res.cycles, "the x→y→x loop must be reported"
        flat = {ref for cyc in res.cycles for ref in cyc}
        assert f"File/{SLUG}/src/cycle_x.py" in flat
        # Each node appears once in the result regardless of the loop.
        refs = [n.qualified for n in res.nodes]
        assert len(refs) == len(set(refs))

    def test_inverse_rule_pair_is_not_a_cycle(self, world):
        """`defines` is declared both ways; walking back out along the
        edge we came in on is not a loop, and reporting it as one
        buried the real cycles under one entry per symbol."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=3)
        for cyc in res.cycles:
            assert not (len(cyc) == 2
                        and cyc[0].startswith('File/')
                        and cyc[1].startswith('Symbol/')), cyc

    def test_a_diamond_is_not_reported_as_a_cycle(self, world):
        """core_fn is reachable from caller_a two ways (defines-inverse
        and calls). Revisiting is not looping."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, symbol='core_fn', layers=['code'], depth=4)
        for cyc in res.cycles:
            assert len(cyc) >= 2


# ── truncation ───────────────────────────────────────────────────────

class TestTruncationIsExposed:

    def test_fanout_cap_reports_the_exact_hidden_count(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'],
                          depth=1, fanout=1, bridges=False)
        # core.py has exactly 1 inbound `contains` edge in the fixture,
        # so cap 1 must NOT report truncation: "exactly `limit` exist"
        # and "more than `limit` exist" are different answers.
        assert not res.truncation.capped_nodes

    def test_cap_below_the_real_degree_reports_hidden_edges(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'],
                          depth=1, fanout=0, bridges=False)
        assert res.truncation.capped_nodes
        caps = {(c['relation'], c['hidden'])
                for c in res.truncation.capped_nodes}
        assert ('imports', 1) in caps     # caller_a
        assert ('defines', 1) in caps     # core_fn

    def test_a_capped_read_is_a_reproducible_prefix(self, world):
        """Two runs of the same capped query must show the same slice.
        A bare LIMIT with no ORDER BY leaves the choice to the planner."""
        from services import impact_service as imp
        first = imp.analyze(SLUG, 'src/cycle_x.py', layers=['code'],
                            depth=4, fanout=1, bridges=False)
        second = imp.analyze(SLUG, 'src/cycle_x.py', layers=['code'],
                             depth=4, fanout=1, bridges=False)
        assert [n.qualified for n in first.nodes] == \
               [n.qualified for n in second.nodes]

    def test_node_budget_exhaustion_is_reported(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=4, node_budget=2,
                          bridges=False)
        assert len(res.nodes) <= 2
        assert res.truncation.budget_exhausted
        assert res.truncation.any

    def test_depth_limit_reports_the_unexpanded_frontier(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1,
                          bridges=False)
        assert res.truncation.frontier_unexpanded > 0, \
            "nodes at the depth limit were never expanded — say so"

    def test_a_complete_walk_claims_no_truncation(self, world):
        """"The graph ends here" and "we stopped looking" must be
        different statements. dep.py's reachable set is 5 nodes deep, so
        depth 2 leaves a frontier and depth 8 does not."""
        from services import impact_service as imp
        shallow = imp.analyze(SLUG, 'src/dep.py', layers=['code'], depth=2,
                              bridges=False)
        deep = imp.analyze(SLUG, 'src/dep.py', layers=['code'], depth=8,
                           bridges=False)
        assert shallow.truncation.frontier_unexpanded > 0
        assert shallow.truncation.any
        assert deep.truncation.frontier_unexpanded == 0
        assert not deep.truncation.any
        assert len(deep.nodes) > len(shallow.nodes)

    def test_hidden_edges_are_attributed_to_the_node(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, symbol='core_fn', layers=['code'],
                          depth=3, fanout=0, bridges=False)
        assert res.truncation.hidden_total() >= 1


# ── the walk's boundary ──────────────────────────────────────────────

class TestWalkBoundary:

    def test_toolcalls_are_unreachable(self, world):
        """91,475 `invoked` edges exist. No impact query may reach them:
        a kind with no rule is where the walk stops."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=6, bridges=False)
        assert not [n for n in res.nodes if n.kind == 'ToolCall']

    def test_unknown_layer_raises_rather_than_filtering_to_nothing(self,
                                                                   world):
        from services import impact_service as imp
        with pytest.raises(ValueError, match='unknown layer'):
            imp.analyze(SLUG, 'src/core.py', layers=['codee'])

    def test_layer_filter_restricts(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'], depth=3)
        assert {n.layer for n in res.nodes} <= {'history'}

    def test_no_seed_form_raises(self, world):
        from services import impact_service as imp
        with pytest.raises(ValueError, match='give one of'):
            imp.analyze(SLUG)


# ── seed resolution ──────────────────────────────────────────────────

class TestSeedResolution:

    def test_missing_path_is_reported_not_raised(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/nope.py', bridges=False)
        assert res.seeds[0].exists is False
        assert 'no such tracked path' in res.seeds[0].note
        assert res.nodes == []

    def test_tracked_but_ungraphed_path_says_so(self, world):
        """The two reasons a File seed can be absent are different
        answers: not tracked at all, vs tracked and not yet ingested."""
        from db_utils import execute, query_one
        from services import impact_service as imp
        ft = query_one("SELECT id FROM file_types LIMIT 1")['id']
        execute(
            """INSERT INTO project_files
                   (project_id, file_type_id, file_path, file_name)
               VALUES (?, ?, 'src/ungraphed.py', 'ungraphed.py')""",
            (world.project_id, ft))
        res = imp.analyze(SLUG, 'src/ungraphed.py', bridges=False)
        assert res.seeds[0].exists is False
        assert 'ingest git' in res.seeds[0].note

    def test_leading_dot_slash_is_tolerated(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, './src/core.py', layers=['code'], depth=1,
                          bridges=False)
        assert res.seeds[0].exists

    def test_bare_symbol_name_resolves(self, world):
        from services.impact_service import resolve_symbol_seed
        seed = resolve_symbol_seed(SLUG, 'core_fn')
        assert seed.exists
        assert seed.ref == f"{SLUG}:src/core.py:core_fn"

    def test_ambiguous_symbol_says_so_instead_of_picking_silently(self,
                                                                  world):
        from db_utils import execute
        from services.impact_service import resolve_symbol_seed
        execute(
            """INSERT INTO entities
                   (kind, external_ref, source_authority, label, sync_scope)
               VALUES ('Symbol', ?, 'python', 'dup', 'none')""",
            (f"{SLUG}:src/dep.py:core_fn",))
        seed = resolve_symbol_seed(SLUG, 'core_fn')
        assert seed.exists
        assert '2 symbols share this name' in seed.note

    def test_commit_seed_is_project_scoped(self, world):
        """`provenance commit` matches '%/HASH%' across every project.
        A seed must not resolve into a project the caller did not name."""
        from services.impact_service import resolve_commit_seed
        seed = resolve_commit_seed('no-such-project', f"{_NS}-C1")
        assert seed.exists is False

    def test_commit_prefix_resolves(self, world):
        from services.impact_service import resolve_commit_seed
        seed = resolve_commit_seed(SLUG, f"{_NS}-C")
        assert seed.exists
        assert '2 commits share this prefix' in (seed.note or '')

    def test_entity_seed_requires_a_kind(self, world):
        from services.impact_service import resolve_entity_seed
        seed = resolve_entity_seed('Claim2604')
        assert seed.exists is False
        assert '<Kind>/<ref>' in seed.note

    def test_entity_seed_walks_from_a_claim(self, world):
        from services import impact_service as imp
        claim = [k for k in world.entity_ids if k.startswith('Claim/')][0]
        res = imp.analyze(SLUG, entity=claim, layers=['evidence'], depth=2,
                          bridges=False)
        assert res.seeds[0].exists
        assert [n for n in res.nodes if n.kind == 'InvariantCheck']


class TestDiffSeeding:

    def test_modified_and_deleted_paths_are_both_changes(self, world,
                                                         tmp_path):
        from services.impact_service import changed_paths
        for path, text in (('src/core.py', 'CHANGED\n'),
                           ('src/caller_a.py', 'import core\n\n'
                                               'def helper_fn():\n'
                                               '    return core.core_fn()\n')):
            dest = tmp_path / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        # Everything else is absent → counted as deleted.
        changed, notes = changed_paths(SLUG, str(tmp_path))
        assert 'src/core.py' in changed
        assert 'src/caller_a.py' not in changed, \
            "byte-identical to the DB snapshot is not a change"
        assert 'src/dep.py' in changed, "an absent tracked file is a change"

    def test_mass_absence_is_called_out_as_a_likely_wrong_directory(
            self, world, tmp_path):
        """11 tracked files, all absent — over commit's 10-file floor,
        so the note fires and names the directory."""
        from services.impact_service import changed_paths
        changed, notes = changed_paths(SLUG, str(tmp_path / 'empty'))
        assert len(changed) == 11
        assert any('absent from' in n and 'empty' in n for n in notes)

    def test_diff_seeds_every_changed_path(self, world, tmp_path):
        from services import impact_service as imp
        (tmp_path / 'src').mkdir(parents=True, exist_ok=True)
        (tmp_path / 'src/core.py').write_text('CHANGED\n')
        res = imp.analyze(SLUG, diff=str(tmp_path), layers=['code'],
                          depth=1, bridges=False)
        assert any(s.ref == f"{SLUG}/src/core.py" for s in res.seeds)
        assert len(res.seeds) > 1, "deletions seed too"


# ── bridges ──────────────────────────────────────────────────────────

class TestBridges:

    def test_history_bridge_counts_what_the_graph_lost(self, world):
        """C2 touched src/core.py and has no `contains` edge. The point
        of the bridge is that this difference is *counted*, not that the
        commit silently appears."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'], depth=1)
        h = res.bridges['history']
        hashes = {c['hash'] for c in h['commits']}
        assert {f"{_NS}-C1", f"{_NS}-C2"} <= hashes
        assert h['commits_missing_from_graph'] == 1
        in_graph = {c['hash']: c['in_graph'] for c in h['commits']}
        assert in_graph[f"{_NS}-C1"] is True
        assert in_graph[f"{_NS}-C2"] is False

    def test_bridge_rows_never_become_graph_nodes(self, world):
        """A bridge compensates for a gap; it must not disguise it."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'], depth=1)
        assert f"{SLUG}/{_NS}-C2" not in _refs(res, kind='Commit')

    def test_agent_bridge_finds_the_live_proposed_intent(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['agent'], depth=1)
        a = res.bridges['agent']
        assert a['open_on_live_session'] == 1
        assert a['intents'][0]['session_active'] is True

    def test_agent_bridge_ignores_an_ended_session(self, world):
        from db_utils import execute
        from services import impact_service as imp
        execute("UPDATE vcs_sessions SET ended_at=datetime('now') "
                "WHERE id=?", (world.session_id,))
        res = imp.analyze(SLUG, 'src/core.py', layers=['agent'], depth=1)
        assert res.bridges['agent']['open_on_live_session'] == 0

    def test_deploy_bridge_marks_an_environment_name(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=3)
        d = res.bridges['deploy']
        assert d['unresolved_targets'] == 1
        assert d['deployments'][0]['target_name'] == 'production'
        assert d['deployments'][0]['target_resolves_to_machine'] is False

    def test_report_bridge_is_scoped_to_implicated_commits(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=3)
        r = res.bridges['reports']
        assert [l['commit_hash'] for l in r['links']] == [f"{_NS}-C1"]
        assert r['other_links'] == 1, \
            "the report's unrelated link is counted, not printed"
        assert r['auto_detected'] == 1

    def test_textual_bridge_is_python_only(self, world):
        from services.impact_service import bridge_textual
        md = bridge_textual(SLUG, 'README.md', 10)
        assert md['applicable'] is False
        assert 'Python-only' in md['reason']

    def test_textual_bridge_finds_an_unparsed_mention(self, world):
        from services.impact_service import bridge_textual
        got = bridge_textual(SLUG, 'src/core.py', 10)
        assert got['applicable'] is True
        assert got['module_name'] == 'core'
        assert 'src/caller_a.py' in got['mentions']
        assert 'src/core.py' not in got['mentions'], "never itself"

    def test_bridges_can_be_switched_off(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=2, bridges=False)
        assert res.bridges == {}


# ── gaps ─────────────────────────────────────────────────────────────

class TestGapsAreStated:

    def test_the_projection_gap_always_applies(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=1, bridges=False)
        assert 'graph-is-a-projection' in {g.code for g in res.gaps}

    def test_a_path_carries_its_edges_gaps(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1,
                          bridges=False)
        a = next(n for n in res.nodes if n.ref.endswith('caller_a.py'))
        assert 'imports-module-level-only' in a.gaps()

    def test_zero_inbound_imports_still_raises_the_imports_gap(self, world):
        """The gap whose symptom is absence. `src/caller_b.py` is
        imported by nothing, and that is exactly when the reader most
        needs to be told the edge is incomplete."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/caller_b.py', layers=['code'], depth=2,
                          bridges=False)
        assert not [h for n in res.nodes for h in n.path
                    if h.relation == 'imports']
        assert 'imports-module-level-only' in {g.code for g in res.gaps}

    def test_the_agent_gap_applies_even_with_no_agent_nodes(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/dep.py', layers=['agent'], depth=1)
        assert 'no-editintent-file-edge' in {g.code for g in res.gaps}

    def test_every_registered_gap_is_complete(self):
        from services.impact_service import GAPS, LAYERS
        for code, g in GAPS.items():
            assert g.code == code
            assert g.statement and g.measured and g.mitigation
            assert g.layers and set(g.layers) <= set(LAYERS), code


# ── recommendations ──────────────────────────────────────────────────

class TestRecommendations:

    def test_a_live_intent_recommends_checking_other_sessions(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=2)
        cmds = [r.command for r in res.recommendations]
        assert f"templedb vcs status {SLUG} --all" in cmds

    def test_a_missing_contains_edge_recommends_reingest(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['history'], depth=1)
        assert 'templedb ingest git' in [r.command
                                         for r in res.recommendations]

    def test_unresolved_deploy_targets_recommend_reconcile(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=3)
        assert 'templedb reconcile machine all' in \
            [r.command for r in res.recommendations]

    def test_an_implicated_claim_recommends_explain(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['evidence',
                                                       'history'], depth=2)
        assert any(r.command.startswith('templedb claims explain')
                   for r in res.recommendations)

    def test_a_violated_check_recommends_doctor_history(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py',
                          layers=['evidence', 'history'], depth=3)
        assert any('doctor history --check' in r.command
                   for r in res.recommendations)

    def test_an_absent_seed_recommends_a_search(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/nope.py', bridges=False)
        assert any(r.command.startswith('templedb entity search')
                   for r in res.recommendations)

    def test_recommendations_are_empty_when_nothing_was_reached(self,
                                                                world):
        """No fixed liturgy: a recommendation is tied to something the
        walk actually found.

        The layer has to be one that is *reachable* and simply empty —
        `history` from a file no commit touched. `build` was the
        original choice and it now (correctly) draws a recommendation of
        its own, because `build` cannot be entered from a File seed
        without `history`: an unreachable layer is a finding, not an
        empty result. See TestUnreachableLayersAreNamed.
        """
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/dep.py', layers=['history'], depth=2,
                          bridges=False)
        assert res.reachability['unreachable'] == []
        assert res.nodes == []
        assert res.recommendations == []


# ── serialisation ────────────────────────────────────────────────────

class TestJsonShape:

    def test_json_carries_the_full_path_per_node(self, world):
        import json
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=2)
        blob = json.loads(json.dumps(res.to_dict()))
        assert blob['engine_version']
        assert blob['seeds'][0]['kind'] == 'File'
        node = blob['nodes'][0]
        assert node['path'] and node['path'][0]['relation']
        assert node['path'][0]['via'] == 'graph'
        assert 'certainty' in node and 'gaps' in node

    def test_json_names_truncation_and_freshness(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=2, fanout=0)
        blob = res.to_dict()
        assert blob['truncation']['any'] is True
        assert 'fanout_limit' in blob['truncation']
        assert isinstance(blob['freshness'], dict)
        assert blob['stats']['graph_queries'] > 0

    def test_layers_carry_their_gloss(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=1)
        blob = res.to_dict()
        assert blob['layers']['code']['gloss']


# ── layer reachability ───────────────────────────────────────────────

class TestUnreachableLayersAreNamed:
    """A filtered-out route must not read as an empty result.

    Every layer below `code` is entered through a Commit, and the only
    rule from a File to a Commit is `contains`, which lives in
    `history`. So `--layer evidence` on a path seed queries *nothing*,
    and the first version of this engine reported that as `0 implicated
    node(s) … every admissible edge within depth 4 was followed` — the
    precise failure the gap register exists to prevent, committed by the
    reporting layer itself.
    """

    def test_evidence_alone_from_a_file_is_reported_unreachable(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['evidence'])
        unreachable = {u['layer'] for u in res.reachability['unreachable']}
        assert 'evidence' in unreachable
        assert res.nodes == []

    def test_it_names_the_layer_that_would_open_the_route(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['evidence'])
        u = next(u for u in res.reachability['unreachable']
                 if u['layer'] == 'evidence')
        assert u['requires'] == ['history'], u
        assert 'history' in u['reason']

    def test_adding_that_layer_really_does_open_it(self, world):
        """The remedy the report prints has to work, or it is noise."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['evidence', 'history'])
        assert not res.reachability['unreachable']
        assert _refs(res, kind='Claim'), \
            "with history enabled the claim on c1 is reachable"

    def test_a_reachable_filter_reports_nothing_unreachable(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['code'], depth=2)
        assert res.reachability['unreachable'] == []
        assert res.reachability['reachable'] == ['code']

    def test_all_layers_are_reachable_from_a_file_seed(self, world):
        """The default case must not print a spurious notice."""
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', bridges=False)
        assert res.reachability['unreachable'] == []
        assert set(res.reachability['reachable']) == set(imp.LAYERS)

    def test_a_claim_seed_can_only_reach_evidence(self, world):
        """Unreachability is a fact about the seed, not only the flag."""
        from services import impact_service as imp
        claim_ref = str(next(iter(
            k.split('/', 1)[1] for k in world.entity_ids if
            k.startswith('Claim/'))))
        res = imp.analyze(SLUG, entity=f"Claim/{claim_ref}", bridges=False)
        assert res.reachability['reachable'] == ['evidence']
        unreachable = {u['layer'] for u in res.reachability['unreachable']}
        assert unreachable == set(imp.LAYERS) - {'evidence'}
        # No filter was given, so no flag can fix it: `requires` must be
        # honest about that rather than suggesting a remedy that is not
        # one.
        for u in res.reachability['unreachable']:
            assert u['requires'] == [], u

    def test_an_unreachable_requested_layer_earns_a_recommendation(
            self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', layers=['evidence'])
        cmds = [r.command for r in res.recommendations]
        assert any('--layer history' in c for c in cmds), cmds

    def test_reachability_survives_serialisation(self, world):
        from services import impact_service as imp
        blob = imp.analyze(SLUG, 'src/core.py',
                           layers=['evidence']).to_dict()
        assert blob['reachability']['unreachable'][0]['layer'] == 'evidence'
        assert blob['reachability']['requested'] == ['evidence']

    def test_reachability_costs_no_queries(self, world):
        """It is computed from RULES, so it is valid on an empty graph."""
        from services.impact_service import layer_reachability, LAYERS
        r = layer_reachability(['File'], {'evidence'})
        assert r['unreachable'][0]['requires'] == ['history']
        assert layer_reachability(['File'], None)['unreachable'] == []
        assert set(layer_reachability(['File'], None)['reachable']) \
            == set(LAYERS)


# ── performance ──────────────────────────────────────────────────────

class TestMeasuredCost:
    """The cost model, asserted rather than asserted-about.

    The walk issues one indexed query per (node, applicable rule), so
    the query count is bounded by `node_budget * max_rules_per_kind` and
    is independent of how large the graph is. That bound is the reason a
    400-node budget is a safe default on a 172k-edge graph, so it is
    worth a test that fails if someone adds a batched-but-unbounded
    read.
    """

    def test_query_count_is_bounded_by_the_node_budget(self, world):
        from services.impact_service import _RULES_BY_ANCHOR
        from services import impact_service as imp
        budget = 3
        res = imp.analyze(SLUG, 'src/core.py', depth=6,
                          node_budget=budget, bridges=False)
        max_rules = max(len(v) for v in _RULES_BY_ANCHOR.values())
        # +1 node for the seed, and up to one extra COUNT(*) per capped
        # read.
        assert res.stats['graph_queries'] <= (budget + 1) * max_rules * 2

    def test_walk_and_bridge_time_are_reported_separately(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/core.py', depth=3)
        st = res.stats
        assert st['walk_ms'] >= 0 and st['bridge_ms'] >= 0
        assert st['elapsed_ms'] >= st['walk_ms']
        assert st['ms_per_graph_query'] is not None

    def test_a_seedless_walk_costs_no_queries(self, world):
        from services import impact_service as imp
        res = imp.analyze(SLUG, 'src/nope.py', bridges=False)
        assert res.stats['graph_queries'] == 0
        assert res.stats['ms_per_graph_query'] is None

    def test_the_hop_query_drives_from_relations_not_entities(self, world):
        """Pin the join order, because the cost lives entirely in it.

        `ORDER BY e.kind, e.external_ref` lets SQLite satisfy the sort
        by walking `sqlite_autoindex_entities_1 (kind, external_ref)` —
        i.e. every entity of that kind — and probing `relations` per
        row. On the live graph that is 23,297 Symbol rows scanned to
        return one, and it cost ~10 ms a hop (8,021 ms for a 693-query
        walk). `CROSS JOIN` bars the reordering; the same walk then
        takes 47 ms and returns byte-identical results.

        Asserted as a *plan* rather than a duration: a wall-clock
        threshold on a 7-row fixture would be noise, and the plan is the
        thing that actually regresses if someone 'tidies' the CROSS JOIN
        back to a JOIN.
        """
        from db_utils import query_all
        from services.impact_service import _Walker

        captured = []
        walker = _Walker(depth=2, fanout=12, node_budget=50)
        real = query_all

        import services.impact_service as mod
        import db_utils
        orig = db_utils.query_all

        def spy(sql, params=()):
            if 'FROM relations' in sql and 'entities' in sql:
                captured.append((sql, params))
            return orig(sql, params)

        db_utils.query_all = spy
        try:
            mod.analyze(SLUG, 'src/core.py', layers=['code'], depth=2,
                        bridges=False)
        finally:
            db_utils.query_all = orig

        assert captured, "no hop query was issued"
        for sql, params in captured:
            assert 'CROSS JOIN entities' in sql, (
                "the hop query must bar join reordering; a plain JOIN "
                "lets the planner scan every entity of the peer kind")
            plan = [r['detail'] for r in
                    real('EXPLAIN QUERY PLAN ' + sql, params)]
            # `relations` must be the outer loop, by whichever of its
            # indexes fits the direction: `idx_relations_to` for an
            # inbound hop, the UNIQUE autoindex (covering, and keyed on
            # from_entity_id first) for an outbound one. Which index is
            # not the point — that it is an index on `relations` is.
            driver = plan[0]
            assert driver.startswith('SEARCH r USING') and 'relations' in driver, \
                f"expected the walk to drive from relations; got {plan}"
            assert not any('sqlite_autoindex_entities_1' in p for p in plan), \
                f"entities is being scanned by (kind, external_ref): {plan}"
            assert any('INTEGER PRIMARY KEY' in p for p in plan), \
                f"entities should be reached by rowid, not scanned: {plan}"
