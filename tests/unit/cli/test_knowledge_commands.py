"""`inspect` and `why`, and `impact --ref`.

These are the reference-addressed front doors. Everything they show was
already reachable, but only if you knew which subsystem owned it —
`entity explore` for a node, `provenance machine` for a host, `claims
explain` for a claim, `impact` for a file.

The property worth pinning is that they stay THIN: they resolve a
reference and delegate, so there is one implementation of each graph
walk rather than two. The tests below therefore check routing and
seed-lowering, not rendering.

`why` on a File or Symbol is the exception — it reads the `mentions`
edges that `finding_promotion` writes, which is what makes "why is this
code like this" answerable from promoted engineering knowledge.
"""
import json
import os
import sys
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def knowledge(bootstrap_schema):
    from cli.commands.knowledge import KnowledgeCommands
    return KnowledgeCommands()


@pytest.fixture
def seeded_file(bootstrap_schema):
    """A project with one File entity and one promoted claim about it."""
    import uuid
    from db_utils import execute, query_one
    from services import finding_promotion as fp
    import entity_projection

    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    slug = f"knowledge-{token}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, commit_timestamp) "
            "VALUES (?, ?, ?, 'test', 'seed', '2026-12-23 00:00:00')",
            (pid, bid, f"KNOW{token[:12].upper()}"))
    cid = query_one("SELECT id FROM vcs_commits WHERE project_id = ?",
                    (pid,))['id']

    entity_projection.upsert_entity(
        'File', f'{slug}/src/thing.py', 'git', label='src/thing.py')

    prov_name = f"fake-knowledge-{token}"
    execute("INSERT INTO agent_providers (name, provider_kind) VALUES (?, ?)",
            (prov_name, 'fake'))
    prov = query_one("SELECT id FROM agent_providers WHERE name = ?",
                     (prov_name,))['id']
    execute("INSERT INTO agent_sessions (session_uuid, provider_id, "
            "project_id, status) VALUES (?, ?, ?, 'completed')",
            (f"knowledge-uuid-{token}", prov, pid))
    sid = query_one("SELECT id FROM agent_sessions WHERE provider_id = ? "
                    "ORDER BY id DESC LIMIT 1", (prov,))['id']

    try:
        execute("INSERT INTO agent_session_sections "
                "(session_id, section, entry_id, entry_json) "
                "VALUES (?, 'findings', 'k1', ?)",
                (sid, json.dumps({"text": "Prices are stored independently.",
                                  "refs": ["src/thing.py"], "id": "k1"})))
        promoted = fp.promote(
            session_id=sid, entry_id='k1', project_id=pid, commit_id=cid,
            project_slug=slug, promoted_by='test')
        assert promoted, "fixture could not promote"
        yield {"slug": slug, "project_id": pid, "commit_id": cid,
               "session_id": sid, "claim_id": promoted["claim_id"]}
    finally:
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (bid,))
        execute("DELETE FROM agent_finding_promotions WHERE session_id = ?",
                (sid,))
        execute("DELETE FROM claim_evidence WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM claim_justifications WHERE claim_id IN "
                "(SELECT id FROM claims WHERE project_id = ?)", (pid,))
        execute("DELETE FROM relations WHERE to_entity_id IN "
                "(SELECT id FROM entities WHERE external_ref LIKE ?)",
                (f"{slug}/%",))
        execute("DELETE FROM claims WHERE project_id = ?", (pid,))
        execute("DELETE FROM entities WHERE external_ref LIKE ?",
                (f"{slug}/%",))
        execute("DELETE FROM entities WHERE kind = 'Claim' AND external_ref "
                "NOT IN (SELECT CAST(id AS TEXT) FROM claims)")
        execute("DELETE FROM agent_session_sections WHERE session_id = ?",
                (sid,))
        execute("DELETE FROM agent_sessions WHERE id = ?", (sid,))
        execute("DELETE FROM agent_providers WHERE id = ?", (prov,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))


class TestInspect:

    def test_a_resolvable_reference_is_inspected(self, seeded_file, knowledge,
                                                 capsys):
        rc = knowledge.inspect(Namespace(
            ref='file:src/thing.py', project=seeded_file['slug'], kind=None,
            trace=False, depth=1, limit=5, json=False))
        assert rc == 0
        out = capsys.readouterr().out
        assert 'src/thing.py' in out

    def test_an_unresolvable_reference_explains_itself(self, knowledge,
                                                       capsys):
        """A miss must name what was searched and how to say it better."""
        rc = knowledge.inspect(Namespace(
            ref='file:no/such.py', project='nonexistent-project', kind=None,
            trace=False, depth=1, limit=5, json=False))
        assert rc == 2
        out = capsys.readouterr().out
        assert 'nothing known about' in out
        assert 'File/nonexistent-project/no/such.py' in out
        # And it teaches the vocabulary rather than just refusing.
        assert 'claim:' in out

    def test_json_output_carries_the_canonical_ref(self, seeded_file,
                                                   knowledge, capsys):
        """`--json` is the machine surface; it must round-trip."""
        from cli import references as refs
        rc = knowledge.inspect(Namespace(
            ref='file:src/thing.py', project=seeded_file['slug'], kind=None,
            trace=False, depth=1, limit=5, json=True))
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload['kind'] == 'File'
        again = refs.parse(payload['canonical'])
        assert again.graph_ref == payload['external_ref']

    def test_inspect_reports_claims_about_the_thing(self, seeded_file,
                                                   knowledge, capsys):
        rc = knowledge.inspect(Namespace(
            ref='file:src/thing.py', project=seeded_file['slug'], kind=None,
            trace=False, depth=1, limit=5, json=False))
        assert rc == 0
        out = capsys.readouterr().out
        assert f"#{seeded_file['claim_id']}" in out


