#!/usr/bin/env python3
"""
TempleDB CLI Core - Unified argparse-based command routing
Replaces the dual CLI system (main.py + templedb_cli.py)
"""
import argparse
import sys
from typing import Callable, Dict, Any, Optional
from pathlib import Path

from cli._version import __version__


class TempleDBArgumentParser(argparse.ArgumentParser):
    """Custom ArgumentParser with better error messages"""

    def error(self, message):
        """Override error to provide did-you-mean suggestions.

        This is the highest-traffic explanatory surface in the CLI: it
        fires on every mistyped subcommand at every depth, across all
        463 commands. It used to answer with the valid choices already
        parsed into a local variable and print none of them --
        `templedb doctor list` had ['entities', 'history'] in scope and
        said only "Available commands: ./templedb --help". Two separate
        failures in four lines:

          * the choices were discarded, so the one question the user
            has ("then what IS valid here?") went unanswered while the
            answer sat in a local; and
          * `./templedb` does not exist. The CLI is installed by
            home-manager at ~/.nix-profile/bin/templedb and there has
            never been a launcher at the repo root -- see
            templedb_command() at the foot of this module, which exists
            because that path is not derivable from __file__. So the
            remedy offered to a confused user was a command that fails.

        Both are fixed by using what is already here: `choices` for the
        listing, and self.prog -- which argparse maintains as the real
        invocation path, including the subcommand chain, so a failure
        under `templedb doctor` says "templedb doctor".
        """
        # Check if this is an invalid choice error
        if 'invalid choice:' in message and 'choose from' in message:
            # Extract the invalid command
            import re
            match = re.search(r"invalid choice: '([^']+)'", message)
            if match:
                invalid_cmd = match.group(1)
                # Get available commands
                match_choices = re.search(r'choose from (.+)\)', message)
                if match_choices:
                    choices_str = match_choices.group(1)
                    choices = [c.strip().strip("'\"") for c
                               in choices_str.split(',')]
                    choices = [c for c in choices if c]

                    from cli.help_utils import did_you_mean
                    suggestions = did_you_mean(invalid_cmd, choices)

                    sys.stderr.write(f"❌ Unknown command: '{invalid_cmd}'\n\n")

                    if suggestions:
                        sys.stderr.write("💡 Did you mean?\n")
                        for suggestion in suggestions:
                            sys.stderr.write(
                                f"   {self.prog} {suggestion}\n")
                        sys.stderr.write("\n")

                    if choices:
                        import textwrap
                        sys.stderr.write(f"📚 {self.prog} accepts:\n")
                        # Wrapped rather than one-per-line: the
                        # top-level parser has 45 choices and a 45-line
                        # error buries the did-you-mean above it.
                        for line in textwrap.wrap(
                                '  '.join(sorted(choices)), width=72):
                            sys.stderr.write(f"   {line}\n")
                        sys.stderr.write("\n")

                    sys.stderr.write(
                        f"Run '{self.prog} --help' for details.\n")
                    self.exit(2)

        # Default error handling
        self.print_usage(sys.stderr)
        sys.stderr.write(f'{self.prog}: error: {message}\n')
        self.exit(2)

    def format_help(self):
        """Render help, building the epilog from the live parser tree.

        Deferred to format_help time because __init__ runs before any
        command registers -- which is precisely why the old literal
        epilog could not have been correct, and why generating it is not
        just tidier but the only way to make it track the tree.

        Failure here degrades to whatever epilog is already set rather
        than taking down `--help`, which would be a strictly worse
        outcome than a stale listing.
        """
        builder = getattr(self, 'epilog_builder', None)
        if builder is not None:
            try:
                self.epilog = builder()
            except Exception:
                pass
        return super().format_help()


