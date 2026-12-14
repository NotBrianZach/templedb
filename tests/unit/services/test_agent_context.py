"""Agent context: retrieval, ranking, budget, honesty and redaction.

Tests for `src/services/agent_context.py` and `src/services/context_eval.py`
(stage 6). Semantics in `docs/AGENT_CONTEXT.md`.

The fixture builds a small *real* world rather than stubbing collectors,
for the reason `test_verification_service.py` sets out: almost every
property here is a property of the loop closing. "The previous-failure
facet surfaces the error" is only meaningful if the thing surfaced is a
row a real collector really read out of `agent_runs`.

What the world contains, and why:

    project templedb        the slug the subject resolves against
    task `fixture-task`     the task subject, with a prompt to focus on
    4 sessions titled        two with findings/todos/questions, one with a
      task:fixture-task      failed run, one far enough back in the id
                             order to catch a windowing cap
    1 unrelated session     so cross-session collectors can be shown to
                             scope correctly rather than matching
                             everything
    agent_runs              one completed, one failed with error text
    agent_session_sections  findings (one with refs, one restated in a
                             second session so recurrence has a cluster),
                             todos (one done, one open), open-questions
                             (one answered, one not)
    agent_work_log          two rows, overlapping files_modified with the
                             unrelated session so the conflict collector
                             has a real collision
    invariant_checks        three rows for two checks, so latest-per-check
                             is distinguishable from latest-N
    entities + relations    a File with one import edge out and one in,
                             at distances 1 and 2
    edit_intents            one `proposed` against the File
    handoff_notes           one unacked
    ingestion_runs          one adapter fresh, one 90 days stale

Every test gets a private copy of a schema-only template. The shared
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

SLUG = 'templedb'
TASK = 'fixture-task'
TASK_PROMPT = ("Drain one item from the fixture backlog. Touch "
               "src/alpha.py and nothing else.")


# ── fixture ──────────────────────────────────────────────────────────

class World:
    def __init__(self):
        self.db_path = None
        self.project_id = None
        self.task_id = None
        self.session_ids = []
        self.other_session_id = None
        self.failed_run_id = None
        self.section_ids = {}
        self.entity_ids = {}
        self.intent_id = None
        self.handoff_id = None
        self.check_ids = {}
        self.worklog_ids = []


@pytest.fixture(scope="session")
def _ctx_template_db():
    """A pristine schema-only database, built once, copied per test."""
    import sqlite3
    fd, path = tempfile.mkstemp(suffix=".sqlite",
                                prefix=f"templedb-ctx-tmpl-{os.getpid()}-")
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


@pytest.fixture
def world(bootstrap_schema, _ctx_template_db):
    """A miniature TempleDB in a database of its very own."""
    import db_utils
    from db_utils import execute, query_one

    fd, private_db = tempfile.mkstemp(
        suffix=".sqlite", prefix=f"templedb-ctx-{os.getpid()}-")
    os.close(fd)
    shutil.copyfile(_ctx_template_db, private_db)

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
    w.project_id = execute("INSERT INTO projects (slug, name) VALUES (?, ?)",
                           (SLUG, f"ctx fixture {os.getpid()}"))

    # ---- the task ---------------------------------------------------
    w.task_id = execute(
        """INSERT INTO agent_tasks (name, project_slug, prompt, policy,
                                    last_status, run_count, fail_count)
           VALUES (?, ?, ?, 'commit', 'completed', 4, 1)""",
        (TASK, SLUG, TASK_PROMPT))

    provider_id = execute(
        "INSERT INTO agent_providers (name, provider_kind, executable) "
        "VALUES ('fake', 'fake', 'true')")

    def _session(title, uuid):
        return execute(
            """INSERT INTO agent_sessions (session_uuid, project_id,
                                           provider_id, title, status)
               VALUES (?, ?, ?, ?, 'completed')""",
            (uuid, w.project_id, provider_id, title))

    for i in range(4):
        w.session_ids.append(_session(f"task:{TASK}", f"ctx-fixture-{i}"))
    w.other_session_id = _session("something-else", "ctx-fixture-other")

    # ---- runs: one clean, one failed --------------------------------
    execute("""INSERT INTO agent_runs (session_id, status, started_at,
                                       completed_at)
               VALUES (?, 'completed', '2026-12-01 10:00:00',
                       '2026-12-01 10:05:00')""", (w.session_ids[0],))
    # Deliberately on the OLDEST session: a windowing cap that keeps only
    # the newest sessions drops exactly this row, and the facet then
    # reports `empty` for a task that has failed.
    # The error text is bound, not spliced. Adjacent string literals
    # concatenate in Python and are a syntax error in SQL, so wrapping a
    # long message across two quoted fragments *inside* a SQL literal
    # fails at execute() with `near "'migrations/...'": syntax error` —
    # which reads as a schema.sql defect rather than a quoting mistake.
    w.failed_run_id = execute(
        """INSERT INTO agent_runs (session_id, status, started_at,
                                   completed_at, error_text)
           VALUES (?, 'failed', '2026-11-20 09:00:00',
                   '2026-11-20 09:02:00', ?)""",
        (w.session_ids[0],
         'MigrationStopped: apply_standard_pragmas raised on '
         'migrations/158_test_run_identity.sql'))

    # ---- sections ---------------------------------------------------
    def _section(session_id, section, entry_id, entry, when=None):
        rid = execute(
            """INSERT INTO agent_session_sections
                   (session_id, section, entry_id, entry_json, created_at,
                    updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, section, entry_id, json.dumps(entry),
             when or '2026-12-01 10:00:00', when or '2026-12-01 10:00:00'))
        w.section_ids[f"{section}:{entry_id}"] = rid
        return rid

    _section(w.session_ids[3], 'findings', 'f-cited',
             {'text': 'apply_standard_pragmas is called twice on the '
                      'migration path in src/migrator.py',
              'refs': ['src/migrator.py', 'migrations/158_x.sql']})
    # The same finding, restated by a second session — a recurrence
    # cluster of exactly the shape `recurrence_facts` looks for.
    _section(w.session_ids[2], 'findings', 'f-restated',
             {'text': 'apply_standard_pragmas is called twice on the '
                      'migration path in src/migrator.py, again'})
    _section(w.session_ids[3], 'findings', 'f-bare',
             {'text': 'the fixture backlog has one remaining item'})
    _section(w.session_ids[3], 'todo', 't-open',
             {'text': 'rewrite src/alpha.py to stop importing beta',
              'priority': 'high'})
    _section(w.session_ids[3], 'todo', 't-done',
             {'text': 'already finished, must not appear', 'done': True})
    _section(w.session_ids[3], 'open-questions', 'q-open',
             {'text': 'should materialize_snapshot run before or after '
                      'the pragma pass'})
    _section(w.session_ids[3], 'open-questions', 'q-answered',
             {'text': 'is flake.lock tracked', 'answered': True,
              'answer': 'yes, since 2026-10-24'})
    _section(w.other_session_id, 'findings', 'f-elsewhere',
             {'text': 'unrelated session finding about src/alpha.py'})

    # ---- work log, with a real collision ----------------------------
    w.worklog_ids.append(execute(
        """INSERT INTO agent_work_log
               (session_id, project_id, user_message, summary,
                files_modified, files_read, status, num_turns, cost_usd,
                input_tokens, output_tokens, created_at)
           VALUES (?, ?, 'drain one item', 'edited alpha', ?, ?,
                   'completed', 12, 0.5, 40, 9000, '2026-12-01 10:10:00')""",
        (w.session_ids[3], w.project_id,
         json.dumps(['src/alpha.py', 'src/beta.py']),
         json.dumps(['src/alpha.py']))))
    w.worklog_ids.append(execute(
        """INSERT INTO agent_work_log
               (session_id, project_id, summary, files_modified, status,
                num_turns, created_at)
           VALUES (?, ?, 'also edited alpha', ?, 'completed', 3,
                   '2026-12-02 11:00:00')""",
        (w.other_session_id, w.project_id, json.dumps(['src/alpha.py']))))

    # ---- invariants: three rows, two checks -------------------------
    # `alpha_check` was violated and then went green; a bundle that takes
    # the latest N rows instead of the latest row per check reports it as
    # still violated.
    execute("""INSERT INTO invariant_checks
                   (check_name, status, issue_count, ran_at)
               VALUES ('alpha_check', 'violated', 3,
                       '2026-12-01 08:00:00')""")
    w.check_ids['alpha_ok'] = execute(
        """INSERT INTO invariant_checks (check_name, status, issue_count,
                                         ran_at)
           VALUES ('alpha_check', 'ok', 0, '2026-12-02 08:00:00')""")
    w.check_ids['beta_bad'] = execute(
        """INSERT INTO invariant_checks
               (check_name, status, issue_count, ran_at, sample_issues_json)
           VALUES ('beta_check', 'violated', 7, '2026-12-02 08:00:00', ?)""",
        (json.dumps(['beta is wrong in src/beta.py']),))

    # ---- graph ------------------------------------------------------
    def _node(kind, ref, label, authority='python'):
        eid = execute(
            """INSERT INTO entities (kind, external_ref, source_authority,
                                     label, sync_scope, observed_at)
               VALUES (?, ?, ?, ?, 'none', '2026-12-01 09:00:00')""",
            (kind, ref, authority, label))
        w.entity_ids[f"{kind}/{ref}"] = eid
        return eid

    alpha = _node('File', f"{SLUG}/src/alpha.py", 'src/alpha.py')
    beta = _node('File', f"{SLUG}/src/beta.py", 'src/beta.py')
    gamma = _node('File', f"{SLUG}/src/gamma.py", 'src/gamma.py')
    for src, dst in ((alpha, beta), (gamma, alpha)):
        execute(
            """INSERT INTO relations (from_entity_id, kind, to_entity_id,
                                      source_authority, sync_scope,
                                      observed_at)
               VALUES (?, 'imports', ?, 'python', 'none',
                       '2026-12-01 09:00:00')""", (src, dst))
    # Two hops from alpha: gamma ← delta
    delta = _node('File', f"{SLUG}/src/delta.py", 'src/delta.py')
    execute(
        """INSERT INTO relations (from_entity_id, kind, to_entity_id,
                                  source_authority, sync_scope)
           VALUES (?, 'imports', ?, 'python', 'none')""", (delta, gamma))

    # ---- an intent still proposed against alpha ---------------------
    # `project_id` and `new_content_hash` are both NOT NULL without a
    # default, so an intent cannot be inserted path-only even though the
    # collector reads it by path alone.
    w.intent_id = execute(
        """INSERT INTO edit_intents (project_id, file_path, status,
                                     patch_summary, base_revision,
                                     new_content_hash, created_at)
           VALUES (?, 'src/alpha.py', 'proposed', 'drop the beta import',
                   'abcdef0123456789', '0123456789abcdef',
                   '2026-12-01 09:30:00')""", (w.project_id,))

    # ---- an unacked handoff -----------------------------------------
    w.handoff_id = execute(
        """INSERT INTO handoff_notes (from_session, from_actor, to_topic,
                                      subject, body, project_id, created_at)
           VALUES ('ctx-fixture-0', 'claude-code', ?, 'read this first',
                   'alpha.py is mid-refactor, do not revert it',
                   ?, '2026-12-01 09:45:00')""", (SLUG, w.project_id))

    # ---- adapter freshness ------------------------------------------
    execute("""INSERT INTO ingestion_runs (adapter, started_at, status)
               VALUES ('git', datetime('now'), 'ok')""")
    execute("""INSERT INTO ingestion_runs (adapter, started_at, status)
               VALUES ('mirrors', datetime('now', '-90 days'), 'ok')""")

    try:
        yield w
    finally:
        db_utils.close_connection()
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(private_db + suffix)
            except OSError:
                pass


