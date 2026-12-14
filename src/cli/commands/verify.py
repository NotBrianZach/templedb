#!/usr/bin/env python3
"""`templedb verify` — run the invariants a change can actually have moved.

Presentation only. Every judgement — what counts as a footprint, what
licenses reuse, which checks are supported — lives in
`src/services/verification_service.py`, and the semantics are documented
in `docs/INCREMENTAL_VERIFICATION.md`.

    templedb verify                              # content-gated, all checks
    templedb verify --plan                       # decide, execute nothing
    templedb verify --affected src/logger.py     # seed from a change
    templedb verify --diff <workspace> --plan
    templedb verify --explain                    # per-check reasoning
    templedb verify --check no_undefined_names --explain
    templedb verify --plan --json | jq '.decisions[] | select(.action=="run")'

The thing to read first is the `plan` block: every check is on exactly
one of two lists, and every entry carries the reason it is there. Reuse
is a positive claim ("every declared input is unmoved") and recomputation
is the default, so a reader scanning the output is scanning for the
*reuse* lines, which are the ones making an assertion.

Exit codes:
    0  ran; every verdict reported is `ok` — or `--plan`, which reaches
       no verdict at all and therefore cannot fail
    1  bad arguments
    2  ran; at least one check is violated or errored
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class VerifyCommands(Command):
    """Incremental verification over the doctor invariants."""

    def verify(self, args) -> int:
        from db_utils import get_project_by_slug
        from services import verification_service as vs

        slug = args.project_slug or 'templedb'
        if not get_project_by_slug(slug):
            logger.error(f"Project '{slug}' not found")
            return 1

        roster = vs.check_names()
        if args.check:
            unknown = sorted(set(args.check) - set(roster))
            if unknown:
                logger.error(
                    f"Unknown check(s): {', '.join(unknown)}. "
                    f"`templedb doctor entities` lists the roster.")
                return 1

        affected = None
        if args.affected or args.diff:
            affected = vs.affected_paths(
                slug, paths=args.affected or (), diff=args.diff,
                depth=args.depth)

        plan = vs.plan(slug, only=tuple(args.check or ()),
                       affected=affected, force=args.force)

        if not args.plan:
            vs.execute(plan, record=not args.no_record)

        if args.json:
            print(json.dumps(plan.to_dict(), indent=2, sort_keys=False))
        else:
            _render(plan, args, slug, roster)

        if args.plan:
            return 0
        bad = [d for d in plan.decisions
               if d.status and d.status != 'ok']
        return 2 if bad else 0


# ── human rendering ──────────────────────────────────────────────────

GLYPH = {'run': '▶', 'reuse': '⟳'}
STATUS_GLYPH = {'ok': '✓', 'violated': '✗', 'error': '!', None: '·'}


def _render(plan, args, slug, roster) -> None:
    from services import verification_service as vs

    print()
    print("═════ Incremental verification ═════")
    print(f"  project {slug} · {len(plan.decisions)} of {len(roster)} "
          f"check(s) considered")
    print(f"  supported class: {len(vs.FOOTPRINTS)} of {len(roster)} "
          f"checks — see docs/INCREMENTAL_VERIFICATION.md")
    if not plan.table_present:
        print("  ! migration 160 is not applied: no inputs have ever been "
              "recorded, so nothing is reusable yet. Everything below "
              "computes, which is the correct degradation.")

    if plan.affected:
        _render_affected(plan.affected)

    runs, reuses = plan.to_run, plan.to_reuse
    print(f"\n── plan ── {len(runs)} to run, {len(reuses)} reusable; "
          f"digests took {sum(d.digest_ms for d in plan.decisions)} ms")

    if reuses:
        print("\n  reusable — every declared input unmoved since an `ok` "
              "observation:")
        for d in reuses:
            _render_one(d, args)
    if runs:
        print("\n  recomputed:")
        grouped = {}
        for d in runs:
            grouped.setdefault(d.reason, []).append(d)
        for reason in vs.RUN_REASONS:
            group = grouped.pop(reason, [])
            if not group:
                continue
            print(f"\n   {reason} — {vs.REASON_GLOSS.get(reason, '')}")
            for d in group:
                _render_one(d, args)
        for reason, group in sorted(grouped.items()):
            print(f"\n   {reason}")
            for d in group:
                _render_one(d, args)

    _render_cost(plan, args)

    if not args.plan:
        bad = [d for d in plan.decisions if d.status and d.status != 'ok']
        if bad:
            print(f"\n── findings ({len(bad)}) ──")
            for d in bad:
                print(f"  {STATUS_GLYPH[d.status]} {d.check_name} "
                      f"— {d.issue_count} issue(s)")
                for issue in d.issues[:5]:
                    print(f"      - {issue}")
                if (d.issue_count or 0) > 5:
                    print(f"      … and {d.issue_count - 5} more")
    else:
        print("\n  --plan: no check was executed and no verdict was "
              "reached. The digests above WERE computed — deciding is the "
              "work plan mode does.")
    print()


def _render_affected(aff) -> None:
    print("\n── affected set ── impact walk, layers code+history, "
          "bridges off")
    seeds = aff.get('requested') or []
    if aff.get('diff'):
        print(f"  --diff {aff['diff']}")
    for s in seeds[:8]:
        print(f"  seed {s}")
    if len(seeds) > 8:
        print(f"  … and {len(seeds) - 8} more seed(s)")
    print(f"  {len(aff.get('paths') or [])} implicated path(s), "
          f"{aff.get('symbols', 0)} symbol hop(s), "
          f"{aff.get('walks', 0)} walk(s), {aff.get('ms', 0)} ms")
    for note in aff.get('notes') or []:
        print(f"  note: {note}")
    missing = [s for s in aff.get('seeds') or [] if not s.get('exists')]
    for s in missing[:5]:
        print(f"  ○ {s['ref']} is not in the graph: {s.get('note')}")
    if aff.get('gaps'):
        print(f"  ! this set is a LOWER BOUND. {len(aff['gaps'])} impact "
              f"gap(s) apply: {', '.join(aff['gaps'])}")
        print("    That is why the affected set never licenses a skip — "
              "only the content digest does. See `templedb impact "
              "--measurements`.")


def _render_one(d, args) -> None:
    from services import verification_service as vs

    head = f"    {GLYPH[d.action]} {d.check_name:<44}"
    if d.status:
        head += f" {STATUS_GLYPH.get(d.status, '?')} {d.status}"
        if d.action == 'reuse':
            head += f"  (observed {d.ran_at})"
        elif d.elapsed_ms is not None:
            head += f"  ({d.elapsed_ms} ms)"
    print(head)
    # A supported check always shows its detail: "moved:
    # templedb-python-bytes" is the whole content of an `inputs-changed`
    # decision, and burying it behind --explain would leave the default
    # output saying only that something changed. An unsupported check's
    # detail is the same sentence for every run, so it waits for
    # --explain rather than printing 49 near-identical lines.
    if d.detail and (args.explain or d.supported):
        print(f"        {d.detail}")
    for extra in d.also:
        print(f"        ↳ {extra}")
    if not args.explain:
        return

    footprint = vs.FOOTPRINTS.get(d.check_name)
    if footprint is None:
        print("        unsupported: always computed, never compared")
        return
    print(f"        input digest  {(d.input_digest or '—')[:16]}"
          f"   env {(d.env_digest or '—')[:12]}"
          f"   code {(d.code_digest or '—')[:12]}")
    for key, comp in d.components.items():
        mark = '✗' if comp.get('digest') is None else (
            '≠' if key in d.moved else '=')
        print(f"        {mark} {key:<26} "
              f"{(comp.get('digest') or 'undecidable')[:12]}  "
              f"{comp.get('rows')} row(s), {comp.get('ms')} ms"
              f"   [{comp.get('kind')}]")
        print(f"            {comp.get('gloss')}")
        if comp.get('error'):
            print(f"            error: {comp['error']}")
    if footprint.path_globs:
        print(f"        paths: {', '.join(footprint.path_globs)}"
              + ("  (reads a lagging projection)"
                 if footprint.graph_lag else ""))
    print(f"        exactness: {_wrap(footprint.exactness, 12).lstrip()}")


def _render_cost(plan, args) -> None:
    total = sum(d.typical_ms or 0 for d in plan.decisions)
    saved = plan.saved_ms()
    digests = sum(d.digest_ms for d in plan.decisions)
    spent = sum(d.elapsed_ms or 0 for d in plan.decisions)
    print("\n── cost ── against full verification")
    print(f"  full run, from recorded history:      {total} ms")
    print(f"  avoided by reuse:                     {saved} ms")
    print(f"  spent deciding (digests + planning):  {digests + plan.plan_ms} ms")
    if plan.affected:
        print(f"  spent on the impact walk:             "
              f"{plan.affected.get('ms', 0)} ms")
    if not args.plan:
        print(f"  spent recomputing:                    {spent} ms")
    net = saved - digests - plan.plan_ms - (
        plan.affected.get('ms', 0) if plan.affected else 0)
    verdict = ("a net saving" if net > 0 else
               "a net LOSS — deciding cost more than it avoided")
    print(f"  net:                                  {net:+d} ms ({verdict})")
    if net <= 0:
        print("    Expected for a narrow supported class on a cheap roster. "
              "The honest reading: incremental verification pays for itself "
              "where a supported check is expensive, and `--explain` is "
              "worth more than the milliseconds either way.")


def _wrap(text: str, indent: int, width: int = 76) -> str:
    import textwrap
    pad = ' ' * indent
    return textwrap.fill(text, width=width,
                         initial_indent=pad, subsequent_indent=pad).lstrip()


def register(cli):
    """Register `templedb verify`."""
    cmd = VerifyCommands()
    parser = cli.register_command(
        'verify', None,
        help_text='Run only the invariants a change can have moved '
                  '(content-addressed reuse)')
    parser.add_argument('project_slug', nargs='?', default='templedb',
                        help='Project slug (default: templedb, whose '
                             'database the invariants describe)')
    parser.add_argument(
        '--affected', action='append', metavar='PATH',
        help='Seed the affected set from a changed path; repeatable. '
             'Expanded through `templedb impact`. Never licenses a skip — '
             'only the content digest does')
    parser.add_argument(
        '--diff', metavar='WORKSPACE',
        help='Seed the affected set from every tracked path in WORKSPACE '
             'whose bytes differ from the DB snapshot')
    parser.add_argument(
        '--plan', action='store_true',
        help='Decide run-vs-reuse and stop. Computes digests, executes no '
             'check, writes nothing')
    parser.add_argument(
        '--explain', action='store_true',
        help='Per-check reasoning: every input component, its digest, what '
             'moved, and the argument that the footprint is exact')
    parser.add_argument(
        '--check', action='append', metavar='NAME',
        help='Restrict to one check; repeatable')
    parser.add_argument(
        '--force', action='store_true',
        help='With --check, recompute even when the inputs are unmoved')
    parser.add_argument(
        '--no-record', action='store_true',
        help='Do not write verification_inputs rows (nothing is cached for '
             'the next run)')
    parser.add_argument('--depth', type=int, default=3,
                        help='Impact walk depth for --affected (default 3)')
    parser.add_argument('--json', action='store_true',
                        help='Machine-readable output')
    cli.commands['verify'] = cmd.verify