def walk_subcommand_chain(args) -> list:
    """Return the dotted command path as a list, e.g. deploy/fleet/network/list.

    Each level's dest attribute can be named either `<prefix>_subcommand`
    or `<prefix>_command` depending on the registrar. The chain is
    followed as deep as it goes so 4+-level commands resolve — an older
    3-level cap silently produced "Unknown command" errors.

    `consumed` is what keeps the walk finite. The prefix at each step is
    the subcommand *value*, not the level, so a verb that repeats one of
    its ancestors' names sends the walk round in a circle:
    `deploy fleet deploy` reads deploy_subcommand='fleet', then
    fleet_subcommand='deploy', then deploy_subcommand again, appending
    to `parts` forever. That spun on CPU with no output until it was
    OOM-killed — the worst failure shape available, since a hang looks
    like slow work. Each dest may now be followed once, which bounds the
    walk by the number of attrs on the namespace while still resolving
    the deep keys removing the cap was for.

    Lives at module level, outside execute(), so the loop that caused
    that hang is reachable from a test without dispatching a command.
    """
    command = getattr(args, 'command', None)
    parts = [command] if command else []
    consumed = set()
    while parts:
        prefix = parts[-1]
        for suffix in ('_subcommand', '_command'):
            attr = f"{prefix}{suffix}"
            if attr in consumed:
                continue
            if hasattr(args, attr):
                nxt = getattr(args, attr)
                if nxt is not None:
                    consumed.add(attr)
                    parts.append(nxt)
                    break
                # attr exists but None → user didn't supply the nested
                # subcommand; stop here so we fall back to the closest
                # handler.
                attr = None
                break
        else:
            # No matching attr at this level; stop walking.
            break
        if attr is None:
            break
    return parts


# Which group each top-level noun is listed under in `templedb --help`.
#
# This replaced a hand-written epilog string that had rotted badly: it
# listed 18 of the 45 registered top-level groups, and the 27 it omitted
# included `summary` -- which CLAUDE.md calls the authoritative health
# view -- along with the ENTIRE entity-graph layer (entity, ingest,
# doctor, provenance, reconcile, source, intent, report, claims,
# hygiene, tool). A user reading the curated block concluded the entity
# graph did not exist.
#
# It rotted for a structural reason, not a careless one: the epilog was
# a literal passed to add_parser() in __init__, so it was written before
# any command registered and could not consult them even in principle.
# Nothing connected it to the parser tree and nothing asserted it was
# complete, so every command added after it was written was invisible by
# default.
#
# Two choices keep that from recurring:
#
#   1. Only the GROUPING lives here. Help text is read from each
#      parser's own registered `help=`, so there is exactly one copy of
#      it and it cannot drift.
#   2. Anything not named here still renders, under "Other". Omission
#      is impossible by construction -- the worst an un-grouped command
#      gets is a poor neighbourhood. The help_groups_cover_all_commands
#      invariant then flags it so "Other" does not become a dumping
#      ground.
#
# Order is display order. Within a group, declaration order.
COMMAND_GROUPS: Dict[str, tuple] = {
    'Projects & Code': (
        'project', 'vcs', 'file', 'edit', 'commit', 'source',
        'search', 'graph', 'publish', 'merge',
    ),
    'Environment & Secrets': ('env', 'var'),
    'Deployment': ('deploy', 'build', 'push', 'validate', 'reload'),
    'NixOS & Nix': ('nixos', 'config', 'nix', 'config-ast', 'ast'),
    'Storage & Sync': ('storage', 'sync'),
    # `inspect` and `why` lead this group deliberately: they are the
    # reference-addressed front doors to everything after them, and a
    # reader who finds them first does not need to know which of
    # `entity`, `provenance`, `claims` or `impact` owns the fact they
    # are after. The specific commands stay listed because they are
    # where the precise control lives.
    'Entity graph & provenance': (
        'inspect', 'why',
        'entity', 'ingest', 'provenance', 'intent', 'report', 'reports',
        'claims', 'hygiene', 'tool', 'device', 'impact',
    ),
    'Health & Diagnostics': ('summary', 'status', 'doctor', 'verify',
                             'reconcile', 'test'),
    # `context` sits here rather than with the graph commands: it reads
    # the same graph as `impact` and `provenance`, but its subjects are
    # agent tasks and sessions and it answers for a run rather than for
    # an operator.
    'AI & Collaboration': ('ai', 'handoff', 'context'),
    'Admin & Interfaces': ('admin', 'gui', 'domain', 'tutorial', 'dev'),
}


