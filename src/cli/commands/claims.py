#!/usr/bin/env python3
"""Claims: what we know about a revision, and how firmly.

Phase 1 read surface (docs/CLAIMS_AND_WARRANTS.md). Deliberately a
table, not a graph view: claim graphs are shallow (a claim rests on one
or two evidence rows) and wide (thousands of claims), which is the shape
node-link diagrams are worst at. Browsing the edges is already free via
`templedb entity show Claim <id>` — claims are mirrored as entities.

CLI:
  templedb claims list <slug>     -- coverage table, HEAD-covering first
  templedb claims show <id>       -- one claim, its scope and evidence
  templedb claims status <slug>   -- six-valued label (claim calculus)
  templedb claims explain <id>    -- every route and defeater
  templedb claims stale <slug>    -- claims resting on inputs that moved
  templedb claims promote ...     -- an agent finding becomes evidence
  templedb claims promotions <id> -- what one session's findings became

`stale` is the content axis and the other four are the revision axis;
docs/INCREMENTAL_VERIFICATION.md argues why neither implies the other.

`promote` is the write surface, and the only one here: it is the
deliberate act that moves a proposition out of an agent's working memory
(`agent_session_sections`, informal, session-scoped, deleted on
retraction) and into the calculus (scoped, warranted, defeasible).
Migration 166 argues why that act is manual and why a bulk backfill of
the 4,470 existing findings would be a lie.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class ClaimsCommands(Command):
    """Inspect recorded claims."""

    def list(self, args):
        from services.claims_service import coverage, ready
        if not ready():
            print("claims tables not present — migration 116 has not been "
                  "applied yet (needs `templedb publish run templedb` and a "
                  "nix rebuild; the migrator reads site-packages/migrations).")
            return 1

        rows = coverage(args.project_slug, limit=args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        if not rows:
            print(f"No claims recorded for '{args.project_slug}'.")
            print("Claims are asserted automatically by work that produces "
                  "evidence (test runs, AST builds) — run some.")
            return 0

        # Three states, not two. A defeated claim is neither covering
        # HEAD nor merely silent about it: something observed at the very
        # commit it is scoped to contradicts it. Counting it as covering
        # — which is what happened while `undercuts` had no writer — told
        # the reader the opposite of what the system knew.
        covering = sum(1 for r in rows if r["covers_head"])
        defeated = sum(1 for r in rows if r["defeated"])
        older = len(rows) - covering - defeated
        tally = f"{covering} covering HEAD, {older} at older revisions"
        if defeated:
            tally += f", {defeated} defeated"
        print(f"\n{len(rows)} claim(s) for {args.project_slug}: {tally}\n")
        for r in rows:
            if r["defeated"]:
                mark = "DEFEATED"
            elif r["covers_head"]:
                mark = "HEAD"
            else:
                mark = r["revision"]
            flag = "!" if r["undercutting"] else " "
            print(f"  [{mark:>12}]{flag} #{r['id']}  {r['statement']}")
            scope = f"warrant={r['warrant_kind']}  by={r['asserted_by']}"
            if r["host_name"]:
                scope += f"  host={r['host_name']}"
            print(f"                  {scope}")
            if r["defeated"]:
                print(f"                  contradicted at its own revision "
                      f"{r['revision']} by {r['undercutting']} later "
                      f"observation(s) — `templedb claims show {r['id']}`")
            elif not r["covers_head"]:
                print(f"                  still true at {r['revision']}; "
                      f"says nothing about HEAD")
            print()
        return 0

    def show(self, args):
        from db_utils import query_all, query_one
        claim = query_one("""
            SELECT c.*, p.slug, substr(vc.commit_hash, 1, 12) AS revision
              FROM claims c
              JOIN projects p ON p.id = c.project_id
              JOIN vcs_commits vc ON vc.id = c.commit_id
             WHERE c.id = ?""", (args.claim_id,))
        if not claim:
            print(f"No claim #{args.claim_id}.")
            return 1

        print(f"\nclaim #{claim['id']}: {claim['statement']}\n")
        print(f"  scope      {claim['slug']} @ {claim['revision']}"
              + (f" on {claim['host_name']}" if claim["host_name"] else ""))
        print(f"  warrant    {claim['warrant_kind']}")
        if claim["warrant_gloss"]:
            print(f"             {claim['warrant_gloss']}")
        # Both timestamps. A claim re-asserted hourly for a day and one
        # written once read identically from created_at alone, and the
        # re-assertion is the thing a reader needs in order to tell "last
        # confirmed recently" from "asserted once in October".
        print(f"  asserted   {claim['asserted_by']} at {claim['created_at']}")
        if claim["updated_at"] and claim["updated_at"] != claim["created_at"]:
            print(f"  confirmed  last re-asserted {claim['updated_at']}")
        if claim["report_ref"]:
            print(f"  report     {claim['report_ref']}")
        if claim["inputs_json"]:
            print(f"  inputs     {claim['inputs_json']}")

        # 'undercuts' first. Contrary evidence that sorts below forty
        # supporting rows is contrary evidence nobody reads.
        evidence = query_all(
            "SELECT evidence_kind, evidence_ref, role, observed_at "
            "FROM claim_evidence WHERE claim_id = ? "
            "ORDER BY role = 'supports', observed_at DESC", (args.claim_id,))
        undercutting = [e for e in evidence if e['role'] == 'undercuts']
        print(f"\n  evidence ({len(evidence)}):")
        for e in evidence or []:
            print(f"    {e['role']:<10} {e['evidence_kind']} {e['evidence_ref']}"
                  f"  {e['observed_at'] or ''}")
        if not evidence:
            print("    (none — this claim is an assertion, not an observation)")
        if undercutting:
            print(f"\n  ⚠ DEFEATED — {len(undercutting)} observation(s) at this "
                  f"same revision contradict this claim. It was true when "
                  f"asserted and is not being retracted; the contrary "
                  f"evidence is recorded alongside it.")

        print("\n  Phase 1 records warrants but does not check them; there is "
              "no verdict here yet.\n")
        return 0

    # ── the calculus (migration 159) ─────────────────────────────────
    #
    # `list` is deliberately left alone. Its three states are a
    # documented read of phase 1's data and other things cite it; the
    # calculus is a second, finer reading on the same rows rather than a
    # replacement, and quietly changing what `list` prints would
    # re-label 2,533 claims in a command whose output people have read
    # before.

    def status(self, args):
        """Six-valued status for a project's claims."""
        from services import claim_calculus as cc
        if not cc.ready():
            print("claim calculus tables not present — migration 159 has "
                  "not been applied yet (needs `templedb publish run "
                  "templedb` and a nix rebuild; the migrator reads "
                  "site-packages/migrations).")
            return 1

        head = (None if args.ignore_head
                else cc.head_commit_id(args.project_slug))
        labels = cc.label(project_slug=args.project_slug,
                          head_commit_id=head, limit=args.limit)

        # Say what was dropped. `label()` keeps the newest claims when
        # the limit bites, but a reader who is told "0 contested" without
        # being told the pass only saw the newest N has been handed a
        # clean bill of health for a subset.
        from db_utils import query_one
        total = query_one(
            "SELECT COUNT(*) AS n FROM claims c JOIN projects p "
            "ON p.id = c.project_id WHERE p.slug = ?",
            (args.project_slug,))
        truncated = (total['n'] - args.limit) if total else 0

        if args.status:
            labels = {k: v for k, v in labels.items()
                      if v.status == args.status}
        if args.json:
            print(json.dumps([lab._asdict() for lab in
                              sorted(labels.values(),
                                     key=lambda l: l.claim_id)],
                             indent=2, default=list))
            return 0
        if not labels:
            print(f"No claims to label for '{args.project_slug}'.")
            return 0

        tally = cc.summarise(labels)
        print(f"\n{len(labels)} claim(s) for {args.project_slug}")
        print("  " + "  ".join(f"{k}={v}" for k, v in tally.items() if v))
        if truncated > 0:
            print(f"  (newest {args.limit} of {total['n']} claims — "
                  f"{truncated} older claim(s) not labelled; raise --limit)")
        if head is None:
            # Said once, loudly. A coverage column that silently means
            # "nobody asked" is the failure this whole surface is about.
            print("  (no HEAD resolved — coverage is reported as "
                  "head-unknown, not as current)")
        print()

        order = {s: i for i, s in enumerate(
            (cc.CONTRADICTED, cc.UNDERCUT, cc.CONTESTED, cc.UNKNOWN,
             cc.INAPPLICABLE, cc.STANDING))}
        for lab in sorted(labels.values(),
                          key=lambda l: (order.get(l.status, 9),
                                         -l.claim_id)):
            print(f"  [{lab.status:>13}/{lab.coverage:<12}] #{lab.claim_id}  "
                  f"{lab.statement}")
            routes = ", ".join(
                f"{r.label}={r.verdict}"
                f"({r.supporting}+/{r.undercutting}-"
                f"{'/' + str(len(r.antecedents)) + 'dep' if r.antecedents else ''})"
                for r in lab.routes)
            print(f"                                 rev={lab.revision}  "
                  f"routes: {routes or '(none)'}")
            if lab.status != lab.support_status:
                print(f"                                 support alone was "
                      f"{lab.support_status}")
            for reason in lab.reasons[:3]:
                print(f"                                 · {reason}")
            print()
        return 0

    def explain(self, args):
        """Full derivation for one claim, plus what falls with it."""
        from services import claim_calculus as cc
        from db_utils import query_one
        if not cc.ready():
            print("claim calculus tables not present — migration 159 has "
                  "not been applied yet.")
            return 1
        row = query_one(
            "SELECT p.slug FROM claims c JOIN projects p ON p.id = c.project_id "
            "WHERE c.id = ?", (args.claim_id,))
        if not row:
            print(f"No claim #{args.claim_id}.")
            return 1
        head = cc.head_commit_id(row['slug'])
        # The whole closure comes back, not just this claim: a
        # dependant's answer is unreadable without its antecedents'.
        labels = cc.label(claim_ids=[args.claim_id], head_commit_id=head)
        lab = labels.get(args.claim_id)
        if not lab:
            print(f"Claim #{args.claim_id} could not be labelled.")
            return 1

        print(f"\nclaim #{lab.claim_id}: {lab.statement}\n")
        print(f"  status        {lab.status}")
        if lab.status != lab.support_status:
            print(f"  from support  {lab.support_status} "
                  f"(before applicability and rebuttal)")
        print(f"  coverage      {lab.coverage}  (scope revision "
              f"{lab.revision})")
        print(f"  applicability {lab.applicability} — "
              f"{lab.applicability_detail}")
        if lab.cycle:
            print("  cycle         "
                  + " -> ".join(f"#{c}" for c in lab.cycle)
                  + f" -> #{lab.cycle[0]}")
        if lab.rebutted_by:
            print("  rebutted by   "
                  + ", ".join(f"#{c}" for c in lab.rebutted_by))

        print(f"\n  routes ({len(lab.routes)}):")
        for r in lab.routes:
            tag = ("synthesised default" if r.justification_id is None
                   else f"#{r.justification_id}")
            print(f"    {r.label} [{tag}]  {r.verdict}")
            print(f"      warrant={r.warrant_kind}  "
                  f"independence={r.independence}")
            print(f"      {r.supporting} supporting, {r.undercutting} "
                  f"undercutting, {r.missing_evidence} missing")
            for aid in r.antecedents:
                dep = labels.get(aid)
                print(f"      depends on #{aid} — "
                      + (dep.status if dep else "unresolvable"))
            for reason in r.reasons:
                print(f"      · {reason}")

        if lab.reasons:
            print("\n  why:")
            for reason in lab.reasons:
                print(f"    · {reason}")

        dependants = cc.dependants_of(args.claim_id)
        if dependants:
            print(f"\n  {len(dependants)} claim(s) rest on this one:")
            for d in dependants:
                dl = labels.get(d['id'])
                print(f"    #{d['id']} via route '{d['route']}' — "
                      + (dl.status if dl else "not labelled here")
                      + f"  {d['statement'][:60]}")
        print()
        return 0

    def stale(self, args):
        """Which claims rest on inputs that have since moved.

        A different question from `claims list`, and the two can
        disagree in both directions. `list` asks "does this claim still
        cover HEAD" — about revisions. This asks "are the inputs its
        evidence was observed against still the inputs that are there" —
        about content. A claim covers HEAD and is input-stale whenever a
        `file set` lands without a commit, which on this project is most
        of the time; a claim is input-current while covering nothing two
        commits later, if neither commit touched what the check reads.

        `unknown` is a first-class verdict here and is NOT reassurance.
        Every claim asserted by `doctor entities` is unknown, because
        doctor records no input digest — only `templedb verify` does. The
        honest reading of a mostly-unknown table is "this surface has not
        been used yet", and saying so is the point.
        """
        from services import verification_service as vs
        result = vs.stale_claims(args.project_slug, limit=args.limit)
        if args.json:
            print(json.dumps(result, indent=2, default=str))
            return 0

        print(f"\n═════ Claim input staleness: {args.project_slug} ═════")
        if not result['table_present']:
            print("  ! migration 160 is not applied, so no input digest has "
                  "ever been recorded. Every doctor-invariant claim below "
                  "is `unknown` for that reason alone.")
        counts = result['counts']
        order = ('stale', 'unknown', 'defeated', 'current')
        print("  " + "   ".join(
            f"{v}={counts.get(v, 0)}" for v in order if counts.get(v)))
        if result['out_of_scope']:
            print(f"  {result['out_of_scope']} claim(s) out of scope — not "
                  f"`doctor-invariant`, so this command has nothing to say "
                  f"about them")
        print("\n  " + vs.STALENESS_GLOSS['unknown'])

        shown = [c for c in result['claims']
                 if args.verdict is None or c['verdict'] == args.verdict]
        rank = {v: i for i, v in enumerate(order)}
        shown.sort(key=lambda c: (rank.get(c['verdict'], 9), -c['claim_id']))
        mark = {'stale': '✗', 'current': '✓', 'unknown': '?',
                'defeated': '⊘'}
        print()
        for c in shown:
            print(f"  {mark.get(c['verdict'], '·')} #{c['claim_id']:<6} "
                  f"{(c['check'] or '?'):<44} {c['verdict']}")
            if c['why']:
                print(f"        {c['why']}")
            if c['moved']:
                print(f"        moved: {', '.join(c['moved'])}")
        if not shown:
            print("  (no claim matched)")
        print()
        return 0

    # ── Promotion: agent working memory -> scoped claim ──────────────

    def promote(self, args):
        """Promote one agent finding into evidence for a scoped claim.

        The deliberate act migration 166 exists for. Nothing promotes
        itself: a finding says "I noticed this", a claim says "this
        holds at revision R, and here is why", and the second is a
        stronger speech act that somebody has to perform.
        """
        from db_utils import query_one
        from services import finding_promotion as fp

        if not fp.ready():
            print("promotion table not present — migration 166 has not been "
                  "applied yet.")
            return 1

        project = query_one("SELECT id, slug FROM projects WHERE slug = ?",
                            (args.project_slug,))
        if not project:
            print(f"no such project: {args.project_slug}")
            return 1

        commit_id = args.commit_id
        if commit_id is None:
            # Resolve the project's branch head, and say which revision
            # was chosen -- a promoted claim's scope is the whole point,
            # so it must never be silently guessed.
            row = query_one(
                """SELECT c.id, c.commit_hash FROM vcs_commits c
                     JOIN vcs_branches b ON b.id = c.branch_id
                    WHERE c.project_id = ? AND b.is_default = 1
                    ORDER BY c.id DESC LIMIT 1""",
                (project["id"],))
            if not row:
                print("no commit to scope this claim to; pass --commit-id")
                return 1
            commit_id = row["id"]
            print(f"  scoping to {row['commit_hash'][:12]} (branch head)")

        result = fp.promote(
            session_id=args.session_id,
            entry_id=args.entry_id,
            project_id=project["id"],
            project_slug=project["slug"],
            commit_id=commit_id,
            statement=args.statement,
            promoted_by=args.by,
            host_name=args.host,
            justification_label=args.justification,
        )
        if not result:
            print(f"  nothing promoted — no finding {args.entry_id!r} in "
                  f"session {args.session_id}, or it has no text")
            return 1

        print(f"\n  claim #{result['claim_id']}  {result['statement']}")
        print(f"  warrant: {fp.WARRANT} (an agent's report, not a check)")
        print(f"  refs:    {result['refs_resolved']}/{result['refs_total']} "
              f"resolved to graph entities")
        for r in result['refs']:
            mark = '✓' if r['resolved'] else '?'
            kind = r['kind'] or 'unresolved'
            print(f"    {mark} {r['ref']}  [{kind}]")
        if result['refs_total'] and not result['refs_resolved']:
            print("  ! no reference resolved, so this claim rests on the "
                  "agent's word alone")
        print()
        return 0

    def promotions(self, args):
        """What a session's findings became, and what has since been cut."""
        from services import finding_promotion as fp
        if not fp.ready():
            print("promotion table not present — migration 166 has not been "
                  "applied yet.")
            return 1
        rows = fp.promotions_for_session(args.session_id)
        if args.json:
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
            return 0
        print(f"\n═════ Promoted findings: session {args.session_id} ═════")
        if not rows:
            print("  (none — this session's findings are still working "
                  "memory only)\n")
            return 0
        for r in rows:
            state = 'retracted' if r['retracted_at'] else 'standing'
            mark = '⊘' if r['retracted_at'] else '✓'
            print(f"  {mark} claim #{r['claim_id']:<6} {state:<10} "
                  f"refs {r['refs_resolved']}/{r['refs_total']}")
            print(f"      {r['finding_text'][:100]}")
            if r['retracted_at']:
                print(f"      undercut {r['retracted_at']} by "
                      f"{r['retracted_by']}")
        print()
        return 0