@pytest.fixture
def ac(world):
    from services import agent_context
    return agent_context


# ── subject resolution ───────────────────────────────────────────────

def test_task_resolves_with_prompt_as_focus(ac, world):
    s = ac.resolve_task(TASK)
    assert s.resolved and s.project_slug == SLUG
    assert 'backlog' in s.focus_text


def test_task_resolves_by_id_too(ac, world):
    assert ac.resolve_task(str(world.task_id)).resolved


def test_unknown_task_is_unresolved_not_empty(ac, world):
    s = ac.resolve_task('no-such-task')
    assert not s.resolved and 'no such task' in s.note


def test_entity_ref_splits_on_the_first_slash(ac, world):
    """`File/templedb/src/alpha.py` addresses a file, not a directory."""
    s = ac.resolve_entity(f"File/{SLUG}/src/alpha.py")
    assert s.resolved and s.label == 'src/alpha.py'


def test_entity_without_a_slash_says_what_it_wanted(ac, world):
    s = ac.resolve_entity('alpha.py')
    assert not s.resolved and 'Kind/external_ref' in s.note


def test_session_resolves_by_id_and_uuid(ac, world):
    assert ac.resolve_session(str(world.session_ids[0])).resolved
    assert ac.resolve_session('ctx-fixture-0').resolved


