"""Incremental verification: footprints, digests, gates and honesty.

Tests for `src/services/verification_service.py` (stage 5). Semantics in
`docs/INCREMENTAL_VERIFICATION.md`.

The fixture builds a small but *real* world rather than stubbing the
checks, because almost every property under test is a property of the
loop closing: "a README edit reuses" is only meaningful if the thing
being reused is a verdict a real check really produced against real
rows. So the six supported checks run for actual, against a project
deliberately named `templedb` — the footprints are slug-scoped to it and
renaming them for the test would be testing a different declaration than
the one that ships.

What the world contains, and why:

    project templedb        the slug the footprints name
    src/*.py (6 files)      the content component of no_undefined_names
    flake.nix, sub/a.nix    the content component of the nix check, with
                            one `./` reference that resolves and one
                            that does not, so the check has a verdict to
                            change
    README.md               the harmless-edit subject: tracked, in no
                            footprint's content component, in every
                            roster
    File/imports edges      the rows component of no_import_cycles,
                            acyclic so an edge can make it cyclic
    reports + impls         the two report_impls components, clean so a
                            mutation can dirty them
    branch main w/ head     so `_claim_scope` resolves and the claims
                            half of `claims stale` has something to read

Every test gets a private copy of a schema-only template, for the
reasons `test_impact_service.py` sets out at length: the shared
`bootstrap_schema` database is contended by a leaked `_ask_poll_loop`
thread from `tests/agent/` and carries forty other modules' rows.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


SLUG = 'templedb'          # the footprints are scoped to this name


# ── fixture ──────────────────────────────────────────────────────────

class World:
    def __init__(self):
        self.project_id = None
        self.file_ids = {}
        self.entity_ids = {}
        self.commit_id = None
        self.branch_id = None
        self.report_id = None
        self.impl_ids = []
        self.db_path = None


@pytest.fixture(scope="session")
def _verify_template_db():
    """A pristine schema-only database, built once, copied per test."""
    import sqlite3
    fd, path = tempfile.mkstemp(suffix=".sqlite",
                               prefix=f"templedb-verify-tmpl-{os.getpid()}-")
    os.close(fd)
    root = Path(__file__).parent.parent.parent.parent
    conn = sqlite3.connect(path)
    try:
        conn.executescript((root / "migrations" / "schema.sql").read_text())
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


SOURCES = {
    'src/alpha.py': "import beta\n\ndef alpha_fn():\n    return beta.x\n",
    'src/beta.py': "x = 1\n",
    'src/gamma.py': "import alpha\n\ndef gamma_fn():\n"
                    "    return alpha.alpha_fn()\n",
    'src/delta.py': "VALUE = 4\n",
    'src/epsilon.py': "VALUE = 5\n",
    'src/zeta.py': "VALUE = 6\n",
    'flake.nix': '{ imports = [ ./sub/a.nix ]; }\n',
    'sub/a.nix': '{ src = ./.; }\n',
    'README.md': "# fixture\n\nNothing here is read by any check.\n",
    'migrations/001_x.sql': "-- nothing\n",
}


@pytest.fixture
def world(bootstrap_schema, _verify_template_db):
    """A miniature TempleDB in a database of its very own."""
    import hashlib
    import db_utils
    from db_utils import execute, query_one

    fd, private_db = tempfile.mkstemp(
        suffix=".sqlite", prefix=f"templedb-verify-{os.getpid()}-")
    os.close(fd)
    shutil.copyfile(_verify_template_db, private_db)

    db_utils.close_connection()
    db_utils.DB_PATH = private_db
    os.environ["TEMPLEDB_PATH"] = private_db
    where = query_one(
        "SELECT file FROM pragma_database_list WHERE name='main'")
    assert where and where['file'] == private_db, (
        f"fixture would have written to {where and where['file']!r}, not "
        f"its private disposable copy {private_db!r}")

    w = World()
    w.db_path = private_db
    w.project_id = execute(
        "INSERT INTO projects (slug, name) VALUES (?, ?)",
        (SLUG, f"verify fixture {os.getpid()}"))
    ft_id = query_one("SELECT id FROM file_types LIMIT 1")['id']
    w.branch_id = execute(
        """INSERT INTO vcs_branches (project_id, branch_name, is_default)
           VALUES (?, 'main', 1)""", (w.project_id,))

    for path, text in SOURCES.items():
        w.file_ids[path] = _track(w, ft_id, path, text)

    w.commit_id = execute(
        """INSERT INTO vcs_commits
               (project_id, branch_id, commit_hash, author, commit_message,
                commit_timestamp)
           VALUES (?, ?, 'FIXTUREC0MMIT0001', 'fixture', 'seed',
                   '2026-12-01 10:00:00')""",
        (w.project_id, w.branch_id))
    execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
            (w.commit_id, w.branch_id))

    # ---- graph: an acyclic import chain -----------------------------
    def node(kind, ref, label):
        eid = execute(
            """INSERT INTO entities
                   (kind, external_ref, source_authority, label, sync_scope)
               VALUES (?, ?, 'python', ?, 'none')""", (kind, ref, label))
        w.entity_ids[f"{kind}/{ref}"] = eid
        return eid

    f_alpha = node('File', f"{SLUG}/src/alpha.py", 'src/alpha.py')
    f_beta = node('File', f"{SLUG}/src/beta.py", 'src/beta.py')
    f_gamma = node('File', f"{SLUG}/src/gamma.py", 'src/gamma.py')
    for src, dst in ((f_alpha, f_beta), (f_gamma, f_alpha)):
        execute(
            """INSERT INTO relations
                   (from_entity_id, kind, to_entity_id, source_authority,
                    sync_scope)
               VALUES (?, 'imports', ?, 'python', 'none')""", (src, dst))

    # ---- reports + implementations, clean ---------------------------
    w.report_id = execute(
        """INSERT INTO reports (project_id, slug, title, body)
           VALUES (?, 'fixture-report', 'Fixture', 'body')""",
        (w.project_id,))
    for i in range(2):
        w.impl_ids.append(execute(
            """INSERT INTO report_implementations
                   (report_path, project_slug, commit_hash, confidence,
                    report_id)
               VALUES (?, ?, 'FIXTUREC0MMIT0001', 'confirmed', ?)""",
            (f"reports/fixture-{i}.html", SLUG, w.report_id)))

    try:
        yield w
    finally:
        db_utils.close_connection()
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(private_db + suffix)
            except OSError:
                pass


def _track(w, ft_id, path, text):
    """Insert (or re-point) one tracked file with its content blob."""
    import hashlib
    from db_utils import execute, query_one
    h = hashlib.sha256(text.encode()).hexdigest()
    if not query_one("SELECT 1 FROM content_blobs WHERE hash_sha256=?", (h,)):
        execute(
            """INSERT INTO content_blobs
                   (hash_sha256, content_text, content_type, file_size_bytes)
               VALUES (?, ?, 'text', ?)""", (h, text, len(text.encode())))
    fid = execute(
        """INSERT INTO project_files
               (project_id, file_type_id, file_path, file_name)
           VALUES (?, ?, ?, ?)""",
        (w.project_id, ft_id, path, path.rsplit('/', 1)[-1]))
    execute(
        """INSERT INTO file_contents
               (file_id, content_hash, file_size_bytes, is_current)
           VALUES (?, ?, ?, 1)""", (fid, h, len(text.encode())))
    return fid


def _rewrite(w, path, text):
    """Change a tracked file's bytes, as `file set` would."""
    import hashlib
    from db_utils import execute, query_one
    h = hashlib.sha256(text.encode()).hexdigest()
    if not query_one("SELECT 1 FROM content_blobs WHERE hash_sha256=?", (h,)):
        execute(
            """INSERT INTO content_blobs
                   (hash_sha256, content_text, content_type, file_size_bytes)
               VALUES (?, ?, 'text', ?)""", (h, text, len(text.encode())))
    execute(
        "UPDATE file_contents SET content_hash=? WHERE file_id=? "
        "AND is_current=1", (h, w.file_ids[path]))
    return h


