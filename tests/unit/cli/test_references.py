"""One addressing language, shared by every command.

`src/cli/references.py` exists because each command had invented its
own way of naming a thing — `impact templedb src/logger.py`,
`context entity File/templedb/src/logger.py`, `claims explain 2604`,
`provenance machine zMothership2` — so a user had to know which
subsystem owned a fact before they could ask about it.

The three rules under test are each a bug this repo already had:
a bare path must not be guessed across projects, HEAD must stay a
request rather than a frozen hash, and an unknown prefix must not be
refused.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest

from cli import references as refs


class TestPrefixedForm:

    def test_a_prefixed_file_takes_the_default_project(self):
        r = refs.parse('file:src/logger.py', project='templedb')
        assert r.kind == 'File'
        assert r.external_ref == 'src/logger.py'
        assert r.project == 'templedb'
        assert r.graph_ref == 'templedb/src/logger.py'

    def test_a_global_kind_never_acquires_a_project(self):
        """A slug in a globally-keyed ref would corrupt the lookup."""
        r = refs.parse('machine:zMothership2', project='templedb')
        assert r.kind == 'Machine'
        assert r.project is None
        assert r.graph_ref == 'zMothership2'

    def test_claim_ids_resolve_without_a_project(self):
        r = refs.parse('claim:2604', project='templedb')
        assert r.kind == 'Claim'
        assert r.graph_ref == '2604'

    def test_prefix_matching_is_case_insensitive(self):
        assert refs.parse('File:x', project='p').kind == 'File'
        assert refs.parse('CLAIM:1').kind == 'Claim'


class TestGraphForm:

    def test_the_graphs_own_form_round_trips(self):
        """Output of the `entity` commands must be valid input."""
        r = refs.parse('File/templedb/src/logger.py')
        assert r.kind == 'File'
        assert r.project == 'templedb'
        assert r.external_ref == 'src/logger.py'
        assert r.graph_ref == 'templedb/src/logger.py'

    def test_a_global_kind_in_graph_form(self):
        r = refs.parse('AstBuild/zMothership2/abc123')
        assert r.kind == 'AstBuild'
        assert r.external_ref == 'zMothership2/abc123'
        assert r.project is None

    def test_canonical_is_reparseable(self):
        for text, project in (
            ('file:src/logger.py', 'templedb'),
            ('machine:zMothership2', None),
            ('claim:2604', None),
            ('File/templedb/src/a.py', None),
        ):
            first = refs.parse(text, project=project)
            again = refs.parse(first.canonical())
            assert again.kind == first.kind
            assert again.graph_ref == first.graph_ref, text


class TestBareAndAmbiguous:

    def test_a_bare_path_is_not_guessed_across_projects(self):
        """File entities are keyed '<slug>/<path>'.

        Resolving a bare path against the wrong project would attach a
        question about one project to another project's file — the same
        hazard finding_promotion.resolve_refs refuses.
        """
        r = refs.parse('src/logger.py', default_kind='File')
        assert r.project is None
        assert r.graph_ref is None, "a project-scoped ref invented a slug"
        assert not r.is_complete

    def test_a_bare_path_completes_from_the_project_default(self):
        r = refs.parse('src/logger.py', project='templedb',
                       default_kind='File')
        assert r.graph_ref == 'templedb/src/logger.py'
        assert r.is_complete

    def test_an_explicit_project_outranks_the_default(self):
        """A piped ref must not be re-pointed by the ambient -p."""
        r = refs.parse('File/woofs/src/a.py', project='templedb')
        assert r.project == 'woofs'
        assert r.with_project('templedb').project == 'woofs'

    def test_an_unknown_prefix_is_not_an_error(self):
        """More likely a path containing a colon than a typo."""
        r = refs.parse('weird:thing', default_kind='File', project='p')
        assert r.kind == 'File'
        assert r.external_ref == 'weird:thing'

    def test_empty_input_parses_to_an_empty_ref(self):
        for text in ('', '   ', None):
            assert refs.parse(text).external_ref == ''


class TestRevisions:

    def test_head_stays_a_request_not_a_hash(self):
        """The graph stores observations; 'now' is resolved at use."""
        r = refs.parse('HEAD')
        assert r.kind == 'Commit'
        assert r.external_ref == 'HEAD'

    def test_head_with_offset(self):
        assert refs.parse('HEAD~3').kind == 'Commit'

    def test_a_long_hex_token_reads_as_a_commit(self):
        assert refs.parse('65A4C38C66AD8AC4').kind == 'Commit'

    def test_a_trailing_revision_is_split_off(self):
        r = refs.parse('file:src/logger.py@HEAD~2', project='templedb')
        assert r.external_ref == 'src/logger.py'
        assert r.revision == 'HEAD~2'
        assert r.graph_ref == 'templedb/src/logger.py'

    def test_an_at_sign_inside_a_path_survives(self):
        """node_modules/@scope/pkg must not be amputated."""
        r = refs.parse('file:node_modules/@scope/pkg.js', project='p')
        assert r.external_ref == 'node_modules/@scope/pkg.js'
        assert r.revision is None

    def test_a_default_kind_does_not_hijack_a_revision_arg(self):
        """With a default kind supplied, HEAD is that kind's problem."""
        r = refs.parse('HEAD', default_kind='File', project='p')
        assert r.kind == 'File'


class TestParseMany:

    def test_blank_lines_from_piping_are_dropped(self):
        """`--refs | --stdin` must tolerate a trailing newline."""
        out = refs.parse_many(
            ['file:a.py', '', '  ', 'file:b.py'], project='p')
        assert [r.external_ref for r in out] == ['a.py', 'b.py']

    def test_mixed_kinds_in_one_stream(self):
        out = refs.parse_many(
            ['claim:1', 'machine:zm2', 'file:a.py'], project='p')
        assert [r.kind for r in out] == ['Claim', 'Machine', 'File']


class TestResolution:
    """Resolution is a separate step with its own failure mode."""

    def test_a_resolved_file_reports_its_entity(self, bootstrap_schema):
        import entity_projection
        from db_utils import execute
        entity_projection.upsert_entity(
            'File', 'reftest/src/x.py', 'git', label='x.py')
        try:
            r = refs.parse('file:src/x.py', project='reftest')
            got = refs.resolve(r)
            assert got.ok
            assert got.label == 'x.py'
        finally:
            execute("DELETE FROM entities WHERE external_ref = ?",
                    ('reftest/src/x.py',))

    def test_a_miss_explains_what_was_searched(self, bootstrap_schema):
        r = refs.parse('file:does/not/exist.py', project='reftest')
        got = refs.resolve(r)
        assert not got.ok
        assert 'File/reftest/does/not/exist.py' in got.reason

    def test_an_incomplete_ref_says_what_is_missing(self, bootstrap_schema):
        """The 'File/None/path' class of message is what this avoids."""
        r = refs.parse('src/logger.py', default_kind='File')
        got = refs.resolve(r)
        assert not got.ok
        assert 'needs a project' in got.reason
        assert 'None' not in got.reason