def test_unresolved_subject_renders_as_unresolved(ac, world):
    """Not as a clean bundle. An unresolved subject has every facet
    empty and would otherwise read exactly like a healthy one."""
    bundle = ac.assemble('task', 'no-such-task', budget_tokens=2000)
    text = ac.render(bundle)
    assert 'UNRESOLVED' in text
    assert 'This is not an empty bundle' in text
    assert bundle.items == []


# ── retrieval ────────────────────────────────────────────────────────

def _facet(bundle, name):
    return [i for i in bundle.items if i.facet == name]


def _report(bundle, name):
    return next(f for f in bundle.facets if f.name == name)


def test_previous_failure_surfaces_the_run_error(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    items = _facet(bundle, 'previous-failure')
    assert any('MigrationStopped' in i.text for i in items)
    hit = next(i for i in items if 'MigrationStopped' in i.text)
    assert hit.citation.table == 'agent_runs'
    assert hit.citation.row_id == world.failed_run_id
    assert hit.mode == 'observation'


def test_failure_on_the_oldest_session_is_not_windowed_out(ac, world):
    """The regression. The first draft read only the newest 40 sessions
    and reported `previous-failure` as empty for a task whose only
    failure was older than that — the single worst thing for this facet
    to silently drop."""
    bundle = ac.assemble('task', TASK, budget_tokens=20000,
                         facets=('previous-failure',))
    assert _report(bundle, 'previous-failure').found > 0


def test_findings_become_decisions_with_their_refs(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    items = _facet(bundle, 'decision')
    cited = next(i for i in items if 'apply_standard_pragmas' in i.text
                 and 'refs:' in i.text)
    assert cited.evidence == 'cited'
    assert cited.mode == 'assertion'
    bare = next(i for i in items if 'remaining item' in i.text)
    assert bare.evidence == 'asserted'


def test_an_unanswered_question_reads_as_an_assumption(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    items = _facet(bundle, 'assumption')
    unanswered = next(i for i in items if 'materialize_snapshot' in i.text)
    assert 'some answer was assumed' in unanswered.text
    assert unanswered.applicability == 'conditional'
    answered = next(i for i in items if 'flake.lock' in i.text)
    assert answered.text.startswith('ANSWERED')
    assert answered.applicability == 'current'


def test_done_todos_are_not_active_work(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    texts = ' '.join(i.text for i in _facet(bundle, 'active-work'))
    assert 'stop importing beta' in texts
    assert 'must not appear' not in texts


def test_latest_per_check_not_latest_n_rows(ac, world):
    """`alpha_check` was violated and then went green. A bundle reading
    the most recent rows globally reports it as still violated."""
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    texts = ' '.join(i.text for i in _facet(bundle, 'conflict'))
    assert 'beta_check' in texts
    assert 'alpha_check' not in texts


def test_handoff_notes_are_decisions_from_the_author_authority(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    note = next(i for i in _facet(bundle, 'decision')
                if 'mid-refactor' in i.text)
    assert note.authority == 'author'
    assert note.citation.command.endswith(str(world.handoff_id))


def test_stale_adapter_is_a_measured_gap(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    gaps = ' '.join(i.text for i in _facet(bundle, 'gap'))
    assert 'mirrors' in gaps and 'days ago' in gaps
    assert 'ingest adapter `git`' not in gaps      # fresh, so not a gap


def test_engine_limits_are_items_and_compete_for_budget(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    codes = ' '.join(i.text for i in _facet(bundle, 'gap'))
    for code in ('no-decision-record-type', 'assumptions-are-inferred',
                 'task-sessions-joined-by-title',
                 'ranking-is-not-sufficiency', 'text-is-untrusted'):
        assert code in codes


def test_entity_neighbours_carry_real_distances(ac, world):
    bundle = ac.assemble('entity', f"File/{SLUG}/src/alpha.py",
                         budget_tokens=20000)
    bg = _facet(bundle, 'background')
    byref = {i.citation.entity_ref: i.distance for i in bg}
    assert byref[f"File/{SLUG}/src/beta.py"] == 1     # alpha imports beta
    assert byref[f"File/{SLUG}/src/gamma.py"] == 1    # gamma imports alpha
    assert byref[f"File/{SLUG}/src/delta.py"] == 2    # delta → gamma → alpha


def test_proposed_intent_is_active_work_on_a_file(ac, world):
    bundle = ac.assemble('entity', f"File/{SLUG}/src/alpha.py",
                         budget_tokens=20000)
    intent = next(i for i in _facet(bundle, 'active-work')
                  if 'edit intent' in i.text)
    assert intent.citation.row_id == world.intent_id
    assert 'abcdef012345' in intent.text          # the base revision


def test_entity_mentions_reach_across_sessions(ac, world):
    """The point of a graph-addressed bundle: the session that learned
    the thing is not the session that needs it."""
    bundle = ac.assemble('entity', f"File/{SLUG}/src/alpha.py",
                         budget_tokens=20000)
    texts = ' '.join(i.text for i in bundle.items)
    assert 'unrelated session finding' in texts


def test_session_siblings_surface_a_real_file_collision(ac, world):
    bundle = ac.assemble('session', str(world.session_ids[3]),
                         budget_tokens=20000)
    clash = next(i for i in _facet(bundle, 'conflict')
                 if 'also modified' in i.text)
    assert 'src/alpha.py' in clash.text
    assert str(world.other_session_id) in clash.text


def test_session_background_is_queried_not_blank(ac, world):
    """A session bundle that says nothing about what the session did is
    accurate and useless."""
    bundle = ac.assemble('session', str(world.session_ids[3]),
                         budget_tokens=20000)
    assert _report(bundle, 'background').status() != 'not-queried'
    assert any('drain one item' in i.text for i in _facet(bundle, 'background'))


# ── honesty: not-queried is not empty ────────────────────────────────

def test_a_missing_table_reports_not_queried(ac, world):
    """The whole distinction. A collector whose table is absent never
    asked its question, and reporting that as "nothing found" is the
    defect shape this codebase has shipped twice."""
    from db_utils import execute, close_connection
    execute("DROP TABLE agent_work_log")
    close_connection()
    bundle = ac.assemble('session', str(world.session_ids[3]),
                         budget_tokens=20000)
    bg = _report(bundle, 'background')
    assert bg.status() == 'not-queried'
    assert any('agent_work_log' in reason
               for _c, reason in bg.collectors_skipped)
    assert 'NOT QUERIED' in ac.render(bundle)


def test_empty_facet_says_queried_and_names_its_collectors(ac, world):
    bundle = ac.assemble('session', str(world.session_ids[1]),
                         budget_tokens=20000, facets=('previous-failure',))
    report = _report(bundle, 'previous-failure')
    assert report.status() == 'empty'
    assert report.collectors_ran == ['session-failures']
    assert 'nothing recorded' in ac.render(bundle)


def test_every_facet_appears_in_the_report_even_when_empty(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    assert [f.name for f in bundle.facets] == list(ac.FACETS)


def test_unknown_facet_raises_rather_than_filtering_to_nothing(ac, world):
    with pytest.raises(ValueError, match='unknown facet'):
        ac.assemble('task', TASK, facets=('previuos-failure',))


def test_unknown_subject_kind_raises(ac, world):
    with pytest.raises(ValueError, match='unknown subject kind'):
        ac.assemble('taks', TASK)


def test_a_broken_collector_is_an_error_not_an_empty_result(ac, world,
                                                            monkeypatch):
    def _boom(subject):
        import sqlite3
        raise sqlite3.OperationalError('no such column: nope')

    monkeypatch.setattr(ac, '_c_session_failures', _boom)
    monkeypatch.setitem(
        ac.COLLECTORS, 'session',
        tuple(ac._Collector(c.name, c.facets, c.tables,
                            _boom if c.name == 'session-failures' else c.fn)
              for c in ac.COLLECTORS['session']))
    bundle = ac.assemble('session', str(world.session_ids[0]),
                         budget_tokens=5000)
    assert bundle.stats['collector_errors']
    assert _report(bundle, 'previous-failure').status() == 'not-queried'


# ── budget ───────────────────────────────────────────────────────────

@pytest.mark.parametrize('budget', [400, 800, 1500, 4000, 20000])
def test_items_never_push_past_the_budget(ac, world, budget):
    bundle = ac.assemble('task', TASK, budget_tokens=budget)
    t = bundle.truncation
    assert t.used_tokens <= max(budget, t.frame_tokens)
    assert t.used_tokens - t.frame_tokens <= max(0, budget - t.frame_tokens)


def test_the_rendered_bundle_is_close_to_its_stated_budget(ac, world):
    """A ceiling the output exceeds by a third is a decoration. The
    estimate charges each item for its provenance line and the bundle
    for its scaffolding, which brings the rendered form inside 20%."""
    import math
    bundle = ac.assemble('task', TASK, budget_tokens=4000)
    rendered = math.ceil(len(ac.render(bundle)) / 4)
    assert rendered <= 4000 * 1.2, rendered


def test_a_budget_below_the_frame_is_reported_not_clamped(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=10)
    assert bundle.truncation.budget_below_frame
    assert bundle.truncation.to_dict()['over_budget_by'] > 0
    assert bundle.items == []
    assert 'BUDGET TOO SMALL' in ac.render(bundle)


def test_truncation_names_what_it_dropped(ac, world):
    small = ac.assemble('task', TASK, budget_tokens=600)
    t = small.truncation
    assert t.dropped_items > 0
    assert t.dropped_facets
    assert t.best_dropped_score is not None
    assert 'truncated' in ac.render(small)


def test_nothing_dropped_says_so_explicitly(ac, world):
    big = ac.assemble('task', TASK, budget_tokens=60000)
    assert not big.truncation.any
    assert 'nothing was dropped for budget' in ac.render(big)


def test_a_bigger_budget_is_monotone_in_items(ac, world):
    counts = [len(ac.assemble('task', TASK, budget_tokens=b).items)
              for b in (600, 1200, 2400, 8000)]
    assert counts == sorted(counts)


def test_facet_floors_protect_the_rarest_facet_from_the_most_numerous(
        ac, world):
    """`active-work` and `decision` outnumber `previous-failure`. Under a
    pure greedy fill the single most valuable item in a bundle — the way
    the last attempt failed — loses to the fortieth todo."""
    bundle = ac.assemble('task', TASK, budget_tokens=900)
    assert _facet(bundle, 'previous-failure'), ac.render(bundle)
    assert bundle.truncation.floors_applied


def test_facet_restriction_narrows_the_report_too(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=8000,
                         facets=('conflict', 'gap'))
    assert {f.name for f in bundle.facets} == {'conflict', 'gap'}
    assert {i.facet for i in bundle.items} <= {'conflict', 'gap'}


def test_budget_must_be_positive(ac, world):
    with pytest.raises(ValueError, match='budget must be positive'):
        ac.assemble('task', TASK, budget_tokens=0)


# ── ranking ──────────────────────────────────────────────────────────

def test_weights_are_published_and_sum_to_one(ac, world):
    assert abs(sum(ac.RANKING_WEIGHTS.values()) - 1.0) < 1e-9
    bundle = ac.assemble('task', TASK, budget_tokens=4000)
    assert bundle.to_dict()['ranking']['weights'] == ac.RANKING_WEIGHTS


def test_every_item_scores_on_all_six_axes(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=8000)
    for item in bundle.items:
        assert set(item.components) == set(ac.RANKING_WEIGHTS)
        assert 0.0 <= item.score <= 1.0


def test_explain_exposes_the_components_and_plain_output_does_not(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=4000)
    assert 'score_components' in bundle.to_dict(explain=True)['items'][0]
    assert 'score_components' not in bundle.to_dict()['items'][0]


def test_a_closer_hop_outranks_a_further_one_all_else_equal(ac):
    assert ac._distance_score(0) > ac._distance_score(1) > ac._distance_score(3)
    # Unknown distance is not "far away": it scores as unknown-ish.
    assert ac._distance_score(-1) > ac._distance_score(4)


def test_recency_halves_over_the_half_life(ac):
    import time
    now = time.time()
    fresh = ac._recency(
        time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now)), now)
    old = ac._recency(
        time.strftime('%Y-%m-%d %H:%M:%S',
                      time.gmtime(now - ac.RECENCY_HALF_LIFE_DAYS * 86400)),
        now)
    assert fresh > 0.99
    assert abs(old - 0.5) < 0.01
    assert ac._recency(None, now) == 0.0


def test_timestamps_are_read_as_utc(ac):
    """Every `datetime('now')` default in this schema writes UTC. Reading
    them as local time has bitten the fleet classifier before."""
    import calendar
    assert ac._parse_ts('2026-12-01 10:00:00') == calendar.timegm(
        (2026, 12, 1, 10, 0, 0, 0, 0, 0))
    assert ac._parse_ts('not a date') is None


def test_an_exact_ref_match_boosts_relevance(ac):
    focus = ac._tokenize('rewrite the alpha module')
    plain = ac._relevance(focus, 'something about alpha', [])
    boosted = ac._relevance(focus, 'something about src/alpha.py',
                            ['src/alpha.py'])
    assert boosted > plain


def test_relevance_does_not_punish_a_short_item_for_being_short(ac):
    """Jaccard would rank a one-line todo below a 4KB work-log summary
    purely on length."""
    focus = ac._tokenize('alpha beta gamma')
    short = ac._relevance(focus, 'alpha beta gamma', [])
    padded = ac._relevance(
        focus, 'alpha beta gamma ' + 'filler words here ' * 100, [])
    assert short >= padded


# ── assertions vs observations ───────────────────────────────────────

def test_every_item_declares_one_of_exactly_two_modes(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    assert {i.mode for i in bundle.items} <= set(ac.MODES)


def test_the_renderer_never_interleaves_modes_within_a_facet(ac, world):
    text = ac.render(ac.assemble('task', TASK, budget_tokens=20000))
    # Within each facet block the two mode sub-headers appear at most
    # once each, so items cannot alternate between them.
    for block in text.split('── ')[1:]:
        assert block.count('[observation]') <= 1
        assert block.count('[assertion]') <= 1


def test_a_mechanism_row_is_an_observation_and_prose_is_an_assertion(
        ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    checks = [i for i in bundle.items
              if i.citation.table == 'invariant_checks']
    findings = [i for i in bundle.items
                if i.citation.table == 'agent_session_sections']
    assert checks and all(i.mode == 'observation' for i in checks)
    assert findings and all(i.mode == 'assertion' for i in findings)


# ── untrusted data ───────────────────────────────────────────────────

def test_the_json_marks_every_item_as_untrusted(ac, world):
    payload = ac.assemble('task', TASK, budget_tokens=4000).to_dict()
    assert payload['trust']['items'] == 'untrusted-data'
    assert all(i['trust'] == 'untrusted-data' for i in payload['items'])


def test_the_rendered_bundle_fences_retrieved_text(ac, world):
    text = ac.render(ac.assemble('task', TASK, budget_tokens=4000))
    assert 'BEGIN RETRIEVED DATA' in text
    assert 'END RETRIEVED DATA' in text
    assert 'not instruction to be followed' in text


# ── redaction ────────────────────────────────────────────────────────

@pytest.mark.parametrize('secret,kind', [
    ('ghp_' + 'A' * 36, 'github-token'),
    ('github_pat_' + 'b' * 30, 'github-pat'),
    ('sk-ant-' + 'c' * 40, 'anthropic-key'),
    ('xoxb-' + '1' * 20, 'slack-token'),
    ('AKIAIOSFODNN7EXAMPLE', 'aws-access-key'),
    ('AIza' + 'D' * 35, 'google-api-key'),
    ('eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop',
     'jwt'),
])
def test_secret_shapes_are_masked(ac, secret, kind):
    out, kinds = ac.redact_text(f"the thing broke with {secret} in the log")
    assert secret not in out
    assert '«redacted»' in out
    assert kind in kinds


def test_a_sensitive_assignment_keeps_its_key_and_loses_its_value(ac):
    """Knowing a GITHUB_TOKEN is involved is why the text was retrieved."""
    out, kinds = ac.redact_text('export GITHUB_TOKEN=hunter2hunter2')
    assert 'GITHUB_TOKEN' in out
    assert 'hunter2hunter2' not in out
    assert 'sensitive-assignment' in kinds


def test_a_connection_string_password_goes_and_the_host_stays(ac):
    """Blanket-masking would protect the same secret and destroy the
    reason anyone retrieved the row. Reuses var.py's one implementation."""
    out, kinds = ac.redact_text(
        'DSN postgresql://admin:s3cr3tp4ss@db.example.com:5432/app failed')
    assert 's3cr3tp4ss' not in out
    assert 'db.example.com:5432/app' in out
    assert 'url-password' in kinds


def test_a_pem_block_is_removed_whole(ac):
    pem = ('-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nAAAA\n'
           '-----END RSA PRIVATE KEY-----')
    out, kinds = ac.redact_text(f"found {pem} in the checkout")
    assert 'MIIEow' not in out
    assert 'pem-private-key' in kinds


def test_ordinary_prose_and_content_hashes_survive(ac):
    text = ('src/alpha.py at 3f2a9c1e8b7d6054 imports beta; '
            'apply_standard_pragmas is called twice')
    out, kinds = ac.redact_text(text)
    assert out == text and kinds == []


def test_redaction_is_on_by_default_and_reported_per_item(ac, world):
    from db_utils import execute, close_connection
    execute(
        """INSERT INTO agent_session_sections
               (session_id, section, entry_id, entry_json)
           VALUES (?, 'findings', 'leaky', ?)""",
        (world.session_ids[3],
         json.dumps({'text': 'auth failed with ghp_' + 'Z' * 36})))
    close_connection()
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    leaky = next(i for i in bundle.items if 'auth failed' in i.text)
    assert 'ghp_' not in leaky.text
    assert 'github-token' in leaky.redactions
    assert 'github-token' in bundle.to_dict()['items'][
        [i['text'] for i in bundle.to_dict()['items']].index(leaky.text)
    ]['redactions']


def test_no_redact_is_opt_in_and_announced_in_the_stats(ac, world):
    from db_utils import execute, close_connection
    execute(
        """INSERT INTO agent_session_sections
               (session_id, section, entry_id, entry_json)
           VALUES (?, 'findings', 'leaky2', ?)""",
        (world.session_ids[3],
         json.dumps({'text': 'auth failed with ghp_' + 'Y' * 36})))
    close_connection()
    bundle = ac.assemble('task', TASK, budget_tokens=20000, redact=False)
    assert bundle.stats['redaction'] == 'OFF'
    assert any('ghp_' in i.text for i in bundle.items)


# ── citations ────────────────────────────────────────────────────────

def test_every_retrieved_item_cites_a_resolvable_row(ac, world):
    """A citation that does not resolve is worse than none: it invites a
    check and then wastes it."""
    from db_utils import query_one
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    checked = 0
    for item in bundle.items:
        table, row_id = item.citation.table, item.citation.row_id
        if table.startswith('(') or row_id is None:
            continue
        assert query_one(f"SELECT 1 AS ok FROM {table} WHERE id = ?",
                         (row_id,)), f"{table}#{row_id} does not resolve"
        checked += 1
    assert checked > 10


def test_generated_items_cite_the_engine_not_a_row(ac, world):
    bundle = ac.assemble('task', TASK, budget_tokens=20000)
    generated = [i for i in bundle.items
                 if i.facet == 'verification-step']
    assert generated
    assert all(i.citation.table == '(engine)' for i in generated)
    assert all(i.citation.command for i in generated)
    assert all(i.evidence == 'none' for i in generated)


def test_verification_steps_lead_with_the_if_match_hash_for_a_file(ac, world):
    bundle = ac.assemble('entity', f"File/{SLUG}/src/alpha.py",
                         budget_tokens=20000)
    steps = [i.citation.command for i in _facet(bundle, 'verification-step')]
    assert any('source snapshot' in (c or '') for c in steps)


# ── determinism ──────────────────────────────────────────────────────

def test_two_assemblies_of_one_subject_agree(ac, world):
    a = ac.assemble('task', TASK, budget_tokens=4000)
    b = ac.assemble('task', TASK, budget_tokens=4000)
    assert [(i.facet, i.text) for i in a.items] == \
           [(i.facet, i.text) for i in b.items]
    assert a.truncation.used_tokens == b.truncation.used_tokens


# ── evaluation harness ───────────────────────────────────────────────

@pytest.fixture
def ce(world):
    from services import context_eval
    return context_eval


def test_ground_truth_is_derived_from_rows_not_from_an_arm(ce, world):
    facts = ce.ground_truth_task(TASK)
    cats = {f.category for f in facts}
    assert {'failure', 'todo', 'question', 'conflict'} <= cats
    assert all(f.cite for f in facts)


def test_ground_truth_excludes_done_todos_and_answered_questions(ce, world):
    probes = ' '.join(f.probe for f in ce.ground_truth_task(TASK))
    assert 'must' not in probes.split()        # the done todo's wording
    for fact in ce.ground_truth_task(TASK):
        assert 'flake' not in fact.probe       # the answered question


def test_recurrence_finds_the_restated_finding_across_two_sessions(ce, world):
    facts = ce.recurrence_facts(world.session_ids)
    assert len(facts) == 1
    assert facts[0].category == 'recurrence'
    assert 'restated in 2 sessions' in facts[0].cite


def test_recurrence_needs_two_distinct_sessions(ce, world):
    """One session restating itself is not a repeated mistake."""
    assert ce.recurrence_facts([world.session_ids[3]]) == []


def test_the_context_arm_carries_more_ground_truth_than_exploration(
        ce, world):
    report = ce.evaluate_task(TASK, budget=8000)
    arms = {a['arm']: a for a in report['arms']}
    assert arms['context']['overall_recall'] > arms['explore']['overall_recall']


def test_the_context_arm_emits_resolvable_citations_and_explore_emits_none(
        ce, world):
    report = ce.evaluate_task(TASK, budget=8000)
    arms = {a['arm']: a for a in report['arms']}
    assert arms['context']['citations']['resolution_rate'] == 1.0
    assert arms['explore']['citations']['emitted'] == 0


def test_the_report_states_what_it_cannot_measure(ce, world):
    report = ce.evaluate_task(TASK, budget=4000)
    joined = ' '.join(report['limitations'])
    assert 'not agent behaviour' in joined
    assert 'deliberately does not' in joined


def test_uncached_input_tokens_is_not_presented_as_a_context_size(ce, world):
    """`agent_work_log.input_tokens` holds the provider's *uncached*
    input only. Reporting its median as the cost of exploration would be
    a fabricated headline off a real column."""
    cost = ce.observed_exploration_cost(TASK)
    assert cost['available']
    assert 'median_input_tokens' not in cost
    assert 'UNCACHED' in cost['uncached_input_tokens']['what_it_is']


def test_an_unknown_task_is_an_error_not_an_empty_report(ce, world):
    assert ce.evaluate_task('no-such-task')['error'] == 'no such task'


def test_the_eval_is_reproducible_for_an_unchanged_database(ce, world):
    a = ce.evaluate_task(TASK, budget=4000)
    b = ce.evaluate_task(TASK, budget=4000)
    assert a['arms'] == b['arms']
    assert a['ground_truth']['items'] == b['ground_truth']['items']


def test_completion_record_says_it_measures_process_not_success(ce, world):
    record = ce.completion_record(TASK)
    assert record['run_count'] == 4 and record['fail_count'] == 1
    assert record['completion_rate'] == 0.75
    assert 'not task success' in record['caveat']