def register(cli):
    """Register templedb claims command tree."""
    # Imported here rather than lazily inside the handler, unlike every
    # other import in this file: argparse needs the status vocabulary at
    # *registration* time to validate --status, and a hand-copied literal
    # would drift from the module that defines the lattice. The module
    # has no heavy imports of its own, so this costs a dict lookup.
    from services.claim_calculus import STATUSES

    cmd = ClaimsCommands()
    parser = cli.register_command(
        'claims', None, help_text='Recorded claims and their revision scope')
    sub = parser.add_subparsers(dest='claims_subcommand', required=True)

    ls = sub.add_parser('list', help='Coverage table for a project')
    ls.add_argument('project_slug', help='Project slug')
    ls.add_argument('--limit', type=int, default=200)
    ls.add_argument('--json', action='store_true')
    cli.commands['claims.list'] = cmd.list

    sh = sub.add_parser('show', help='One claim: scope, warrant, evidence')
    sh.add_argument('claim_id', type=int)
    cli.commands['claims.show'] = cmd.show

    st = sub.add_parser(
        'status',
        help='Six-valued claim status: standing / contested / undercut / '
             'contradicted / inapplicable / unknown')
    st.add_argument('project_slug', help='Project slug')
    st.add_argument('--limit', type=int, default=1000)
    st.add_argument('--status', choices=list(STATUSES),
                    help='Show only claims with this status')
    st.add_argument(
        '--ignore-head', action='store_true',
        help='Do not resolve HEAD; report coverage as head-unknown. Use '
             'when the question is about the claims themselves rather '
             'than about the current revision.')
    st.add_argument('--json', action='store_true')
    cli.commands['claims.status'] = cmd.status

    ex = sub.add_parser(
        'explain',
        help='One claim: every route, every defeater, and what rests on it')
    ex.add_argument('claim_id', type=int)
    cli.commands['claims.explain'] = cmd.explain

    sl = sub.add_parser(
        'stale',
        help='Claims whose evidence was observed against inputs that have '
             'since moved (content, not revision)')
    sl.add_argument('project_slug', help='Project slug')
    sl.add_argument('--limit', type=int, default=500)
    sl.add_argument(
        '--verdict', choices=['stale', 'current', 'unknown', 'defeated'],
        help='Show only claims with this verdict')
    sl.add_argument('--json', action='store_true')
    cli.commands['claims.stale'] = cmd.stale

    pr = sub.add_parser(
        'promote',
        help='Promote an agent finding into evidence for a scoped claim')
    pr.add_argument('project_slug', help='Project the claim is about')
    pr.add_argument('session_id', type=int, help='Agent session holding it')
    pr.add_argument('entry_id', help='Finding id (from note_finding)')
    pr.add_argument('--commit-id', type=int,
                    help='Revision to scope the claim to; defaults to the '
                         'default branch head, which is printed')
    pr.add_argument('--statement',
                    help="Proposition to assert. Defaults to the finding's "
                         "own text -- rewording it on the agent's behalf "
                         "would attribute a claim nobody made")
    pr.add_argument('--host', help='Host, when the claim is host-specific')
    pr.add_argument('--justification',
                    help='Name this support route (claim_justifications.label)'
                         ' instead of the synthesised default')
    pr.add_argument('--by', default='human',
                    help='Who is performing the promotion')
    cli.commands['claims.promote'] = cmd.promote

    pl = sub.add_parser(
        'promotions',
        help="A session's promoted findings and which have been undercut")
    pl.add_argument('session_id', type=int)
    pl.add_argument('--json', action='store_true')
    cli.commands['claims.promotions'] = cmd.promotions
