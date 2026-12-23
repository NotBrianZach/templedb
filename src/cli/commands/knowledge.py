#!/usr/bin/env python3
"""`inspect` and `why` — the two commands that take any reference.

Everything TempleDB knows is already reachable, but only if you know
which subsystem owns it: `entity explore` for a graph node, `provenance
machine` for a host, `claims explain` for a claim, `impact` for a file.
These two commands remove that prerequisite. They accept the shared
reference language in `cli/references.py` and route to the machinery
that already exists:

    templedb inspect file:src/logger.py      what do we know about this?
    templedb why claim:2604                  why is this the way it is?
    templedb why machine:zMothership2
    templedb why symbol:AgentService

Deliberately thin. Neither command computes anything of its own beyond
the claim lookup below — `graph_explore`, `graph_trace` and
`ClaimsCommands.explain` keep their single implementations, and these
delegate by building the Namespace each already expects, the same way
every `provenance` workflow does. A second renderer for the same graph
walk would be a second thing to keep correct.

The one genuinely new view is `why` on a File or Symbol, which is also
the only place the `mentions` edges written by `finding_promotion` are
read. That edge is what makes "why is this code like this" answerable
from promoted engineering knowledge rather than from commit messages:
an agent recorded a conclusion, somebody promoted it to a scoped claim,
and the claim points at the file it is about.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from cli import references as refs
from logger import get_logger

logger = get_logger(__name__)


def _project_default(args) -> str:
    """The project to complete bare references with.

    `-p` wins; otherwise the current directory, if it happens to be a
    tracked project root. Inferring from cwd is a convenience and never
    a guess that can mislead: a reference that names its own slug
    outranks this (see `EntityRef.with_project`), and when nothing
    matches, resolution reports "needs a project" rather than searching
    an arbitrary one.
    """
    explicit = getattr(args, 'project', None)
    if explicit:
        return explicit
    try:
        import os
        from db_utils import query_one
        here = os.path.realpath(os.getcwd())
        row = query_one(
            "SELECT slug FROM projects WHERE repo_url = ? LIMIT 1", (here,))
        return row['slug'] if row else None
    except Exception:
        return None


class KnowledgeCommands(Command):
    """Reference-addressed views over the entity graph and the calculus."""

    def __init__(self):
        super().__init__()
        self._entity = None
        self._claims = None

    # Built lazily: entity.py is large and neither command needs it
    # until a reference has actually resolved.
    @property
    def entity(self):
        if self._entity is None:
            from cli.commands.entity import EntityCommands
            self._entity = EntityCommands()
        return self._entity

    @property
    def claims(self):
        if self._claims is None:
            from cli.commands.claims import ClaimsCommands
            self._claims = ClaimsCommands()
        return self._claims

    # ---- shared resolution -----------------------------------------

    def _resolve(self, args, default_kind=None):
        """Parse and resolve `args.ref`, printing a usable miss message."""
        ref = refs.parse(args.ref, project=_project_default(args),
                         default_kind=default_kind)
        got = refs.resolve(ref, default_kind=default_kind)
        if not got.ok:
            print(f"\n  nothing known about {args.ref!r}")
            print(f"  {got.reason}")
            print(f"\n  References look like: file:src/logger.py, "
                  f"symbol:AgentService, claim:2604, machine:zMothership2, "
                  f"commit:HEAD")
            print(f"  A bare path needs a project: pass -p <slug> or run "
                  f"from the project root.\n")
        return got

    # ---- no reference given ----------------------------------------

    @staticmethod
    def _sample_ref(kind, project):
        """One real, paste-ready external_ref for a kind.

        A real sample rather than a `<id>` placeholder because the
        placeholder is wrong for half these kinds: only
        `references.NUMERIC_KINDS` are row ids, so `machine:<id>` and
        `finding:<id>` would both be lies. Showing what is actually in
        the column cannot be wrong about its own shape.

        Prefers a ref with something after the last ':' — Symbol refs
        are '<slug>:<file>:<name>' and the alphabetically-first one
        usually has an empty name, which reads as a formatting bug
        rather than as a symbol.
        """
        from db_utils import query_one
        where, params = "kind = ?", [kind]
        if project and kind in refs.PROJECT_SCOPED_KINDS:
            where += " AND external_ref LIKE ? || '/%'"
            params.append(project)
        elif project:
            where += " AND external_ref LIKE ? || ':%'"
            params.append(project)
        row = query_one(
            f"SELECT external_ref FROM entities WHERE {where} "
            f"AND external_ref NOT LIKE '%:' "
            f"ORDER BY length(external_ref) LIMIT 1", tuple(params))
        if not row:
            row = query_one(
                f"SELECT external_ref FROM entities WHERE {where} "
                f"ORDER BY length(external_ref) LIMIT 1", tuple(params))
        return row['external_ref'] if row else '<ref>'

    def _list_refs(self, args, command):
        """Show what can actually be referenced, instead of a usage error.

        `ref` is `nargs='?'` purely so this can run. argparse rejects a
        missing positional before any command body executes, so the bare
        form could only ever print "the following arguments are
        required: ref" — which names the gap without helping close it,
        and `--help` then answers with the reference GRAMMAR while the
        question is which references exist.

        Counts come from the graph rather than from a fixed list, so
        this cannot drift into advertising kinds that were never
        ingested. A kind nobody has ingested is exactly the one a reader
        would otherwise waste a command discovering.
        """
        from db_utils import query_all

        project = _project_default(args)

        print(f"\n  templedb {command} <ref>  — no reference given.\n")

        if project:
            # File and Commit are the project-scoped kinds, keyed
            # '<slug>/<rest>'; everything else is globally keyed, so a
            # slug filter would match nothing rather than narrowing.
            rows = query_all(
                """SELECT kind, COUNT(*) AS n, MIN(external_ref) AS sample
                     FROM entities
                    WHERE external_ref LIKE ? || '/%'
                       OR external_ref LIKE ? || ':%'
                 GROUP BY kind ORDER BY n DESC""",
                (project, project))
            if rows:
                print(f"  In project {project}:")
                for r in rows:
                    prefix = refs.KIND_TO_PREFIX.get(r['kind'], r['kind'])
                    sample = self._sample_ref(r['kind'], project)
                    # Strip the slug the ref language re-adds from -p, so
                    # the example is paste-ready rather than illustrative.
                    if sample and r['kind'] in refs.PROJECT_SCOPED_KINDS:
                        sample = sample[len(project) + 1:]
                    print(f"    {r['n']:>6}  {prefix}:{sample}")
                print()
            else:
                print(f"  Project {project} has no entities in the graph "
                      f"yet — try `templedb ingest all`.\n")
        else:
            print(f"  No project scope. `-p <slug>` or run from a project "
                  f"root to list a project's files and commits.\n")

        # The globally-keyed kinds, which no -p narrows. Only those with
        # rows: an empty kind is a dead end dressed as an option.
        globals_ = query_all(
            """SELECT kind, COUNT(*) AS n FROM entities
                WHERE kind IN ('Claim','Machine','Report','EditIntent',
                               'Decision','TestRun','AgentFinding')
             GROUP BY kind HAVING n > 0 ORDER BY n DESC""")
        if globals_:
            print(f"  Not project-scoped (no -p needed):")
            for r in globals_:
                prefix = refs.KIND_TO_PREFIX.get(r['kind'], r['kind'])
                sample = self._sample_ref(r['kind'], None)
                print(f"    {r['n']:>6}  {prefix}:{sample}")
            print()

        print(f"  Reference forms: file:src/logger.py  symbol:AgentService  "
              f"claim:2604")
        print(f"                   machine:zMothership2  commit:HEAD  "
              f"Kind/slug/path")
        print(f"  Every prefix: {', '.join(sorted(refs.PREFIX_TO_KIND))}\n")
        return 2

    # ---- inspect ----------------------------------------------------

    def inspect(self, args):
        """What do we know about this?"""
        if not getattr(args, 'ref', None):
            return self._list_refs(args, 'inspect')
        got = self._resolve(args, default_kind=getattr(args, 'kind', None))
        if not got.ok:
            return 2

        ref = got.ref
        if args.json:
            print(json.dumps({
                'kind': ref.kind,
                'external_ref': ref.graph_ref,
                'canonical': ref.canonical(),
                'entity_id': got.entity_id,
                'label': got.label,
                'claims': self._claims_mentioning(got.entity_id),
            }, indent=2, default=str))
            return 0

        if args.trace:
            return self.entity.graph_trace(argparse.Namespace(
                entity=f"{ref.kind}/{ref.graph_ref}",
                depth=args.depth, direction='out', via=None,
                limit=args.limit))

        rc = self.entity.graph_explore(argparse.Namespace(
            entity=f"{ref.kind}/{ref.graph_ref}"))
        self._print_claims(got.entity_id)
        return rc

    # ---- why --------------------------------------------------------

    def why(self, args):
        """Why is this the way it is?

        Routes to the provenance workflow that already answers the
        question for this kind. The kinds with no preset workflow fall
        through to the promoted-knowledge view, which is the general
        answer and the only one that reads engineering conclusions
        rather than graph topology.
        """
        if not getattr(args, 'ref', None):
            return self._list_refs(args, 'why')
        got = self._resolve(args)
        if not got.ok:
            return 2
        ref = got.ref
        depth, limit = args.depth, args.limit

        if ref.kind == 'Claim':
            return self.claims.explain(
                argparse.Namespace(claim_id=int(ref.external_ref)))

        if ref.kind == 'Commit':
            return self.entity.graph_trace(argparse.Namespace(
                entity=f"Commit/{ref.graph_ref}", depth=depth,
                direction='in',
                via='motivated,from-commit,built-from,applied-to',
                limit=limit))

        if ref.kind == 'Machine':
            return self.entity.graph_trace(argparse.Namespace(
                entity=f"Machine/{ref.graph_ref}", depth=depth,
                direction='out', via='ran,built-from,installs,contains',
                limit=limit))

        if ref.kind == 'Report':
            return self.entity.graph_trace(argparse.Namespace(
                entity=f"Report/{ref.graph_ref}", depth=depth,
                direction='out', via='motivated,contains', limit=limit))

        if ref.kind == 'EditIntent':
            return self.entity.graph_trace(argparse.Namespace(
                entity=f"EditIntent/{ref.graph_ref}", depth=depth,
                direction='out', via='applied-to,proposed-for', limit=limit))

        # File, Symbol, and anything else: what has anybody concluded
        # about this, and what did those conclusions rest on.
        return self._why_from_knowledge(got, limit)

    def _why_from_knowledge(self, got, limit):
        ref = got.ref
        print(f"\n═════ {ref.canonical()} ═════")
        if got.label:
            print(f"  {got.label}")

        claims = self._claims_mentioning(got.entity_id, limit=limit)
        if claims:
            print(f"\n  Engineering claims ({len(claims)}):")
            for c in claims:
                mark = {'standing': '✓', 'undercut': '⊘',
                        'contested': '!', 'contradicted': '✗'}.get(
                            c['status'], '·')
                print(f"    {mark} claim #{c['claim_id']}  [{c['status']}]"
                      f"  {c['warrant_kind']}")
                print(f"        {c['statement'][:96]}")
                if c['asserted_by']:
                    print(f"        asserted by {c['asserted_by']}"
                          f" @ {c['commit_hash'] or '?'}")
        else:
            print("\n  No engineering claims reference this.")
            print("    Nothing has been promoted about it — an agent can "
                  "record a finding and promote it with "
                  "`templedb claims promote`.")

        # Topology second: it is always available and always less
        # informative than somebody's stated conclusion.
        print("\n  Graph neighbourhood:")
        self.entity.graph_explore(argparse.Namespace(
            entity=f"{ref.kind}/{ref.graph_ref}"))
        return 0

    # ---- the claim lookup -------------------------------------------

    def _claims_mentioning(self, entity_id, limit=20):
        """Claims pointing at this entity via a `mentions` edge.

        `mentions` is written by `finding_promotion._link_resolved_refs`
        when a promoted finding's refs resolve, so this is exactly the
        set of promoted engineering conclusions about this thing. Status
        comes from the calculus rather than being recomputed here — a
        second opinion about whether a claim still stands is the last
        thing this surface needs.
        """
        if not entity_id:
            return []
        try:
            from db_utils import query_all
            rows = query_all(
                """SELECT c.id AS claim_id, c.statement, c.warrant_kind,
                          c.asserted_by, vc.commit_hash
                     FROM relations r
                     JOIN entities ce ON ce.id = r.from_entity_id
                                     AND ce.kind = 'Claim'
                     JOIN claims c ON c.id = CAST(ce.external_ref AS INTEGER)
                LEFT JOIN vcs_commits vc ON vc.id = c.commit_id
                    WHERE r.to_entity_id = ? AND r.kind = 'mentions'
                    ORDER BY c.id DESC
                    LIMIT ?""",
                (entity_id, limit))
        except Exception as e:
            logger.debug(f"claim lookup failed for entity {entity_id}: {e}")
            return []

        statuses = self._claim_statuses([r['claim_id'] for r in rows])
        out = []
        for r in rows:
            out.append({
                'claim_id': r['claim_id'],
                'statement': r['statement'],
                'warrant_kind': r['warrant_kind'],
                'asserted_by': r['asserted_by'],
                'commit_hash': (r['commit_hash'] or '')[:12] or None,
                'status': statuses.get(r['claim_id'], 'unknown'),
            })
        return out

    def _claim_statuses(self, claim_ids):
        """Label the whole set in one call, not one call per claim.

        `claim_calculus.label` loads a claim set in five queries and
        labels in memory, so calling it per claim turns a fixed cost
        into a linear one. It returns {claim_id: ClaimLabel} and pulls
        in antecedents the closure needs, which is why the lookup below
        is a `.get` rather than positional.

        No `head_commit_id` is passed, deliberately: that yields
        coverage='head-unknown', and `label` declines to resolve HEAD
        itself because three places already answer that question three
        ways. This surface reports support status, not currency —
        `claims list` is where coverage is the question.
        """
        if not claim_ids:
            return {}
        try:
            from services import claim_calculus
            labelled = claim_calculus.label(list(claim_ids))
            return {cid: lab.status for cid, lab in labelled.items()}
        except Exception as e:
            logger.debug(f"claim statuses unavailable: {e}")
            return {}

    def _print_claims(self, entity_id):
        claims = self._claims_mentioning(entity_id)
        if not claims:
            return
        print(f"\n  claims ({len(claims)}):")
        for c in claims:
            print(f"    #{c['claim_id']:<6} [{c['status']}] "
                  f"{c['statement'][:80]}")


def register(cli):
    """Register `templedb inspect` and `templedb why`."""
    cmd = KnowledgeCommands()

    ins = cli.register_command(
        'inspect', None,
        help_text='What do we know about this? (any entity reference)')
    # nargs='?' so the bare form reaches the command and can list what
    # exists. argparse would otherwise exit on the missing positional
    # before any code ran — see `_list_refs`.
    ins.add_argument(
        'ref', nargs='?',
        help='file:src/x.py | symbol:Foo | claim:2604 | machine:host | '
             'commit:HEAD | Kind/slug/path. A bare path needs -p or a '
             'project cwd. Omit to list what can be referenced.')
    ins.add_argument('-p', '--project', help='Project scope for bare refs')
    ins.add_argument('--kind', help='Assume this entity kind for a bare ref')
    ins.add_argument('--trace', action='store_true',
                     help='Walk outward instead of showing one hop')
    ins.add_argument('--depth', default=3)
    ins.add_argument('--limit', default=15)
    ins.add_argument('--json', action='store_true')
    cli.commands['inspect'] = cmd.inspect

    why = cli.register_command(
        'why', None,
        help_text='Why is this the way it is? (claims, then provenance)')
    why.add_argument(
        'ref', nargs='?',
        help='Same reference language as `inspect`. Claims, commits, '
             'machines, reports and intents route to their provenance '
             'workflow; everything else reports promoted claims. Omit to '
             'list what can be referenced.')
    why.add_argument('-p', '--project', help='Project scope for bare refs')
    why.add_argument('--depth', default=3)
    why.add_argument('--limit', default=15)
    cli.commands['why'] = cmd.why
