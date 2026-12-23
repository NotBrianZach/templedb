#!/usr/bin/env python3
"""`templedb impact` — what else is implicated by a change here.

Presentation only; the engine and every judgement in it live in
`src/services/impact_service.py`, and the semantics are documented in
`docs/IMPACT_ANALYSIS.md`.

    templedb impact <slug> <path>              # the common case
    templedb impact <slug> --symbol NAME
    templedb impact <slug> --commit HASH
    templedb impact <slug> --entity Claim/2604
    templedb impact <slug> --diff <workspace>  # every changed path
    templedb impact <slug> <path> --json

The human form is grouped by layer and leads with certainty, because
the first question a reader has about a reachable node is not "is it
there" but "does the edge that found it license acting on it". The JSON
form carries everything the human form does plus the full path per node,
so a caller never has to re-derive a path by parsing the tree.

Exit codes:
    0  analysis ran
    1  bad arguments (unknown project, no seed form, unknown layer)
    2  the seed does not exist in the graph — reported, not crashed,
       because "this path is not in the graph" is itself the answer and
       the recommendations say how to fix it
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class ImpactCommands(Command):
    """Impact analysis over the entity graph."""

    def _seed_from_ref(self, args) -> int:
        """Lower `--ref` onto this command's seed arguments.

        Returns 0 to continue, non-zero to abort. Mutates `args`, which
        is how every other flag reaches `imp.analyze` — translating here
        rather than inside the service keeps the reference language a
        CLI concern, so the service keeps taking the same five
        unambiguous seed forms it always has.

        A project named by the reference fills in a missing positional
        slug but never overrides one that was supplied: an explicit
        argument outranks an inferred one, and silently re-pointing a
        piped reference at a different project is the failure mode
        `EntityRef.with_project` exists to prevent.
        """
        from cli import references as refs
        parsed = refs.parse(args.ref, project=args.project_slug)

        if parsed.project and not args.project_slug:
            args.project_slug = parsed.project

        kind = parsed.kind
        if kind == 'File':
            args.path = parsed.external_ref
        elif kind == 'Symbol':
            args.symbol = parsed.external_ref
        elif kind == 'Commit':
            args.commit = parsed.external_ref
        elif kind:
            graph_ref = parsed.graph_ref
            if graph_ref is None:
                logger.error(
                    f"--ref {args.ref!r} is a {kind} with no project; write "
                    f"it as {kind}/<slug>/{parsed.external_ref} or pass the "
                    f"slug positionally")
                return 1
            args.entity = f"{kind}/{graph_ref}"
        else:
            # No kind named and none inferable: treat it as a path, the
            # overwhelmingly common bare reference on this CLI.
            args.path = parsed.external_ref
        return 0

    def impact(self, args) -> int:
        from db_utils import get_project_by_slug
        from services import impact_service as imp
        # Imported here, not at module scope, to match `_seed_from_ref`
        # — this module keeps its heavier imports inside the methods
        # that need them.
        from cli import references as refs

        # `--ref` accepts the shared reference language (cli/references)
        # and lowers it onto the seed form this command already takes,
        # so that `--refs` output from any other command can be piped
        # here without the caller knowing which flag a Symbol wants and
        # which a Commit wants. Additive: every existing invocation
        # resolves exactly as before, because nothing below runs unless
        # --ref was given.
        if getattr(args, 'ref', None):
            rc = self._seed_from_ref(args)
            if rc:
                return rc

        if not args.project_slug:
            # The old message said how to pass a project and not which
            # ones exist, which leaves the reader to go find out
            # elsewhere. Same listing `inspect`/`why` print, from the
            # one implementation in cli/references.
            refs.print_available(
                'impact <slug> <path>',
                note="No project. Pass it positionally, give a --ref that "
                     "names one, or run from a project root.")
            return 1

        project = get_project_by_slug(args.project_slug)
        if not project:
            logger.error(f"Project '{args.project_slug}' not found")
            return 1

        seed_forms = [args.path, args.symbol, args.commit, args.entity,
                      args.diff]
        if not any(seed_forms):
            # The project IS known here, so the listing can be specific
            # about what that project actually has rather than naming
            # flags and leaving the reader to guess a path.
            refs.print_available(
                f'impact {args.project_slug} <path>',
                project=args.project_slug,
                note="Give a path, or one of --symbol / --commit / "
                     "--entity / --diff / --ref.")
            return 1

        try:
            result = imp.analyze(
                args.project_slug,
                path=args.path,
                symbol=args.symbol,
                commit=args.commit,
                entity=args.entity,
                diff=args.diff,
                depth=args.depth,
                fanout=args.limit,
                node_budget=args.max_nodes,
                layers=(args.layer or None),
                bridges=not args.no_bridges,
                bridge_limit=args.limit * 2,
            )
        except ValueError as exc:
            logger.error(str(exc))
            return 1

        if args.json:
            print(json.dumps(result.to_dict(), indent=2, sort_keys=False))
        else:
            _render(result, args)

        if not any(s.exists for s in result.seeds):
            return 2
        return 0


# ── human rendering ──────────────────────────────────────────────────

def _render(result, args) -> None:
    from services.impact_service import (
        CERTAINTY_GLYPH, LAYER_GLOSS, LAYERS, CERTAINTY_ORDER)

    print()
    print("═════ Impact analysis ═════")
    for s in result.seeds[:8]:
        mark = '●' if s.exists else '○'
        print(f"  {mark} {s.qualified}")
        if s.note:
            print(f"      note: {s.note}")
    if len(result.seeds) > 8:
        print(f"  … and {len(result.seeds) - 8} more seed(s)")
    for note in result.stats['seed_notes']:
        print(f"  note: {note}")

    st = result.stats
    print(f"\n  {st['nodes']} implicated node(s) over "
          f"{st['graph_queries']} graph queries in {st['walk_ms']} ms "
          f"({st['ms_per_graph_query']} ms/query); bridges "
          f"{st['bridge_ms']} ms; total {st['elapsed_ms']} ms")
    print(f"  depth {st['depth']}, fan-out {st['fanout']}, "
          f"budget {st['node_budget']}, layers "
          f"{', '.join(st['layers'])}")

    # ---- certainty tally, before the detail --------------------------
    tally = {c: 0 for c in CERTAINTY_ORDER}
    for n in result.nodes:
        tally[n.certainty] = tally.get(n.certainty, 0) + 1
    shown = [f"{CERTAINTY_GLYPH[c]} {tally[c]} {c}"
             for c in CERTAINTY_ORDER if tally.get(c)]
    if shown:
        print("  certainty: " + "   ".join(shown)
              + "   (weakest hop on the path)")

    by_layer = result.by_layer()
    for layer in LAYERS:
        nodes = by_layer.get(layer)
        if not nodes:
            continue
        print(f"\n── {layer} ── {LAYER_GLOSS[layer]}")
        for n in nodes[:args.per_layer]:
            label = f"  — {n.label}" if n.label else ""
            if label and len(label) > 72:
                label = label[:69] + "…"
            print(f"  {CERTAINTY_GLYPH[n.certainty]} {n.qualified}{label}")
            if args.paths:
                print(f"      path: {n.path_str()}")
                print(f"      why:  {n.path[-1].reading}"
                      if n.path else "      why:  (seed)")
                print(f"      from: {n.authority}  observed "
                      f"{n.observed_at}")
            if n.hidden_edges:
                print(f"      (+{n.hidden_edges} edge(s) from this node "
                      f"not followed — raise --limit)")
        if len(nodes) > args.per_layer:
            print(f"  … {len(nodes) - args.per_layer} more in this layer "
                  f"(raise --per-layer)")

    _render_bridges(result)

    if result.cycles:
        print(f"\n── cycles ({len(result.cycles)}) ──")
        print("  A loop in the graph. Each node below is reported once; "
              "the loop is named so it reads as structure, not as an "
              "unexplained missing node.")
        for cyc in result.cycles[:6]:
            print("  " + " → ".join(cyc) + f" → {cyc[0]}")
        if len(result.cycles) > 6:
            print(f"  … {len(result.cycles) - 6} more")

    # Before truncation, because an unreachable layer is a stronger
    # statement than a capped one: nothing in it was ever queried. The
    # truncation block below says "every admissible edge was followed",
    # which is true and misleading while a requested layer has no
    # admissible edge at all.
    unreachable = result.reachability.get('unreachable') or []
    if unreachable:
        print(f"\n── unreachable layers ({len(unreachable)}) ── "
              f"not queried, not empty")
        for u in unreachable:
            print(f"  ∅ {u['layer']}")
            print(f"      {_wrap(u['reason'], 6).lstrip()}")
            if u['requires']:
                print("      → add "
                      + ' '.join(f"--layer {r}" for r in u['requires']))

    t = result.truncation
    if t.any:
        print("\n── truncation ──")
        if t.capped_nodes:
            print(f"  {len(t.capped_nodes)} node(s) hit the per-node "
                  f"fan-out cap of {t.fanout_limit}; "
                  f"{t.hidden_total()} edge(s) not followed:")
            for c in t.capped_nodes[:8]:
                print(f"    {c['node']}  -[{c['relation']}]  "
                      f"shown {c['shown']}, hidden {c['hidden']}")
            if len(t.capped_nodes) > 8:
                print(f"    … {len(t.capped_nodes) - 8} more")
        if t.budget_exhausted:
            print(f"  node budget {t.node_budget} exhausted — the result "
                  f"is a prefix, not the closure (raise --max-nodes)")
        if t.frontier_unexpanded:
            print(f"  {t.frontier_unexpanded} node(s) at the depth limit "
                  f"were never expanded (raise --depth)")
    elif unreachable:
        print(f"\n  no truncation: every admissible edge within depth "
              f"{t.depth_limit} was followed — but see the unreachable "
              f"layer(s) above, which had no admissible edge to follow")
    else:
        print("\n  no truncation: every admissible edge within "
              f"depth {t.depth_limit} was followed")

    if result.gaps:
        print(f"\n── gaps ({len(result.gaps)}) ── what this analysis "
              f"cannot see")
        for g in result.gaps:
            print(f"  ! {g.code}  [{', '.join(g.layers)}]")
            print(f"      {_wrap(g.statement, 6)}")
            if args.measurements:
                print(f"      measured ({g.measured_at}): "
                      f"{_wrap(g.measured, 6).lstrip()}")
            print(f"      → {_wrap(g.mitigation, 8).lstrip()}")

    print("\n── freshness ── a layer is only as fresh as its adapter")
    for adapter in ('git', 'python', 'scip', 'nix', 'deploy', 'intent',
                    'agent', 'reports'):
        last = result.freshness.get(adapter)
        print(f"  {adapter:<9} {last or '(never run)'}")

    if result.recommendations:
        print(f"\n── recommended checks ({len(result.recommendations)}) ──")
        for r in result.recommendations:
            print(f"  $ {r.command}")
            print(f"      [{r.layer}] {_wrap(r.why, 6).lstrip()}")
    print()


def _render_bridges(result) -> None:
    from services.impact_service import CERTAINTY_GLYPH
    b = result.bridges
    if not b:
        return

    hist = b.get('history')
    if hist and hist['commits']:
        print(f"\n── history bridge ── {hist['source']} "
              f"(the table `contains` is projected from)")
        for c in hist['commits'][:10]:
            flag = ' ' if c['in_graph'] else '✗'
            print(f"  {flag} {c['hash'][:12]}  {c['change_type']:<10} "
                  f"{c['at'][:16]}  {c['message']}")
        if hist['commits_missing_from_graph']:
            print(f"  ✗ = no `contains` edge in the graph: "
                  f"{hist['commits_missing_from_graph']} of "
                  f"{len(hist['commits'])} shown. That is the "
                  f"contains-loses-deletions gap, for this path.")
        if hist.get('truncated'):
            print("  (list truncated — raise --limit)")

    ag = b.get('agent')
    if ag and ag['intents']:
        live = ag['open_on_live_session']
        print(f"\n── agent bridge ── {ag['source']} "
              f"(the File leg the graph does not carry)")
        for i in ag['intents'][:8]:
            live_mark = '◆' if i['session_active'] else ' '
            print(f"  {live_mark} #{i['id']} {i['status']:<10} "
                  f"{(i['author'] or '?')[:18]:<18} {i['created_at'][:16]}"
                  f"  {i['session'] or '(no session)'}")
        if live:
            print(f"  ◆ = proposed intent on a session that has NOT ended: "
                  f"{live}. Editing this path now risks an intent "
                  f"conflict.")

    dep = b.get('deploy')
    if dep and dep['deployments']:
        print(f"\n── deploy bridge ── {dep['source']}")
        for d in dep['deployments'][:10]:
            mark = '✓' if d['target_resolves_to_machine'] else '?'
            print(f"  {mark} #{d['id']} {d['target_name']:<18} "
                  f"{d['status']:<12} {d['commit_hash'][:12]}  "
                  f"{(d['started_at'] or '')[:16]}")
        if dep.get('unresolved_targets'):
            print(f"  ? = target_name is not a Machine entity: "
                  f"{dep['unresolved_targets']}. An environment name, "
                  f"not a host — see targets-is-mostly-absent.")

    rep = b.get('reports')
    if rep and rep['links']:
        print(f"\n── report bridge ── {rep['source']}")
        for l in rep['links'][:10]:
            print(f"  {l['confidence']:<14} {l['commit_hash'][:12]}  "
                  f"{l['report_path']}")
        if rep.get('other_links'):
            print(f"  (+{rep['other_links']} link(s) from these reports to "
                  f"commits that are NOT implicated here — not shown)")

    txt = b.get('textual')
    if txt and txt.get('applicable') and txt['mentions']:
        print(f"\n── textual bridge ── {CERTAINTY_GLYPH['possible']} "
              f"{txt['source']}, module '{txt['module_name']}'")
        print(f"  {txt['note']}")
        for m in txt['mentions'][:12]:
            print(f"  ? {m}")
        if len(txt['mentions']) > 12:
            print(f"  … {len(txt['mentions']) - 12} more")
        if txt.get('truncated'):
            print("  (list truncated — raise --limit)")


def _wrap(text: str, indent: int, width: int = 72) -> str:
    import textwrap
    pad = ' ' * indent
    return textwrap.fill(text, width=width,
                         initial_indent=pad, subsequent_indent=pad).lstrip()


def register(cli):
    """Register `templedb impact`."""
    from services.impact_service import LAYERS

    cmd = ImpactCommands()
    parser = cli.register_command(
        'impact', None,
        help_text='What else is implicated by a change here (entity graph)')
    # Optional only so that `--ref File/<slug>/<path>` can supply the
    # project instead. One bare positional still means the slug, exactly
    # as before — nargs='?' only adds the zero-positional case, which
    # used to be an argparse error.
    parser.add_argument('project_slug', nargs='?', help='Project slug')
    parser.add_argument(
        'path', nargs='?',
        help='Repo-relative path to analyse (the common case)')
    parser.add_argument(
        '--ref',
        help='Seed from a shared entity reference (file:/symbol:/commit: or '
             'Kind/slug/rest), so `--refs` output from another command can '
             'be piped straight in')
    parser.add_argument(
        '--symbol',
        help='Start from a Symbol instead: full <slug>:<file>:<name> ref '
             'or a bare name (ambiguity is reported, not hidden)')
    parser.add_argument(
        '--commit',
        help='Start from a Commit hash or prefix, within this project')
    parser.add_argument(
        '--entity',
        help='Start from any entity, as <Kind>/<ref> (e.g. Claim/2604)')
    parser.add_argument(
        '--diff', metavar='WORKSPACE',
        help='Seed from every tracked path in WORKSPACE whose bytes '
             'differ from the DB snapshot (deletions included)')
    parser.add_argument(
        '--layer', action='append', choices=list(LAYERS),
        help='Restrict to one layer; repeatable. Default: all')
    parser.add_argument('--depth', type=int, default=4,
                        help='Max hops (default 4)')
    parser.add_argument('--limit', type=int, default=12,
                        help='Per-node, per-relation fan-out cap '
                             '(default 12). Truncation is always reported')
    parser.add_argument('--max-nodes', type=int, default=400,
                        help='Global node budget (default 400)')
    parser.add_argument('--per-layer', type=int, default=20,
                        help='Rows printed per layer (default 20)')
    parser.add_argument('--paths', action='store_true',
                        help='Show the path, reading and authority for '
                             'every node')
    parser.add_argument('--measurements', action='store_true',
                        help='Print the measurement behind each gap')
    parser.add_argument('--no-bridges', action='store_true',
                        help='Graph edges only — skip the typed-table '
                             'reads that compensate for known gaps')
    parser.add_argument('--json', action='store_true',
                        help='Machine-readable output (full paths included)')
    cli.commands['impact'] = cmd.impact