def _registered_top_level(parser) -> Dict[str, str]:
    """Map {top-level command name: its registered help} from a parser.

    Reads _choices_actions rather than the choices dict because argparse
    keeps `help=` there (the same quirk that emptied `admin schema` for
    422 commands -- see docs/CLI_SURFACE.md), and because proper
    argparse aliases share one pseudo-action. That means `config list`
    / `config ls` appear once here rather than twice, which is what we
    want for a listing.
    """
    found: Dict[str, str] = {}
    for action in getattr(parser, '_actions', []):
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for pseudo in getattr(action, '_choices_actions', []):
            name = pseudo.dest
            if name:
                found[name] = (pseudo.help or '').strip()
    return found


def build_command_groups_epilog(parser, width: int = 78) -> str:
    """Render the `command groups:` help block from the live parser tree."""
    import textwrap

    registered = _registered_top_level(parser)
    if not registered:
        return ''

    grouped = {g: [n for n in names if n in registered]
               for g, names in COMMAND_GROUPS.items()}
    claimed = {n for names in COMMAND_GROUPS.values() for n in names}
    leftover = sorted(n for n in registered if n not in claimed)
    if leftover:
        grouped['Other'] = leftover

    name_col = max((len(n) for n in registered), default=0) + 2
    indent = 4
    help_width = max(24, width - indent - name_col)

    lines = ['', 'command groups:']
    for group, names in grouped.items():
        if not names:
            continue
        lines.append('')
        lines.append(f'  {group}')
        for name in names:
            help_text = registered[name]
            # Collapse to one line. Several commands carry multi-
            # sentence help (config-ast's INCOMPLETE MIGRATION note is
            # three lines on its own) and a listing is an index, not the
            # documentation -- `<command> --help` is.
            first = ' '.join(help_text.split())
            if len(first) > help_width:
                first = textwrap.shorten(first, width=help_width,
                                         placeholder='…')
            lines.append(f'{" " * indent}{name:<{name_col}}{first}')

    lines.append('')
    lines.append(f"Use 'templedb <command> --help' for details on any "
                 f"command. {len(registered)} groups registered.")
    lines.append('')
    return '\n'.join(lines)


