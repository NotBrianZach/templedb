#!/usr/bin/env python3
"""`templedb context` — what a run should know before it starts.

Presentation only. Every judgement — what a facet is, which collector
feeds it, how candidates are ranked, what the budget drops — lives in
`src/services/agent_context.py`, and the semantics are documented in
`docs/AGENT_CONTEXT.md`.

    templedb context task janitor                    # a recurring task
    templedb context session 1927                    # one agent session
    templedb context entity File/templedb/src/logger.py
    templedb context task janitor --budget 8000 --explain
    templedb context task janitor --json | jq '.facets[] | select(.queried|not)'
    templedb context eval --task janitor             # retrieval vs exploration

The thing to read first is the `gap` facet. Everything else in a bundle
is a claim about what is known; `gap` is the claim about what is not,
and it is the only facet whose absence should worry a reader.

Facets that came back empty are printed anyway, labelled either
`queried … nothing recorded` or `NOT QUERIED`. Those are different
facts. A bundle that omitted empty facets would let a missing table read
as a clean bill of health.

Exit codes:
    0  a bundle was built (even an empty one — empty is an answer)
    1  bad arguments, or the subject does not resolve
    2  the subject resolved but every facet came back not-queried, which
       means the database cannot answer about it at all
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class ContextCommands(Command):
    """Agent context assembly over tasks, entities and sessions."""

    def context(self, args) -> int:
        from services import agent_context as ac

        subject_kind = args.subject_kind
        try:
            bundle = ac.assemble(
                subject_kind, args.ref,
                budget_tokens=args.budget,
                facets=tuple(args.facet) if args.facet else None,
                redact=not args.no_redact)
        except ValueError as exc:
            logger.error(str(exc))
            return 1

        if args.json:
            print(json.dumps(bundle.to_dict(explain=args.explain), indent=2))
        else:
            if args.no_redact:
                print("⚠  --no-redact: secret-shaped substrings are NOT "
                      "masked in the output below.", file=sys.stderr)
            print(ac.render(bundle, explain=args.explain))

        if not bundle.subject.resolved:
            return 1
        if bundle.facets and all(not f.queried for f in bundle.facets):
            return 2
        return 0

    def eval_cmd(self, args) -> int:
        from services import context_eval as ce

        if args.task:
            report = ce.evaluate_task(args.task, budget=args.budget)
            if report.get('error'):
                logger.error(f"{report['subject']}: {report['error']}")
                return 1
        else:
            report = ce.evaluate_all_tasks(budget=args.budget,
                                           project_slug=args.project)
            if report.get('error'):
                logger.error(report['error'])
                return 1

        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(ce.render_eval(report))
        return 0


def register(cli):
    """Register `templedb context` and `templedb context eval`."""
    cmd = ContextCommands()

    parser = cli.register_command(
        'context', None,
        help_text='Assemble ranked, cited, budgeted context for a task, '
                  'entity or agent session')
    # `context_subcommand`, not a name of this module's choosing:
    # `walk_subcommand_chain` resolves `<prefix>_subcommand` or
    # `<prefix>_command` and nothing else, so a third spelling registers
    # fine and then dispatches to "Unknown command".
    sub = parser.add_subparsers(dest='context_subcommand')

    def _common(p):
        p.add_argument(
            '--budget', type=int, default=4000, metavar='TOKENS',
            help='Token ceiling for the bundle (default 4000). Enforced '
                 'against an estimate (chars/4); what is dropped to fit '
                 'is always reported, never silently omitted')
        p.add_argument(
            '--facet', action='append', metavar='NAME',
            help='Restrict to one facet; repeatable. Unknown names are an '
                 'error, not a silent empty result. Known: '
                 'previous-failure, decision, assumption, active-work, '
                 'conflict, gap, verification-step, background')
        p.add_argument(
            '--explain', action='store_true',
            help='Show each item\'s score and the six components it came '
                 'from')
        p.add_argument(
            '--no-redact', action='store_true',
            help='Do not mask secret-shaped substrings. Off by default; '
                 'retrieved prose comes from tables any agent can write')
        p.add_argument('--json', action='store_true',
                       help='Machine-readable bundle')

    p_task = sub.add_parser(
        'task', help='Context for a recurring agent task (by name or id)')
    p_task.add_argument('ref', help='Task name or id '
                                    '(`templedb ai agent task list`)')
    _common(p_task)
    p_task.set_defaults(subject_kind='task')
    cli.commands['context.task'] = cmd.context

    p_entity = sub.add_parser(
        'entity', help='Context for a graph entity, as Kind/external_ref')
    p_entity.add_argument('ref', help='e.g. File/templedb/src/logger.py')
    _common(p_entity)
    p_entity.set_defaults(subject_kind='entity')
    cli.commands['context.entity'] = cmd.context

    p_session = sub.add_parser(
        'session', help='Context for one agent session (by id or uuid)')
    p_session.add_argument('ref', help='agent_sessions.id or session_uuid')
    _common(p_session)
    p_session.set_defaults(subject_kind='session')
    cli.commands['context.session'] = cmd.context

    p_eval = sub.add_parser(
        'eval',
        help='Measure targeted retrieval against repository exploration: '
             'tokens, citation resolution, fact recall, recurrence')
    p_eval.add_argument('--task', metavar='NAME',
                        help='Evaluate one task (default: every task)')
    p_eval.add_argument('--project', metavar='SLUG',
                        help='Restrict the all-tasks run to one project')
    p_eval.add_argument('--budget', type=int, default=4000,
                        help='Budget the `context` arm runs at (default 4000)')
    p_eval.add_argument('--json', action='store_true',
                        help='Machine-readable report')
    p_eval.set_defaults(subject_kind='eval')
    cli.commands['context.eval'] = cmd.eval_cmd

    def _no_subcommand(args):
        parser.print_help()
        return 1

    # Reached only when no subcommand was given: `walk_subcommand_chain`
    # falls back to the closest registered handler, so this is the help
    # path rather than a dispatcher.
    cli.commands['context'] = _no_subcommand