class TestWhy:

    def test_why_a_file_reports_promoted_claims(self, seeded_file, knowledge,
                                                capsys):
        """The point of the whole path: an agent's promoted conclusion
        is what answers "why is this code like this"."""
        rc = knowledge.why(Namespace(
            ref='file:src/thing.py', project=seeded_file['slug'],
            depth=2, limit=5))
        assert rc == 0
        out = capsys.readouterr().out
        assert 'Engineering claims' in out
        assert 'Prices are stored independently.' in out
        # The warrant is shown, so an agent's say-so stays visibly
        # weaker than a checked observation.
        assert 'agent-observation' in out

    def test_why_says_so_when_nothing_has_been_concluded(self, seeded_file,
                                                         knowledge, capsys):
        """Absence must read as absence, not as reassurance."""
        import entity_projection
        from db_utils import execute
        slug = seeded_file['slug']
        entity_projection.upsert_entity(
            'File', f'{slug}/src/quiet.py', 'git', label='src/quiet.py')
        try:
            rc = knowledge.why(Namespace(
                ref='file:src/quiet.py', project=slug, depth=2, limit=5))
            assert rc == 0
            out = capsys.readouterr().out
            assert 'No engineering claims reference this' in out
            assert 'claims promote' in out
        finally:
            execute("DELETE FROM entities WHERE external_ref = ?",
                    (f'{slug}/src/quiet.py',))

    def test_why_a_claim_routes_to_explain(self, seeded_file, knowledge,
                                           capsys):
        rc = knowledge.why(Namespace(
            ref=f"claim:{seeded_file['claim_id']}", project=None,
            depth=2, limit=5))
        assert rc == 0
        out = capsys.readouterr().out
        assert f"claim #{seeded_file['claim_id']}" in out
        assert 'routes' in out

    def test_an_undercut_claim_is_reported_as_undercut(self, seeded_file,
                                                       knowledge, capsys):
        """`why` must not present withdrawn support as standing."""
        from agent import store
        store.remove_section_entry(seeded_file['session_id'], 'findings', 'k1')
        rc = knowledge.why(Namespace(
            ref='file:src/thing.py', project=seeded_file['slug'],
            depth=2, limit=5))
        assert rc == 0
        out = capsys.readouterr().out
        assert 'undercut' in out


class TestImpactRefSeeding:
    """`--ref` lowers onto the seed forms impact already takes."""

    def _lower(self, ref, project_slug=None):
        from cli.commands.impact import ImpactCommands
        args = Namespace(ref=ref, project_slug=project_slug, path=None,
                         symbol=None, commit=None, entity=None, diff=None)
        rc = ImpactCommands()._seed_from_ref(args)
        return rc, args

    def test_a_file_ref_becomes_a_path(self):
        rc, args = self._lower('file:src/logger.py', 'templedb')
        assert rc == 0
        assert args.path == 'src/logger.py'
        assert args.symbol is None

    def test_a_graph_form_file_ref_supplies_the_project(self):
        rc, args = self._lower('File/templedb/src/logger.py')
        assert rc == 0
        assert args.project_slug == 'templedb'
        assert args.path == 'src/logger.py'

    def test_an_explicit_slug_outranks_the_reference(self):
        """A piped ref must not re-point an explicit argument."""
        rc, args = self._lower('File/woofs/src/a.py', 'templedb')
        assert rc == 0
        assert args.project_slug == 'templedb'

    def test_a_symbol_ref_becomes_a_symbol(self):
        rc, args = self._lower('symbol:AgentService', 'templedb')
        assert rc == 0
        assert args.symbol == 'AgentService'
        assert args.path is None

    def test_a_commit_ref_becomes_a_commit(self):
        rc, args = self._lower('commit:HEAD', 'templedb')
        assert rc == 0
        assert args.commit == 'HEAD'

    def test_another_kind_becomes_a_generic_entity(self):
        rc, args = self._lower('machine:zMothership2', 'templedb')
        assert rc == 0
        assert args.entity == 'Machine/zMothership2'

    def test_a_projectless_file_ref_does_not_invent_a_slug(self):
        """Lowering leaves the project unset rather than guessing.

        The refusal itself belongs to `impact`, one level up — see
        test_impact_refuses_without_a_project. What matters here is that
        nothing fabricates a slug, because analysing another project's
        file is worse than declining.
        """
        rc, args = self._lower('file:src/logger.py', None)
        assert rc == 0
        assert args.path == 'src/logger.py'
        assert args.project_slug is None

    def test_impact_refuses_without_a_project(self, bootstrap_schema, capsys):
        from cli.commands.impact import ImpactCommands
        rc = ImpactCommands().impact(Namespace(
            ref='file:src/logger.py', project_slug=None, path=None,
            symbol=None, commit=None, entity=None, diff=None,
            depth=1, limit=3, max_nodes=50, layer=None, no_bridges=True,
            json=False))
        assert rc == 1