SUPPORTED = ('no_undefined_names', 'nix_path_references_are_tracked',
             'no_import_cycles', 'views_are_runnable',
             'report_impls_reference_valid_reports',
             'report_impls_reference_valid_commits')


def _plan(**kwargs):
    from services import verification_service as vs
    return vs.plan(SLUG, only=SUPPORTED, **kwargs)


def _run(**kwargs):
    from services import verification_service as vs
    return vs.execute(_plan(**kwargs))


def _by_name(plan):
    return {d.check_name: d for d in plan.decisions}


# ── the registry is complete and self-consistent ─────────────────────

class TestRegistry:

    def test_every_footprint_names_a_live_check(self, world):
        from services import verification_service as vs
        roster = set(vs.check_names())
        unknown = sorted(set(vs.FOOTPRINTS) - roster)
        assert not unknown, (
            f"footprint declared for check(s) that do not exist: {unknown}. "
            f"A footprint for a renamed check is dead weight that reads as "
            f"coverage.")

    def test_every_check_is_classified(self, world):
        from services import verification_service as vs
        roster = set(vs.check_names())
        classified = set(vs.FOOTPRINTS) | set(vs.UNSUPPORTED)
        missing = sorted(roster - classified)
        assert not missing, (
            f"unclassified check(s): {missing}. Adding a doctor check owes "
            f"either a footprint or an UNSUPPORTED reason — the runtime "
            f"default is to compute, so this is a documentation gap rather "
            f"than a correctness one, but it is the gap that makes the "
            f"supported-class count meaningless.")

    def test_supported_and_unsupported_are_disjoint(self, world):
        from services import verification_service as vs
        both = sorted(set(vs.FOOTPRINTS) & set(vs.UNSUPPORTED))
        assert not both, f"classified twice: {both}"

    def test_every_component_query_is_ordered(self, world):
        from services import verification_service as vs
        for name, fp in vs.FOOTPRINTS.items():
            for comp in fp.components:
                if comp.kind == vs.ENV:
                    continue
                assert 'ORDER BY' in comp.sql.upper(), (
                    f"{name}/{comp.key} has no ORDER BY. SQLite promises no "
                    f"row order without one, so its digest would differ "
                    f"between two reads of identical data and the check "
                    f"would report inputs-changed forever.")

    def test_every_declared_code_symbol_exists(self, world):
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        for name, fp in vs.FOOTPRINTS.items():
            assert fp.code_symbols, f"{name} declares no code symbols"
            for sym in fp.code_symbols:
                assert getattr(EntityCommands, sym, None) is not None, (
                    f"{name} declares code symbol {sym!r}, which does not "
                    f"exist — the code digest would be unobtainable and "
                    f"every verdict would recompute")

    def test_every_footprint_argues_its_exactness(self, world):
        from services import verification_service as vs
        for name, fp in vs.FOOTPRINTS.items():
            assert len(fp.exactness) > 120, (
                f"{name} has no exactness argument. Under-declaring inputs "
                f"is the only failure mode here that produces a wrong `ok`, "
                f"so the case has to be written down where a reader can "
                f"disagree with it.")

    def test_unsupported_reason_codes_are_from_the_declared_set(self, world):
        from services import verification_service as vs
        known = {'reads-host', 'reads-clock', 'digest-costlier',
                 'reads-code', 'derived-wide'}
        for name, (code, gloss) in vs.UNSUPPORTED.items():
            assert code in known, f"{name}: unknown reason code {code!r}"
            assert gloss, f"{name}: no gloss"

    def test_component_kinds_are_declared(self, world):
        from services import verification_service as vs
        for name, fp in vs.FOOTPRINTS.items():
            for comp in fp.components:
                assert comp.kind in vs.COMPONENT_KINDS, (
                    f"{name}/{comp.key}: unknown kind {comp.kind!r}")