class TempleDBCLI:
    """
    Unified CLI for TempleDB using argparse.

    Provides consistent command routing, help generation, and error handling
    across all TempleDB commands.
    """

    def __init__(self):
        self.parser = TempleDBArgumentParser(
            prog="templedb",
            description="TempleDB - Database-native project management",
            epilog="",   # built lazily; see format_help() above
            formatter_class=argparse.RawDescriptionHelpFormatter
        )
        self.parser.add_argument('--version', action='version', version=f'TempleDB {__version__}')
        self.parser.add_argument('--json', '-j', action='store_true', default=False,
                                help='Output results as JSON (for scripting and agent use)')
        self.parser.add_argument('-C', dest='project_dir', metavar='PATH',
                                help='Run as if templedb was started in PATH instead of CWD')
        self.subparsers = self.parser.add_subparsers(dest="command")

        # Resolved on each --help from whatever has registered by then.
        self.parser.epilog_builder = (
            lambda: build_command_groups_epilog(self.parser))

        # Command registry: maps command names to handler functions
        self.commands: Dict[str, Callable] = {}

    def register_command(
        self,
        name: str,
        handler: Callable,
        help_text: str = "",
        **parser_kwargs
    ) -> argparse.ArgumentParser:
        """
        Register a command with its handler function.

        Args:
            name: Command name (e.g., 'project', 'vcs')
            handler: Function to call when command is invoked
            help_text: Help text for the command
            **parser_kwargs: Additional arguments for add_parser()

        Returns:
            Subparser for this command (to add arguments)
        """
        self.commands[name] = handler
        return self.subparsers.add_parser(
            name,
            help=help_text,
            **parser_kwargs
        )

    def register_subcommand(
        self,
        parent: str,
        name: str,
        handler: Callable,
        help_text: str = ""
    ) -> argparse.ArgumentParser:
        """
        Register a subcommand (e.g., 'project import', 'vcs commit').

        Args:
            parent: Parent command name
            name: Subcommand name
            handler: Function to call
            help_text: Help text

        Returns:
            Subparser for adding arguments
        """
        # Get or create parent subparsers
        if parent not in self.commands:
            parent_parser = self.register_command(parent, None, help_text=f"{parent} commands")
            subparsers = parent_parser.add_subparsers(dest=f"{parent}_subcommand", required=True)
        else:
            # Parent exists, get its subparsers
            parent_parser = next(
                (action for action in self.subparsers._actions
                 if hasattr(action, 'dest') and action.dest == parent),
                None
            )
            if parent_parser:
                subparsers = parent_parser.add_subparsers(dest=f"{parent}_subcommand")
            else:
                raise ValueError(f"Parent command '{parent}' not properly registered")

        # Register the subcommand handler
        command_key = f"{parent}.{name}"
        self.commands[command_key] = handler

        return subparsers.add_parser(name, help=help_text)

    def execute(self, argv: Optional[list] = None) -> int:
        """
        Parse arguments and execute the appropriate command.

        Args:
            argv: Command-line arguments (default: sys.argv[1:])

        Returns:
            Exit code (0 for success, non-zero for error)
        """
        try:
            args = self.parser.parse_args(argv)

            # No command given → show help
            if not args.command:
                self.parser.print_help()
                return 0

            # Handle -C flag: change directory before executing command
            import os
            original_cwd = None
            if hasattr(args, 'project_dir') and args.project_dir:
                original_cwd = os.getcwd()
                project_path = Path(args.project_dir).resolve()
                if not project_path.exists():
                    print(f"Error: directory does not exist: {project_path}", file=sys.stderr)
                    return 1
                os.chdir(project_path)

            try:
                # Determine which command to run
                resolved_key = args.command
                if args.command and '.' in args.command:
                    # Direct subcommand
                    handler = self.commands.get(args.command)
                else:
                    parts = walk_subcommand_chain(args)

                    # Try the deepest key first, then progressively shorter.
                    handler = None
                    for i in range(len(parts), 0, -1):
                        key = ".".join(parts[:i])
                        handler = self.commands.get(key)
                        if handler is not None:
                            resolved_key = key
                            break

                if handler is None:
                    # Try to suggest similar commands
                    from cli.help_utils import show_command_not_found
                    available_commands = list(self.commands.keys())
                    show_command_not_found(args.command, available_commands)
                    return 1

                # Execute the command, recording that it ran.
                #
                # This is the single dispatch point for all 463 commands
                # and the only hook site for command_invocations. The
                # resolved_key above is the dotted path the registry
                # matched, so alias spellings aggregate -- see the
                # migration.
                #
                # Handlers signal failure three ways and the log is only
                # useful if all three normalise:
                #
                #   return non-zero  the house style for a refusal
                #   raise            caught by execute()'s outer handler
                #   sys.exit(1)      get_project_or_exit() and ~50 other
                #                    sites, and NOT an Exception -- a
                #                    plain `except Exception` here would
                #                    have missed the single most common
                #                    real-world failure in the CLI
                #
                # Hence BaseException, which also gets KeyboardInterrupt
                # (a Ctrl-C on a slow command is a signal about that
                # command). The handler is re-raised untouched; this
                # observes, it does not intervene.
                import time
                from cli.invocation_log import log_invocation

                started = time.monotonic()
                exit_code: Optional[int] = None
                error_kind: Optional[str] = None
                try:
                    result = handler(args)
                    exit_code = result if result is not None else 0
                    # Return exit code (0 if None)
                    return exit_code
                except BaseException as exc:
                    if isinstance(exc, SystemExit):
                        code = exc.code
                        exit_code = (code if isinstance(code, int)
                                     else (0 if code is None else 1))
                    else:
                        error_kind = type(exc).__name__
                        exit_code = (130 if isinstance(exc, KeyboardInterrupt)
                                     else 1)
                    raise
                finally:
                    log_invocation(
                        command=resolved_key,
                        args=args,
                        exit_code=exit_code,
                        error_kind=error_kind,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )

            finally:
                # Restore original directory
                if original_cwd:
                    os.chdir(original_cwd)

        except KeyboardInterrupt:
            print("\nInterrupted", file=sys.stderr)
            return 130
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            if '--debug' in (argv or sys.argv):
                import traceback
                traceback.print_exc()
            return 1