class TestBareRefListsWhatExists:
    """`why`/`inspect` with no ref list references instead of exiting.

    argparse rejects a missing positional before any command body runs,
    so the bare form could only print "the following arguments are
    required: ref" -- which names the gap without helping close it, and
    `--help` then answers with the reference GRAMMAR when the question
    is which references exist. `ref` is nargs='?' so the listing can
    run at all; these pin that it keeps running.
    """

    def test_why_with_only_a_project_lists_that_project(self, seeded_file,
                                                        knowledge, capsys):
        slug = seeded_file['slug']
        rc = knowledge.why(Namespace(ref=None, project=slug,
                                     depth=2, limit=5))
        assert rc == 2, "no reference is still a usage failure"
        out = capsys.readouterr().out
        assert f'In project {slug}' in out
        # The File it seeded must be offered, by its prefix.
        assert 'file:' in out
        assert 'Reference forms:' in out

    def test_inspect_shares_the_listing_and_names_itself(self, seeded_file,
                                                         knowledge, capsys):
        """Both commands use one helper; it must not hardcode 'why'."""
        rc = knowledge.inspect(Namespace(
            ref=None, project=seeded_file['slug'], kind=None, trace=False,
            depth=2, limit=5, json=False))
        assert rc == 2
        out = capsys.readouterr().out
        assert 'templedb inspect <ref>' in out
        assert 'templedb why <ref>' not in out

    def test_samples_are_real_refs_not_placeholders(self, seeded_file,
                                                    knowledge, capsys):
        """A `<id>` placeholder would be wrong for half these kinds.

        Only references.NUMERIC_KINDS are row ids, so `machine:<id>`
        and `finding:<id>` would both be false. The listing shows a real
        external_ref instead, which cannot be wrong about its own shape.
        """
        knowledge.why(Namespace(ref=None, project=seeded_file['slug'],
                                depth=2, limit=5))
        out = capsys.readouterr().out
        assert '<id>' not in out, (
            "listing advertises a placeholder id; only NUMERIC_KINDS are "
            "row ids, so this is wrong for machine:/finding:/report:"
        )

    def test_a_listed_file_sample_actually_resolves(self, seeded_file,
                                                    knowledge, capsys):
        """The point of listing: what it prints must work when pasted."""
        slug = seeded_file['slug']
        knowledge.why(Namespace(ref=None, project=slug, depth=2, limit=5))
        out = capsys.readouterr().out

        # Lines are '<count>  <prefix>:<ref>', so take the last token.
        sample = None
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[-1].startswith('file:'):
                sample = parts[-1]
                break
        assert sample, f"no file: sample offered in:\n{out}"

        rc = knowledge.why(Namespace(ref=sample, project=slug,
                                     depth=2, limit=5))
        assert rc == 0, f"listing offered {sample!r} but it does not resolve"
        assert 'nothing known about' not in capsys.readouterr().out

    def test_no_project_says_how_to_get_one(self, bootstrap_schema,
                                            knowledge, capsys, monkeypatch):
        """Without -p the project-scoped kinds cannot be listed at all.

        Must say so rather than printing an empty section, and must
        still offer the globally-keyed kinds -- those need no project.
        """
        monkeypatch.chdir(os.path.dirname(os.path.abspath(__file__)))
        rc = knowledge.why(Namespace(ref=None, project=None,
                                     depth=2, limit=5))
        assert rc == 2
        out = capsys.readouterr().out
        assert '-p <slug>' in out
        assert 'In project' not in out

    def test_empty_string_ref_is_treated_as_absent(self, seeded_file,
                                                   knowledge, capsys):
        """`-p x ''` must not fall through to the resolver.

        references.parse returns an incomplete ref for '', so the
        resolver would report "nothing known about ''" -- technically
        true and useless. The listing is the better answer.
        """
        rc = knowledge.why(Namespace(ref='', project=seeded_file['slug'],
                                     depth=2, limit=5))
        assert rc == 2
        assert 'no reference given' in capsys.readouterr().out