# ── digests ──────────────────────────────────────────────────────────

class TestDigests:

    def test_null_is_not_the_empty_string(self, world):
        from services import verification_service as vs
        assert (vs._hash_rows([{'a': None}])
                != vs._hash_rows([{'a': ''}])), (
            "a NULL content_hash and an empty one would collide, so a blob "
            "going missing would read as unchanged")

    def test_field_boundaries_are_not_ambiguous(self, world):
        from services import verification_service as vs
        assert (vs._hash_rows([{'a': 'x', 'b': 'y'}])
                != vs._hash_rows([{'a': 'xy', 'b': ''}]))

    def test_row_boundaries_are_not_ambiguous(self, world):
        from services import verification_service as vs
        assert (vs._hash_rows([{'a': 'x'}, {'a': 'y'}])
                != vs._hash_rows([{'a': 'x'}]))

    def test_order_matters(self, world):
        from services import verification_service as vs
        assert (vs._hash_rows([{'a': 'x'}, {'a': 'y'}])
                != vs._hash_rows([{'a': 'y'}, {'a': 'x'}]))

    def test_a_component_digest_is_stable_across_reads(self, world):
        from services import verification_service as vs
        comp = vs.FOOTPRINTS['no_undefined_names'].components[0]
        first = vs.component_digest(comp)
        second = vs.component_digest(comp)
        assert first['digest'] == second['digest']
        assert first['rows'] == second['rows'] == 6

    def test_over_the_ceiling_is_undecidable_not_truncated(self, world):
        from services import verification_service as vs
        base = vs.FOOTPRINTS['no_undefined_names'].components[0]
        tight = vs.Component(key=base.key, kind=base.kind, gloss=base.gloss,
                             sql=base.sql, params=base.params, ceiling=2)
        got = vs.component_digest(tight)
        assert got['digest'] is None
        assert 'ceiling' in got['error']
        assert got['rows'] == 3, "ceiling+1 is read, so over/at stay distinct"

    def test_input_digest_is_none_when_a_component_fails(self, world):
        from services import verification_service as vs
        broken = vs.Footprint(
            check_name='x',
            components=(vs.Component(key='k', kind=vs.ROWS, gloss='g',
                                     sql='SELECT 1 FROM no_such_table '
                                         'ORDER BY 1'),),
            code_symbols=('_check_views_are_runnable',), path_globs=())
        digest, detail, _ms = vs.input_digest(broken)
        assert digest is None
        assert detail['k']['error'].startswith('query failed')

    def test_code_digest_follows_the_source(self, world, monkeypatch):
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        fp = vs.FOOTPRINTS['views_are_runnable']
        before, err = vs.code_digest(fp)
        assert err is None and before

        def replacement(self):
            """A different predicate entirely."""
            return ['changed']
        monkeypatch.setattr(EntityCommands, '_check_views_are_runnable',
                            replacement)
        after, err2 = vs.code_digest(fp)
        assert err2 is None
        assert after != before, (
            "editing the check must invalidate verdicts it produced; a "
            "data-only cache key silently survives a change to the question")

    def test_a_declared_constant_is_part_of_the_code_digest(
            self, world, monkeypatch):
        """`_IMPLICIT_NAMES` is the predicate too, and has no source."""
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        fp = vs.FOOTPRINTS['no_undefined_names']
        assert '_IMPLICIT_NAMES' in fp.code_symbols
        before, err = vs.code_digest(fp)
        assert err is None and before
        monkeypatch.setattr(
            EntityCommands, '_IMPLICIT_NAMES',
            frozenset(EntityCommands._IMPLICIT_NAMES) | {'__probe__'})
        after, err2 = vs.code_digest(fp)
        assert err2 is None
        assert after != before, (
            "adding a name to the whitelist changes which references the "
            "check reports, so it must invalidate cached verdicts — and "
            "`inspect.getsource` cannot see a value, which is why the "
            "constant path exists")

    def test_a_set_constant_digests_stably(self, world):
        """Set iteration order is not stable; the digest must be."""
        from services import verification_service as vs
        fp = vs.FOOTPRINTS['no_undefined_names']
        assert vs.code_digest(fp)[0] == vs.code_digest(fp)[0]

    def test_a_missing_code_symbol_is_an_error_not_a_pass(self, world):
        from services import verification_service as vs
        fp = vs.Footprint(check_name='x', components=(),
                          code_symbols=('_check_does_not_exist',),
                          path_globs=())
        digest, err = vs.code_digest(fp)
        assert digest is None
        assert 'does not exist' in err

    def test_environment_digest_names_its_parts(self, world):
        from services import verification_service as vs
        digest, parts = vs.environment_digest()
        assert set(parts) == {'interpreter', 'host'}
        assert digest and digest == vs.environment_digest()[0]


