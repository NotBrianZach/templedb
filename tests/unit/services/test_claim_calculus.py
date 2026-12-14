"""The claim calculus: six statuses that phase 1 reported as three.

Covers docs/CLAIMS_CALCULUS.md. Every test here is a distinction phase 1
could not draw, and most of them are distinctions it drew *in the
reassuring direction* — a claim whose only support had been cut, a claim
about a decommissioned host, and a claim whose evidence row no longer
exists all read as "covers HEAD".

Fixtures are isolated by PID so a parallel `pytest -n 8` run cannot see
another worker's claims, and every row is torn down. `vcs_session_heads`
is deleted by hand first for the reason conftest's `seeded_project`
documents: `head_commit_id` references `vcs_commits` with no ON DELETE
CASCADE and is NOT NULL, so cascading the project can leave it dangling
and fail the whole teardown.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def calculus(bootstrap_schema):
    """The module, with its readiness cache cleared.

    `ready()` caches because the answer only changes across a restart —
    which is true in production and false in a fixture that migrates a
    fresh database inside one process. The seam exists for exactly this.
    """
    from services import claim_calculus as cc
    cc._reset_ready_cache()
    assert cc.ready(), (
        "migration 159's tables are missing from the bootstrap schema — "
        "a new table must land in migrations/schema.sql as well as in its "
        "own migration, or every test that touches it silently abstains")
    yield cc
    cc._reset_ready_cache()


@pytest.fixture
def scope(bootstrap_schema):
    """A project with two commits: HEAD and its predecessor.

    Two, because the single most important thing the calculus has to say
    is that a claim at the older one is *historical* rather than wrong,
    and one commit cannot demonstrate that.
    """
    from db_utils import execute, query_one
    slug = f"calculus-{os.getpid()}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    commits = []
    for n, ts in ((1, '2026-12-01 00:00:00'), (2, '2026-12-10 00:00:00')):
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, commit_timestamp) "
                "VALUES (?, ?, ?, 'test', 'seed', ?)",
                (pid, bid, f"CALC{os.getpid():08X}{n:04X}", ts))
        commits.append(query_one(
            "SELECT id FROM vcs_commits WHERE project_id = ? AND commit_hash = ?",
            (pid, f"CALC{os.getpid():08X}{n:04X}"))['id'])
    old, head = commits
    execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
            (head, bid))
    try:
        yield {'project_id': pid, 'slug': slug, 'branch_id': bid,
               'old_commit': old, 'head_commit': head}
    finally:
        execute("DELETE FROM claim_antecedents WHERE justification_id IN "
                "(SELECT j.id FROM claim_justifications j JOIN claims c "
                " ON c.id = j.claim_id WHERE c.project_id = ?)", (pid,))
        execute("DELETE FROM claim_justifications WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claim_contradictions WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claim_applicability WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claim_evidence WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claims WHERE project_id = ?", (pid,))
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (bid,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))


def _claim(scope, statement, commit=None, warrant='asserted',
           host=None, evidence=()):
    """Assert a claim directly, bypassing claims_service.

    Deliberately not going through `assert_claim`: these tests are about
    the reading, and routing through the producer would make a failure
    here ambiguous between the two. The one thing that IS shared is the
    table shape, which is the point.
    """
    from db_utils import execute, query_one
    execute("INSERT INTO claims (statement, project_id, commit_id, host_name, "
            "warrant_kind, asserted_by) VALUES (?, ?, ?, ?, ?, 'test')",
            (statement, scope['project_id'],
             commit or scope['head_commit'], host, warrant))
    cid = query_one("SELECT id FROM claims WHERE project_id = ? AND statement = ?",
                    (scope['project_id'], statement))['id']
    for ev in evidence:
        execute("INSERT INTO claim_evidence (claim_id, evidence_kind, "
                "evidence_ref, role) VALUES (?, ?, ?, ?)",
                (cid, ev['kind'], str(ev['ref']), ev.get('role', 'supports')))
    return cid


def _test_run(scope, passed=5, failed=0):
    """A real `test_runs` row, so evidence presence resolves to present."""
    from db_utils import execute
    return execute(
        "INSERT INTO test_runs (project_id, total_tests, passed, failed) "
        "VALUES (?, ?, ?, ?)",
        (scope['project_id'], passed + failed, passed, failed))


class TestTheSixDistinctions:
    """One test per thing phase 1 collapsed."""

    def test_standing_at_head_is_standing_and_covers(self, calculus, scope):
        run = _test_run(scope)
        cid = _claim(scope, 'the suite passes',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.STANDING
        assert lab.coverage == calculus.COVERS

    def test_historical_truth_is_not_a_defect(self, calculus, scope):
        """An older revision's claim is silent, not wrong.

        The two axes exist for this: `standing`/`historical` and
        `undercut`/`covers` are both "not green", and conflating them is
        how an old true report comes to read as a wrong one.
        """
        run = _test_run(scope)
        cid = _claim(scope, 'the suite passed back then',
                     commit=scope['old_commit'],
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        lab = calculus.label(claim_ids=[cid],
                            head_commit_id=scope['head_commit'])[cid]
        assert lab.coverage == calculus.HISTORICAL
        assert lab.status == calculus.STANDING, (
            "a claim at an older revision was reported as something other "
            "than true-at-its-own-revision")

    def test_inapplicable_is_not_defeated(self, calculus, scope):
        """A decommissioned host moots the question, it does not answer it."""
        run = _test_run(scope)
        cid = _claim(scope, 'config for host zMothership9 builds',
                     host='zMothership9',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.set_applicability(cid, 'host-is-known', None, 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.INAPPLICABLE
        assert lab.applicability == calculus.INAPPLICABLE
        assert 'zMothership9' in lab.applicability_detail
        assert lab.support_status == calculus.STANDING, (
            "the support was dissolved rather than preserved — the "
            "observation is still a true fact about a machine that no "
            "longer exists")

    def test_defeated_support_propagates_through_a_dependency(
            self, calculus, scope):
        """The transitive half: `depends-on` had zero writers before 159."""
        run = _test_run(scope)
        narrow = _claim(scope, 'test_stale_config passes at R',
                        evidence=[{'kind': 'TestRun', 'ref': run}])
        broad = _claim(scope, 'the stale-config bug is fixed')
        j = calculus.add_justification(broad, 'regression-test',
                                       'tests-all-passed', 'test')
        calculus.add_antecedent(j, narrow)

        labels = calculus.label(claim_ids=[broad],
                                head_commit_id=scope['head_commit'])
        assert labels[broad].status == calculus.STANDING
        assert narrow in labels, (
            "the antecedent was not pulled into the closure, so a reader "
            "cannot see why the dependant holds")

        # A later failing run undercuts the narrow claim. Nothing is
        # deleted; the defeater is an additional row.
        from db_utils import execute
        bad = _test_run(scope, passed=4, failed=1)
        execute("INSERT INTO claim_evidence (claim_id, evidence_kind, "
                "evidence_ref, role) VALUES (?, 'TestRun', ?, 'undercuts')",
                (narrow, str(bad)))

        labels = calculus.label(claim_ids=[broad],
                                head_commit_id=scope['head_commit'])
        assert labels[narrow].status == calculus.CONTESTED
        assert labels[broad].status == calculus.CONTESTED, (
            "a claim whose only route rests on a contested antecedent was "
            "not reported as inheriting the conflict")
        assert any('#%d' % narrow in r for r in labels[broad].reasons), (
            "the dependant's derivation does not name the antecedent that "
            "moved, so a reader cannot act on it")

    def test_fully_undercut_antecedent_undercuts_the_dependant(
            self, calculus, scope):
        narrow = _claim(scope, 'narrow claim',
                        evidence=[{'kind': 'TestRun', 'ref': 999999,
                                   'role': 'undercuts'}])
        broad = _claim(scope, 'broad claim')
        j = calculus.add_justification(broad, 'inference', 'asserted', 'test')
        calculus.add_antecedent(j, narrow)
        labels = calculus.label(claim_ids=[broad],
                                head_commit_id=scope['head_commit'])
        assert labels[narrow].status == calculus.UNDERCUT
        assert labels[broad].status == calculus.UNDERCUT

    def test_direct_contradiction_makes_both_parties_contradicted(
            self, calculus, scope):
        """Rebutting defeat, which phase 1 could not represent at all."""
        run_a, run_b = _test_run(scope), _test_run(scope)
        a = _claim(scope, 'invariant X holds',
                   evidence=[{'kind': 'TestRun', 'ref': run_a}])
        b = _claim(scope, 'invariant X does not hold',
                   evidence=[{'kind': 'TestRun', 'ref': run_b}])
        calculus.declare_contradiction(
            a, b, 'X cannot both hold and not hold at one revision', 'test')

        labels = calculus.label(claim_ids=[a, b],
                                head_commit_id=scope['head_commit'])
        assert labels[a].status == calculus.CONTRADICTED
        assert labels[b].status == calculus.CONTRADICTED, (
            "contradiction was read from only one end; the row is stored "
            "once and the relation is symmetric")
        assert labels[a].rebutted_by == (b,)
        assert labels[b].rebutted_by == (a,)

    def test_a_defeated_rebutter_rebuts_nothing(self, calculus, scope):
        """Rebuttal needs the rebutter's own support to be intact."""
        run = _test_run(scope)
        a = _claim(scope, 'invariant Y holds',
                   evidence=[{'kind': 'TestRun', 'ref': run}])
        b = _claim(scope, 'invariant Y does not hold',
                   evidence=[{'kind': 'TestRun', 'ref': 999999,
                              'role': 'undercuts'}])
        calculus.declare_contradiction(a, b, 'mutually exclusive', 'test')
        labels = calculus.label(claim_ids=[a, b],
                                head_commit_id=scope['head_commit'])
        assert labels[b].status == calculus.UNDERCUT
        assert labels[a].status == calculus.STANDING
        assert labels[a].rebutted_by == ()

    def test_conflicting_evidence_is_contested_not_contradicted(
            self, calculus, scope):
        """Weaker than contradiction, and phase 1 printed the same word.

        Nothing in the data says which observation is later evidence and
        which is a stale reading, so neither side is given precedence.
        """
        good, bad = _test_run(scope), _test_run(scope, passed=4, failed=1)
        cid = _claim(scope, 'the suite passes',
                     evidence=[{'kind': 'TestRun', 'ref': good},
                               {'kind': 'TestRun', 'ref': bad,
                                'role': 'undercuts'}])
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.CONTESTED
        assert lab.routes[0].supporting == 1
        assert lab.routes[0].undercutting == 1

    def test_no_evidence_is_unknown_not_standing(self, calculus, scope):
        """An assertion is not an observation, and must not read as one."""
        cid = _claim(scope, 'somebody said so')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.UNKNOWN
        assert any('assertion, not an observation' in r
                   for r in lab.reasons)