class Command:
    """
    Base class for command handlers.

    Provides common functionality like database access, formatting, etc.
    """

    def __init__(self):
        # Import here to avoid circular imports
        sys.path.insert(0, str(Path(__file__).parent.parent))
        from db_utils import (
            get_connection,
            query_one,
            query_all,
            execute,
            DB_PATH
        )
        self.get_connection = get_connection
        self.query_one = query_one
        self.query_all = query_all
        self.execute = execute
        self.db_path = DB_PATH

    def format_table(self, rows: list, columns: list, title: Optional[str] = None) -> str:
        """
        Format rows as ASCII table.

        Args:
            rows: List of dicts with row data
            columns: List of column names to display
            title: Optional title for the table

        Returns:
            Formatted table string
        """
        if not rows:
            return ""

        # Calculate column widths
        widths = {col: len(col) for col in columns}
        for row in rows:
            for col in columns:
                value = str(row.get(col, ''))
                widths[col] = max(widths[col], len(value))

        # Build output
        lines = []

        if title:
            lines.append(f"\n{title}\n")

        # Header
        header = ' '.join(f"{col:<{widths[col]}}" for col in columns)
        lines.append(header)
        lines.append('-' * len(header))

        # Rows
        for row in rows:
            line = ' '.join(f"{str(row.get(col, '')):<{widths[col]}}" for col in columns)
            lines.append(line)

        lines.append('')  # Empty line at end
        return '\n'.join(lines)

    def get_project_by_slug(self, slug: str) -> Optional[Dict[str, Any]]:
        """Get project by slug"""
        return self.query_one("SELECT * FROM projects WHERE slug = ?", (slug,))

    def get_project_or_exit(self, slug: str) -> Dict[str, Any]:
        """Get project by slug or exit with error"""
        project = self.get_project_by_slug(slug)
        if not project:
            print(f"Error: Project '{slug}' not found", file=sys.stderr)
            print(f"  Run 'templedb project list' to see available projects", file=sys.stderr)
            print(f"  Or import one: templedb project import /path/to/repo --slug {slug}", file=sys.stderr)
            sys.exit(1)
        return project


def templedb_command(*args: str) -> list:
    """Build an argv list that re-invokes the templedb CLI as a subprocess.

    Do not derive this from `__file__` — in the nix-installed package the
    modules live under lib/pythonX.Y/site-packages/ with no launcher beside
    them, and the source tree at /home/zach/templeDB has no launcher either.
    The installed wrapper on PATH is the only reliable entry point.
    """
    import shutil

    on_path = shutil.which("templedb")
    if on_path:
        return [on_path, *args]
    # Fallback: run the package through the current interpreter.
    return [sys.executable, "-m", "cli", *args]


# Global CLI instance
cli = TempleDBCLI()