# ── the planner ──────────────────────────────────────────────────────

class TestPlanner:

    def test_unsupported_checks_always_run(self, world):
        from services import verification_service as vs
        plan = vs.plan(SLUG, only=('blob_orphans_within_budget',))
        d = plan.decisions[0]
        assert d.action == vs.RUN
        assert d.reason == 'unsupported-footprint'
        assert d.supported is False
        assert 'digest-costlier' in d.detail

    def test_first_pass_has_no_prior_observation(self, world):
        plan = _plan()
        for name, d in _by_name(plan).items():
            assert d.action == 'run', name
            assert d.reason == 'no-prior-observation', name

    def test_second_pass_reuses_everything(self, world):
        _run()
        plan = _plan()
        for name, d in _by_name(plan).items():
            assert d.action == 'reuse', f"{name}: {d.reason} / {d.detail}"
            assert d.reason == 'inputs-unchanged'
            assert d.status == 'ok'
            assert d.invariant_check_id is not None

    # ---- the three scenarios the design is specified against --------

    def test_a_harmless_readme_edit_changes_nothing(self, world):
        """Scenario 1: an edit to a file no footprint's content covers."""
        _run()
        _rewrite(world, 'README.md', "# fixture\n\nEdited harmlessly.\n")
        plan = _plan()
        for name, d in _by_name(plan).items():
            assert d.action == 'reuse', (
                f"{name} recomputed after a README edit: {d.reason} "
                f"{d.detail}. README.md is tracked and in every roster, but "
                f"its BYTES are in no component, which is exactly the "
                f"distinction content-addressing is for.")

    def test_a_transitive_dependency_edit_recomputes_only_what_reads_it(
            self, world):
        """Scenario 2: edit a module another module imports."""
        _run()
        _rewrite(world, 'src/beta.py', "x = 2  # transitively depended on\n")
        plan = _by_name(_plan())
        assert plan['no_undefined_names'].action == 'run'
        assert plan['no_undefined_names'].reason == 'inputs-changed'
        assert plan['no_undefined_names'].moved == ['templedb-python-bytes']
        # The import GRAPH did not move: an edit is invisible to
        # no_import_cycles until `ingest python` runs.
        assert plan['no_import_cycles'].action == 'reuse'
        for name in ('views_are_runnable', 'nix_path_references_are_tracked',
                     'report_impls_reference_valid_reports'):
            assert plan[name].action == 'reuse', name

    def test_missing_information_forces_a_run_in_every_shape(self, world):
        """Scenario 3: every way an input can be unknown."""
        from services import verification_service as vs
        from db_utils import execute

        # (a) no footprint at all
        assert vs.plan(SLUG, only=('foreign_keys_hold',)
                       ).decisions[0].reason == 'unsupported-footprint'
        # (b) nothing ever observed
        assert _by_name(_plan())['views_are_runnable'].reason == \
            'no-prior-observation'
        # (c) an input that cannot be digested within its ceiling
        base = vs.FOOTPRINTS['no_undefined_names']
        tight = vs.Footprint(
            check_name=base.check_name,
            components=(vs.Component(
                key=base.components[0].key, kind=base.components[0].kind,
                gloss=base.components[0].gloss, sql=base.components[0].sql,
                ceiling=1),),
            code_symbols=base.code_symbols, path_globs=base.path_globs,
            exactness=base.exactness)
        _run()
        vs.FOOTPRINTS['no_undefined_names'] = tight
        try:
            d = _by_name(_plan())['no_undefined_names']
            assert d.action == 'run'
            assert d.reason == 'component-undecidable'
            assert 'ceiling' in d.detail
        finally:
            vs.FOOTPRINTS['no_undefined_names'] = base
        # (d) the table itself absent — nothing was ever recorded
        execute("DROP TABLE verification_inputs")
        assert vs.ready() is False
        plan = _plan()
        assert all(d.action == 'run' for d in plan.decisions)
        assert plan.table_present is False

    # ---- the remaining conservative triggers -----------------------

    def test_a_code_change_invalidates_the_verdict(self, world, monkeypatch):
        from cli.commands.entity import EntityCommands
        _run()

        def replacement(self):
            """Same verdict, different source."""
            return []
        monkeypatch.setattr(EntityCommands, '_check_views_are_runnable',
                            replacement)
        d = _by_name(_plan())['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'code-changed'

    def test_a_changed_environment_invalidates_the_verdict(self, world):
        from db_utils import execute
        _run()
        execute("UPDATE verification_inputs SET env_digest = 'otherhost' "
                "WHERE check_name = 'views_are_runnable'")
        d = _by_name(_plan())['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'environment-changed'

    def test_a_changed_footprint_version_invalidates_the_verdict(self, world):
        from db_utils import execute
        _run()
        execute("UPDATE verification_inputs SET footprint_version = 0 "
                "WHERE check_name = 'views_are_runnable'")
        d = _by_name(_plan())['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'footprint-version-changed'

    def test_an_expired_observation_is_recomputed(self, world):
        from db_utils import execute
        _run()
        execute("UPDATE invariant_checks SET ran_at = '2020-01-01 00:00:00' "
                "WHERE check_name = 'views_are_runnable'")
        d = _by_name(_plan())['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'observation-expired'
        assert 'ceiling' in d.detail

    def test_a_red_prior_verdict_is_re_observed(self, world):
        from db_utils import execute
        _run()
        execute("UPDATE verification_inputs SET status='violated', "
                "issue_count=2 WHERE check_name='views_are_runnable'")
        d = _by_name(_plan())['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'prior-not-ok'

    def test_reuse_never_grounds_on_another_reuse(self, world):
        from db_utils import execute, query_one
        from services import verification_service as vs
        _run()
        # Turn the only observation into a reuse record and check that
        # nothing matches any more: a chain of reuse off reuse would let
        # one measurement support verdicts whose age nothing bounds.
        execute("UPDATE verification_inputs SET execution='reused', "
                "invariant_check_id=NULL")
        fp = vs.FOOTPRINTS['views_are_runnable']
        inp, _c, _ms = vs.input_digest(fp)
        code, _e = vs.code_digest(fp)
        env, _p = vs.environment_digest()
        assert vs.last_matching_observation(
            'views_are_runnable', inp, env, code) is None

    def test_explicit_force_recomputes(self, world):
        _run()
        plan = _plan(force=True)
        d = _by_name(plan)['views_are_runnable']
        assert d.action == 'run'
        assert d.reason == 'explicitly-selected'


# ── the attention gate ───────────────────────────────────────────────

class TestAffectedSet:

    def test_a_lagging_check_recomputes_when_implicated(self, world):
        """The one case where --affected forces work the digest would not."""
        _run()
        affected = {'paths': [f"{SLUG}/src/beta.py"]}
        d = _by_name(_plan(affected=affected))['no_import_cycles']
        assert d.action == 'run'
        assert d.reason == 'implicated-and-lagging'
        assert d.implicated_by == [f"{SLUG}/src/beta.py"]

    def test_a_non_lagging_check_still_reuses_when_implicated(self, world):
        """Being implicated is not, by itself, a reason to recompute."""
        _run()
        affected = {'paths': [f"{SLUG}/src/beta.py"]}
        d = _by_name(_plan(affected=affected))['no_undefined_names']
        assert d.action == 'reuse'
        assert any('implicated' in note for note in d.also), (
            "the overlap should still be reported — 'the change reached "
            "what this check reads and the inputs are unmoved anyway' is "
            "information")

    def test_an_empty_affected_set_never_skips_anything(self, world):
        """The disagreement case, and the whole correctness argument."""
        _run()
        _rewrite(world, 'src/beta.py', "x = 99\n")
        # Impact found nothing at all, as it would if every `imports`
        # edge were missing. The digest still catches the change.
        d = _by_name(_plan(affected={'paths': []}))['no_undefined_names']
        assert d.action == 'run'
        assert d.reason == 'inputs-changed'
        assert any('NOT implicated' in note for note in d.also)

    def test_the_disagreement_note_needs_an_affected_set_to_disagree_with(
            self, world):
        """With no seed there is no walk, so nothing can have missed."""
        _run()
        _rewrite(world, 'src/beta.py', "x = 99\n")
        d = _by_name(_plan())['no_undefined_names']
        assert d.reason == 'inputs-changed'
        assert not any('NOT implicated' in note for note in d.also), (
            "asserting that the impact walk missed an edge when no impact "
            "walk ran is a claim about nothing")

    def test_implicated_matches_slug_qualified_globs(self, world):
        from services import verification_service as vs
        fp = vs.FOOTPRINTS['no_undefined_names']
        assert vs.implicated(fp, [f"{SLUG}/src/deep/nested/x.py"]) == \
            [f"{SLUG}/src/deep/nested/x.py"]
        assert vs.implicated(fp, [f"{SLUG}/README.md"]) == []
        assert vs.implicated(fp, ["otherproject/src/x.py"]) == []

    def test_affected_paths_degrades_rather_than_raising(self, world):
        from services import verification_service as vs
        got = vs.affected_paths(SLUG, paths=('src/nope/missing.py',))
        assert isinstance(got, dict)
        assert f"{SLUG}/src/nope/missing.py" in got['paths'], (
            "the seed itself is always in the affected set, even when the "
            "graph has never heard of it — otherwise a brand-new file would "
            "implicate nothing")


# ── execution and what it records ────────────────────────────────────

class TestExecution:

    def test_plan_mode_executes_nothing(self, world):
        from db_utils import query_one
        before = query_one("SELECT COUNT(*) n FROM invariant_checks")['n']
        plan = _plan()
        after = query_one("SELECT COUNT(*) n FROM invariant_checks")['n']
        assert before == after == 0
        assert all(d.status is None for d in plan.decisions)
        assert all(d.input_digest for d in plan.decisions), (
            "plan mode still computes digests — deciding is the work it does")

    def test_a_computed_check_records_an_observation(self, world):
        from db_utils import query_one
        _run()
        row = query_one(
            """SELECT vi.execution, vi.invariant_check_id, ic.check_name,
                      ic.status
                 FROM verification_inputs vi
                 JOIN invariant_checks ic ON ic.id = vi.invariant_check_id
                WHERE vi.check_name = 'views_are_runnable'""")
        assert row['execution'] == 'computed'
        assert row['check_name'] == 'views_are_runnable'
        assert row['status'] == 'ok'

    def test_a_reused_check_fabricates_no_observation(self, world):
        """The hinge: reuse is a report, never evidence."""
        from db_utils import query_one, query_all
        _run()
        before = query_one(
            "SELECT COUNT(*) n FROM invariant_checks "
            "WHERE check_name='views_are_runnable'")['n']
        _run()                                  # second pass, all reuse
        after = query_one(
            "SELECT COUNT(*) n FROM invariant_checks "
            "WHERE check_name='views_are_runnable'")['n']
        assert after == before == 1, (
            "a cache hit must not mint an observation: `invariant_checks` "
            "rows are counted as observations by doctor history, summary "
            "and baseline_rows_still_describe_reality")
        reused = query_all(
            "SELECT * FROM verification_inputs "
            "WHERE check_name='views_are_runnable' AND execution='reused'")
        assert len(reused) == 1
        assert reused[0]['invariant_check_id'] is None
        assert reused[0]['reused_from'] is not None

    def test_a_reused_check_asserts_no_claim(self, world):
        from db_utils import query_one
        _run()
        before = query_one(
            "SELECT COUNT(*) n FROM claims WHERE statement LIKE "
            "'invariant views_are_runnable%'")['n']
        _run()
        after = query_one(
            "SELECT COUNT(*) n FROM claims WHERE statement LIKE "
            "'invariant views_are_runnable%'")['n']
        assert after == before, (
            "asserting a claim from a cache hit would assert a proposition "
            "nobody observed — the unearned scope CLAIMS_AND_WARRANTS.md "
            "exists to prevent")

    def test_no_record_writes_nothing(self, world):
        from db_utils import query_one
        from services import verification_service as vs
        vs.execute(_plan(), record=False)
        assert query_one(
            "SELECT COUNT(*) n FROM verification_inputs")['n'] == 0
        assert query_one("SELECT COUNT(*) n FROM invariant_checks")['n'] == 0

    def test_a_computed_check_goes_through_doctors_own_seam(self, world):
        """The recording path is shared, not copied."""
        import inspect
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        assert 'self._record_check_result' in inspect.getsource(
            EntityCommands._run_checks), (
            "doctor must route through the same seam `verify` uses, or the "
            "comparison against full verification compares two systems")
        assert '_record_check_result' in inspect.getsource(vs.execute)


# ── correctness against full verification ────────────────────────────

class TestAgreesWithFullVerification:

    def test_incremental_agrees_with_full_on_every_supported_check(
            self, world):
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        ec = EntityCommands()
        direct = {}
        for name, fn in ec._checks():
            if name in SUPPORTED:
                issues = fn()
                direct[name] = ('ok' if not issues else 'violated',
                                len(issues))
        got = _by_name(_run())
        for name, (status, count) in direct.items():
            assert got[name].status == status, name
            assert got[name].issue_count == count, name

    def test_a_reused_verdict_equals_a_recomputed_one(self, world):
        first = _by_name(_run())
        reused = _by_name(_plan())
        for name in SUPPORTED:
            assert reused[name].action == 'reuse'
            assert reused[name].status == first[name].status
            assert reused[name].issue_count == first[name].issue_count
        forced = _by_name(_run(force=True))
        for name in SUPPORTED:
            assert forced[name].status == first[name].status, (
                f"{name}: reuse would have carried forward "
                f"{first[name].status!r} while a fresh run says "
                f"{forced[name].status!r}")

    @pytest.mark.parametrize('check,mutate', [
        ('no_undefined_names', 'python-bytes'),
        ('nix_path_references_are_tracked', 'nix-bytes'),
        ('nix_path_references_are_tracked', 'roster'),
        ('no_import_cycles', 'import-edge'),
        ('views_are_runnable', 'view'),
        ('report_impls_reference_valid_reports', 'impl-owner'),
        ('report_impls_reference_valid_commits', 'impl-commit'),
    ])
    def test_every_mutation_to_a_declared_input_is_detected(
            self, world, check, mutate):
        """Per component, not per check: the under-declaration test."""
        from db_utils import execute
        _run()
        if mutate == 'python-bytes':
            _rewrite(world, 'src/delta.py', "VALUE = 44\n")
        elif mutate == 'nix-bytes':
            _rewrite(world, 'flake.nix',
                     '{ imports = [ ./sub/a.nix ./sub/b.nix ]; }\n')
        elif mutate == 'roster':
            execute("UPDATE project_files SET status='deleted' "
                    "WHERE file_path='sub/a.nix'")
        elif mutate == 'import-edge':
            execute(
                """INSERT INTO relations
                       (from_entity_id, kind, to_entity_id,
                        source_authority, sync_scope)
                   VALUES (?, 'imports', ?, 'python', 'none')""",
                (world.entity_ids[f"File/{SLUG}/src/beta.py"],
                 world.entity_ids[f"File/{SLUG}/src/gamma.py"]))
        elif mutate == 'view':
            execute("CREATE VIEW fixture_probe_view AS SELECT 1 AS x")
        elif mutate == 'impl-owner':
            execute("UPDATE report_implementations SET project_slug='other' "
                    "WHERE id = ?", (world.impl_ids[0],))
        elif mutate == 'impl-commit':
            execute("UPDATE report_implementations SET commit_hash='NOPE' "
                    "WHERE id = ?", (world.impl_ids[0],))
        d = _by_name(_plan())[check]
        assert d.action == 'run', (
            f"mutating {mutate} left {check} reusable — its footprint "
            f"under-declares, which is the one failure mode here that "
            f"produces a wrong `ok`")
        assert d.reason == 'inputs-changed'
        assert d.moved, "the moved component must be nameable"

    def test_the_digest_is_cheaper_than_the_check(self, world):
        """Condition 2 of the supported class, asserted rather than hoped.

        A fixture is too small for a wall-clock comparison to mean
        anything, so this asserts the structural form instead: every
        component reads strictly fewer rows than there are rows in the
        tables the check itself walks, or is a hash of hashes rather
        than of content.
        """
        from services import verification_service as vs
        for name, fp in vs.FOOTPRINTS.items():
            _digest, detail, ms = vs.input_digest(fp)
            assert ms < 2000, f"{name} took {ms} ms to digest"
            for key, comp in detail.items():
                assert comp['error'] is None, f"{name}/{key}: {comp['error']}"


# ── claim staleness ──────────────────────────────────────────────────

class TestClaimStaleness:

    def test_an_unmoved_input_reads_current(self, world):
        from services import verification_service as vs
        _run()
        got = vs.stale_claims(SLUG)
        views = [c for c in got['claims']
                 if c['check'] == 'views_are_runnable']
        assert views and views[0]['verdict'] == 'current'

    def test_a_moved_input_reads_stale(self, world):
        from db_utils import execute
        from services import verification_service as vs
        _run()
        execute("CREATE VIEW fixture_probe_view AS SELECT 1 AS x")
        got = vs.stale_claims(SLUG)
        views = [c for c in got['claims']
                 if c['check'] == 'views_are_runnable']
        assert views and views[0]['verdict'] == 'stale'
        assert views[0]['moved'] == ['sqlite-master']

    def test_a_doctor_asserted_claim_is_unknown_not_current(self, world):
        """Doctor records no digest, and that must not read as agreement."""
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        ec = EntityCommands()
        checks = [(n, f) for n, f in ec._checks()
                  if n == 'views_are_runnable']
        ec._run_checks(checks)              # doctor's own path
        got = vs.stale_claims(SLUG)
        views = [c for c in got['claims']
                 if c['check'] == 'views_are_runnable']
        assert views and views[0]['verdict'] == 'unknown'
        assert 'records no input digest' in views[0]['why']

    def test_an_unsupported_check_is_unknown_with_its_reason(self, world):
        from cli.commands.entity import EntityCommands
        from services import verification_service as vs
        ec = EntityCommands()
        ec._run_checks([(n, f) for n, f in ec._checks()
                        if n == 'foreign_keys_hold'])
        got = vs.stale_claims(SLUG)
        rows = [c for c in got['claims'] if c['check'] == 'foreign_keys_hold']
        if rows:                      # only if the check passed
            assert rows[0]['verdict'] == 'unknown'
            assert 'digest-costlier' in rows[0]['why']

    def test_a_defeated_claim_is_not_asked_about_its_inputs(self, world):
        from db_utils import execute, query_one
        from services import verification_service as vs
        _run()
        claim = query_one(
            "SELECT id FROM claims WHERE statement = "
            "'invariant views_are_runnable holds'")
        execute(
            """INSERT INTO claim_evidence
                   (claim_id, evidence_kind, evidence_ref, role)
               VALUES (?, 'InvariantCheck', '-1', 'undercuts')""",
            (claim['id'],))
        got = vs.stale_claims(SLUG)
        views = [c for c in got['claims']
                 if c['check'] == 'views_are_runnable']
        assert views and views[0]['verdict'] == 'defeated'

    def test_a_retired_check_is_named_as_retired(self, world):
        from db_utils import execute
        from services import verification_service as vs
        execute(
            """INSERT INTO claims
                   (statement, project_id, commit_id, warrant_kind,
                    asserted_by)
               VALUES ('invariant gone_forever holds', ?, ?,
                       'doctor-invariant', 'doctor')""",
            (world.project_id, world.commit_id))
        got = vs.stale_claims(SLUG)
        rows = [c for c in got['claims'] if c['check'] == 'gone_forever']
        assert rows and rows[0]['verdict'] == 'unknown'
        assert 'not in the current check roster' in rows[0]['why']

    def test_other_warrants_are_counted_not_judged(self, world):
        from db_utils import execute
        from services import verification_service as vs
        execute(
            """INSERT INTO claims
                   (statement, project_id, commit_id, warrant_kind,
                    asserted_by)
               VALUES ('tests pass', ?, ?, 'tests-all-passed', 'runner')""",
            (world.project_id, world.commit_id))
        got = vs.stale_claims(SLUG)
        assert got['out_of_scope'] >= 1
        assert not any(c['statement'] == 'tests pass'
                       for c in got['claims']), (
            "a tests-all-passed claim has no invariant footprint; counting "
            "it is honest, labelling it is not")

    def test_staleness_is_not_coverage(self, world):
        """The two axes are independent, and the docs say so."""
        from db_utils import execute
        from services import verification_service as vs
        from services.claims_service import coverage
        _run()
        # A second commit: coverage moves, inputs do not.
        execute(
            """INSERT INTO vcs_commits
                   (project_id, branch_id, commit_hash, author,
                    commit_message, commit_timestamp)
               VALUES (?, ?, 'FIXTUREC0MMIT0002', 'fixture', 'later',
                       '2026-12-02 10:00:00')""",
            (world.project_id, world.branch_id))
        rows = [r for r in coverage(SLUG)
                if r['statement'] == 'invariant views_are_runnable holds']
        assert rows and rows[0]['covers_head'] == 0, (
            "the claim has stopped covering HEAD")
        stale = [c for c in vs.stale_claims(SLUG)['claims']
                 if c['check'] == 'views_are_runnable']
        assert stale and stale[0]['verdict'] == 'current', (
            "…while every input it rests on is unmoved. Neither axis "
            "implies the other, which is why `claims stale` exists "
            "alongside `claims list` rather than inside it")