class TestEvidenceThatWentAway:

    def test_a_swept_evidence_row_is_unknown_not_support(
            self, calculus, scope):
        """"The run was garbage-collected" and "the warrant holds" must
        never be the same answer — CLAIMS_AND_WARRANTS.md, phase 2."""
        run = _test_run(scope)
        cid = _claim(scope, 'the suite passes',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        from db_utils import execute
        execute("DELETE FROM test_runs WHERE id = ?", (run,))
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.UNKNOWN
        assert lab.routes[0].missing_evidence == 1
        assert lab.routes[0].supporting == 0

    def test_an_unknown_evidence_kind_still_counts_as_support(
            self, calculus, scope):
        """Absence of a lookup is not absence of the row.

        Claiming an AstBuild is missing because this module has never
        been taught its table would fabricate a defeater, which is worse
        than the gap it closes.
        """
        cid = _claim(scope, 'the expression evaluates',
                     evidence=[{'kind': 'AstBuild', 'ref': 'host/abc123'}])
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.STANDING
        assert lab.routes[0].missing_evidence == 0


class TestAlternativeJustifications:

    def test_one_cut_route_does_not_defeat_a_claim_with_two(
            self, calculus, scope):
        """The OR layer. Under phase 1 this exact data read as DEFEATED."""
        good = _test_run(scope)
        cid = _claim(scope, 'config for host H builds')
        j1 = calculus.add_justification(
            cid, 'nix-eval', 'build-exit-zero', 'test',
            independence='independent',
            evidence=[{'kind': 'TestRun', 'ref': good}])
        calculus.add_justification(
            cid, 'deployed', 'asserted', 'test', independence='independent',
            evidence=[{'kind': 'TestRun', 'ref': 999999, 'role': 'undercuts'}])
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.STANDING
        verdicts = {r.label: r.verdict for r in lab.routes}
        assert verdicts == {'nix-eval': calculus.HOLDS,
                            'deployed': calculus.UNDERCUT}, verdicts
        assert j1 is not None

    def test_cutting_every_route_defeats_the_claim(self, calculus, scope):
        cid = _claim(scope, 'config for host H builds')
        # Distinct refs per route, and this is not incidental: evidence
        # is UNIQUE(claim_id, kind, ref), so one ref quoted by two routes
        # is ONE row that the second `add_justification` moves rather
        # than copies — leaving the first route with no evidence at all.
        # That is the right behaviour (an observation belongs to one
        # argument) and it makes a shared ref the wrong way to write this
        # test.
        for n, label_name in enumerate(('nix-eval', 'deployed')):
            calculus.add_justification(
                cid, label_name, 'asserted', 'test',
                evidence=[{'kind': 'TestRun', 'ref': 999000 + n,
                           'role': 'undercuts'}])
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.UNDERCUT

    def test_unassessed_independence_is_flagged_not_assumed(
            self, calculus, scope):
        """Two routes quoting different evidence can share a stale checkout."""
        run = _test_run(scope)
        cid = _claim(scope, 'config for host H builds')
        calculus.add_justification(
            cid, 'nix-eval', 'asserted', 'test',
            evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.add_justification(cid, 'deployed', 'asserted', 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.STANDING
        assert any('share a cause' in r for r in lab.reasons), (
            "two unassessed routes were counted as independent support")

    def test_a_free_floating_defeater_survives_the_or_fold(
            self, calculus, scope):
        """A defeater written by a producer that predates routes.

        `undercut_claim` writes into the default bag. On a claim that has
        declared routes that becomes a "route" of pure contrary evidence,
        which `max` would discard — so declaring a second justification
        would silently neutralise every defeater doctor has written.
        """
        run = _test_run(scope)
        cid = _claim(scope, 'invariant Z holds')
        calculus.add_justification(
            cid, 'doctor-run', 'doctor-invariant', 'test',
            independence='independent',
            evidence=[{'kind': 'TestRun', 'ref': run}])
        # The pre-159 writer's shape: claim-level, justification_id NULL.
        from db_utils import execute
        execute("INSERT INTO claim_evidence (claim_id, evidence_kind, "
                "evidence_ref, role) VALUES (?, 'TestRun', ?, 'undercuts')",
                (cid, '999999'))
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.CONTESTED, (
            "a claim-level defeater was discarded by the OR fold")
        assert any('attached to the claim rather than to one route' in r
                   for r in lab.reasons)


class TestCycleDetection:

    def test_a_two_claim_cycle_grounds_neither(self, calculus, scope):
        """Not `standing`, which a naive memoised walk gives you."""
        a = _claim(scope, 'claim A')
        b = _claim(scope, 'claim B')
        ja = calculus.add_justification(a, 'via-b', 'asserted', 'test')
        jb = calculus.add_justification(b, 'via-a', 'asserted', 'test')
        calculus.add_antecedent(ja, b)
        calculus.add_antecedent(jb, a)

        labels = calculus.label(claim_ids=[a, b],
                                head_commit_id=scope['head_commit'])
        assert labels[a].status == calculus.UNKNOWN
        assert labels[b].status == calculus.UNKNOWN
        assert set(labels[a].cycle) == {a, b}
        assert any('circular' in r for r in labels[a].reasons)

    def test_a_self_cycle_is_detected(self, calculus, scope):
        a = _claim(scope, 'claim that justifies itself')
        ja = calculus.add_justification(a, 'bootstrap', 'asserted', 'test')
        calculus.add_antecedent(ja, a)
        lab = calculus.label(claim_ids=[a],
                             head_commit_id=scope['head_commit'])[a]
        assert lab.status == calculus.UNKNOWN
        assert lab.cycle == (a,)

    def test_a_long_cycle_terminates(self, calculus, scope):
        """Termination is the property under test, not the label.

        The closure loader is iterative for this reason: a recursive walk
        over a cyclic dependency graph does not come back.
        """
        ids = [_claim(scope, f'ring claim {n}') for n in range(12)]
        for n, cid in enumerate(ids):
            j = calculus.add_justification(cid, 'ring', 'asserted', 'test')
            calculus.add_antecedent(j, ids[(n + 1) % len(ids)])
        labels = calculus.label(claim_ids=[ids[0]],
                                head_commit_id=scope['head_commit'])
        assert len(labels) == len(ids), (
            "the closure did not pull in the whole ring")
        assert all(labels[c].status == calculus.UNKNOWN for c in ids)

    def test_a_diamond_is_not_a_cycle(self, calculus, scope):
        """Two routes reaching one antecedent is a BLACK hit, not a back edge."""
        run = _test_run(scope)
        base = _claim(scope, 'the base fact',
                      evidence=[{'kind': 'TestRun', 'ref': run}])
        left = _claim(scope, 'left branch')
        right = _claim(scope, 'right branch')
        top = _claim(scope, 'the conclusion')
        for dep, ante in ((left, base), (right, base)):
            j = calculus.add_justification(dep, 'from-base', 'asserted', 'test')
            calculus.add_antecedent(j, ante)
        jt = calculus.add_justification(top, 'both', 'asserted', 'test')
        calculus.add_antecedent(jt, left)
        calculus.add_antecedent(jt, right)

        labels = calculus.label(claim_ids=[top],
                                head_commit_id=scope['head_commit'])
        assert labels[top].cycle == ()
        assert labels[top].status == calculus.STANDING
        assert labels[base].status == calculus.STANDING


class TestComputedApplicability:

    def test_a_live_host_is_applicable(self, calculus, scope):
        from db_utils import execute, query_one
        net = f"net-{os.getpid()}"
        nid = execute(
            "INSERT INTO fleet_networks (project_id, network_name, "
            "network_uuid, config_file_path) VALUES (?, ?, ?, 'flake.nix')",
            (scope['project_id'], net, f"uuid-{os.getpid()}"))
        host = f"host-{os.getpid()}"
        execute("INSERT INTO fleet_machines (network_id, machine_name, "
                "machine_uuid) VALUES (?, ?, ?)",
                (nid, host, f"m-uuid-{os.getpid()}"))
        try:
            run = _test_run(scope)
            cid = _claim(scope, 'config builds', host=host,
                         evidence=[{'kind': 'TestRun', 'ref': run}])
            calculus.set_applicability(cid, 'host-is-known', None, 'test')
            lab = calculus.label(claim_ids=[cid],
                                 head_commit_id=scope['head_commit'])[cid]
            assert lab.applicability == calculus.APPLICABLE
            assert lab.status == calculus.STANDING
        finally:
            execute("DELETE FROM fleet_machines WHERE machine_name = ?", (host,))
            execute("DELETE FROM fleet_networks WHERE id = ?", (nid,))

    def test_an_unimplemented_predicate_is_unknown_not_applicable(
            self, calculus, scope):
        """A predicate written by a newer build than the one reading it."""
        run = _test_run(scope)
        cid = _claim(scope, 'something conditional',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.set_applicability(cid, 'fleet-membership-v2', None, 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.applicability == calculus.APPLICABILITY_UNKNOWN
        assert lab.status == calculus.UNKNOWN, (
            "support held and the predicate was unresolvable, which was "
            "reported as an unconditional claim")
        assert lab.support_status == calculus.STANDING

    def test_a_predicate_with_missing_args_is_unknown(self, calculus, scope):
        run = _test_run(scope)
        cid = _claim(scope, 'about some file',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.set_applicability(cid, 'file-is-tracked', {}, 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.applicability == calculus.APPLICABILITY_UNKNOWN

    def test_an_untracked_file_moots_the_claim(self, calculus, scope):
        run = _test_run(scope)
        cid = _claim(scope, 'src/gone.py has no TODOs',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.set_applicability(cid, 'file-is-tracked',
                                   {'path': 'src/gone.py'}, 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.INAPPLICABLE

    def test_an_unresolved_predicate_does_not_manufacture_a_defeat(
            self, calculus, scope):
        """The asymmetry: `unknown` blocks `standing` and nothing else."""
        cid = _claim(scope, 'already undercut',
                     evidence=[{'kind': 'TestRun', 'ref': 999999,
                                'role': 'undercuts'}])
        calculus.set_applicability(cid, 'no-such-predicate', None, 'test')
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert lab.status == calculus.UNDERCUT

    def test_an_inapplicable_antecedent_moots_the_route(self, calculus, scope):
        run = _test_run(scope)
        narrow = _claim(scope, 'about a retired host', host='nowhere-host',
                        evidence=[{'kind': 'TestRun', 'ref': run}])
        calculus.set_applicability(narrow, 'host-is-known', None, 'test')
        broad = _claim(scope, 'resting on a moot fact')
        j = calculus.add_justification(broad, 'only-route', 'asserted', 'test')
        calculus.add_antecedent(j, narrow)
        labels = calculus.label(claim_ids=[broad],
                                head_commit_id=scope['head_commit'])
        assert labels[narrow].status == calculus.INAPPLICABLE
        assert labels[broad].status == calculus.INAPPLICABLE, (
            "a claim whose only route depends on a moot fact was not "
            "reported as moot itself")


class TestExistingEvidenceIsPreserved:
    """Migration 159 must be additive. The whole defeater mechanism from
    155 depends on claim_evidence rows never being rewritten."""

    def test_pre_159_evidence_forms_the_default_route(self, calculus, scope):
        """justification_id NULL is a reading, not an unassigned field."""
        run = _test_run(scope)
        cid = _claim(scope, 'legacy claim',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        from db_utils import query_all
        rows = query_all("SELECT justification_id FROM claim_evidence "
                         "WHERE claim_id = ?", (cid,))
        assert [r['justification_id'] for r in rows] == [None]
        lab = calculus.label(claim_ids=[cid],
                             head_commit_id=scope['head_commit'])[cid]
        assert len(lab.routes) == 1
        assert lab.routes[0].justification_id is None
        assert lab.routes[0].label == 'default'
        assert lab.routes[0].warrant_kind == 'asserted', (
            "the synthesised route did not inherit claims.warrant_kind")

    def test_attaching_evidence_moves_it_rather_than_duplicating(
            self, calculus, scope):
        """The UNIQUE key is (claim_id, kind, ref) precisely so the same
        observation is not double-counted as two supports."""
        run = _test_run(scope)
        cid = _claim(scope, 'claim being re-routed',
                     evidence=[{'kind': 'TestRun', 'ref': run}])
        j = calculus.add_justification(
            cid, 'explicit', 'tests-all-passed', 'test',
            evidence=[{'kind': 'TestRun', 'ref': run}])
        from db_utils import query_all
        rows = query_all("SELECT justification_id FROM claim_evidence "
                         "WHERE claim_id = ?", (cid,))
        assert len(rows) == 1, "the same observation was counted twice"
        assert rows[0]['justification_id'] == j

    def test_the_calculus_never_deletes_evidence(self, calculus, scope):
        """Defeat is additive. Nothing here retracts an observation."""
        from db_utils import query_one
        run = _test_run(scope)
        cid = _claim(scope, 'claim with a defeater',
                     evidence=[{'kind': 'TestRun', 'ref': run},
                               {'kind': 'TestRun', 'ref': 999999,
                                'role': 'undercuts'}])
        before = query_one("SELECT COUNT(*) AS n FROM claim_evidence "
                           "WHERE claim_id = ?", (cid,))['n']
        calculus.label(claim_ids=[cid], head_commit_id=scope['head_commit'])
        calculus.declare_contradiction(
            cid, _claim(scope, 'the opposite'), 'opposites', 'test')
        after = query_one("SELECT COUNT(*) AS n FROM claim_evidence "
                           "WHERE claim_id = ?", (cid,))['n']
        assert before == after == 2


class TestTheReadSurface:

    def test_head_unknown_is_not_a_guess(self, calculus, scope):
        """Three places already answer "what is HEAD" three ways. A
        caller that does not ask gets told it did not ask."""
        cid = _claim(scope, 'some claim')
        lab = calculus.label(claim_ids=[cid])[cid]
        assert lab.coverage == calculus.HEAD_UNKNOWN

    def test_head_commit_id_is_the_branch_head(self, calculus, scope):
        assert calculus.head_commit_id(scope['slug']) == scope['head_commit']

    def test_dependants_of_finds_the_reverse_edge(self, calculus, scope):
        narrow = _claim(scope, 'the narrow fact')
        broad = _claim(scope, 'the broad conclusion')
        j = calculus.add_justification(broad, 'inference', 'asserted', 'test')
        calculus.add_antecedent(j, narrow)
        deps = calculus.dependants_of(narrow)
        assert [d['id'] for d in deps] == [broad]
        assert deps[0]['route'] == 'inference'

    def test_summarise_reports_every_status_key(self, calculus, scope):
        """A category that happens to be empty must still be present —
        this is how `undercuts` went unnoticed for 11,698 rows."""
        cid = _claim(scope, 'a claim')
        tally = calculus.summarise(
            calculus.label(claim_ids=[cid],
                           head_commit_id=scope['head_commit']))
        assert set(tally) == set(calculus.STATUSES)
        assert tally[calculus.UNKNOWN] == 1

    def test_labelling_is_deterministic(self, calculus, scope):
        """Traversal order must not decide a status. Two runs over the
        same rows, including a cycle, must agree."""
        a = _claim(scope, 'cyc A')
        b = _claim(scope, 'cyc B')
        ja = calculus.add_justification(a, 'r', 'asserted', 'test')
        jb = calculus.add_justification(b, 'r', 'asserted', 'test')
        calculus.add_antecedent(ja, b)
        calculus.add_antecedent(jb, a)
        first = {k: v.status for k, v in
                 calculus.label(project_slug=scope['slug']).items()}
        second = {k: v.status for k, v in
                  calculus.label(project_slug=scope['slug']).items()}
        assert first == second and first


class TestWriters:

    def test_a_claim_cannot_contradict_itself(self, calculus, scope):
        cid = _claim(scope, 'self')
        with pytest.raises(ValueError):
            calculus.declare_contradiction(cid, cid, 'nonsense', 'test')

    def test_add_antecedent_does_not_refuse_a_cycle(self, calculus, scope):
        """Write-time rejection cannot be made complete — a cycle can be
        closed by a second writer that sees no cycle locally — so
        detection lives in the reader, which is total."""
        a = _claim(scope, 'ring A')
        b = _claim(scope, 'ring B')
        ja = calculus.add_justification(a, 'r', 'asserted', 'test')
        jb = calculus.add_justification(b, 'r', 'asserted', 'test')
        calculus.add_antecedent(ja, b)
        assert calculus.add_antecedent(jb, a) is not None

    def test_re_asserting_a_route_refreshes_rather_than_duplicating(
            self, calculus, scope):
        cid = _claim(scope, 'claim')
        first = calculus.add_justification(cid, 'r', 'asserted', 'test')
        second = calculus.add_justification(
            cid, 'r', 'tests-all-passed', 'test',
            independence='independent')
        assert first == second
        from db_utils import query_one
        row = query_one("SELECT warrant_kind, independence FROM "
                        "claim_justifications WHERE id = ?", (first,))
        assert row['warrant_kind'] == 'tests-all-passed'
        assert row['independence'] == 'independent'

    def test_set_applicability_accepts_an_unknown_predicate_kind(
            self, calculus, scope):
        """Validating here would make a claim undeclarable by a build
        older than the predicate; the reader already handles it."""
        cid = _claim(scope, 'claim')
        calculus.set_applicability(cid, 'invented-by-a-newer-build',
                                   {'x': 1}, 'test')
        from db_utils import query_one
        assert query_one("SELECT predicate_kind FROM claim_applicability "
                         "WHERE claim_id = ?",
                         (cid,))['predicate_kind'] == 'invented-by-a-newer-build'


class TestTheLattice:
    """The order is the design. If AND/OR stop agreeing with it, every
    status above becomes an accident of the code."""

    def test_and_prefers_the_observed_cut_over_the_unknown(self, calculus):
        assert calculus._weaker(calculus.UNDERCUT,
                                calculus.UNVERIFIABLE) == calculus.UNDERCUT

    def test_or_prefers_the_unknown_route_over_the_cut_one(self, calculus):
        assert calculus._stronger(calculus.UNVERIFIABLE,
                                  calculus.UNDERCUT) == calculus.UNVERIFIABLE

    def test_inapplicable_is_the_bottom(self, calculus):
        for v in calculus.VERDICTS:
            assert calculus._weaker(v, calculus.INAPPLICABLE) == \
                calculus.INAPPLICABLE

    def test_holds_is_the_top(self, calculus):
        for v in calculus.VERDICTS:
            assert calculus._stronger(v, calculus.HOLDS) == calculus.HOLDS

    def test_every_verdict_maps_to_a_status(self, calculus):
        """Total, so a new verdict cannot be added without deciding what
        it means for a claim."""
        assert set(calculus.VERDICTS) == set(calculus._VERDICT_TO_STATUS)
        assert set(calculus._VERDICT_TO_STATUS.values()) <= set(calculus.STATUSES)

    def test_every_verdict_has_a_strength(self, calculus):
        assert set(calculus.VERDICTS) == set(calculus._STRENGTH)
