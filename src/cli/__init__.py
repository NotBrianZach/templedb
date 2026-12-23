#!/usr/bin/env python3
"""
TempleDB Unified CLI

Entry point for the consolidated command-line interface.
Registers all commands and executes based on arguments.
"""
import os
import sys
from pathlib import Path

# ────────────────────────────────────────────────────────────────────
# Dev mode: prefer the materialized checkout over the frozen nix pkg.
#
# When TEMPLEDB_DEV_MODE is set, the checkout at
# ~/.config/templedb/checkouts/templedb/src wins over the nix-installed
# code. Achieved by (a) prepending checkout src to sys.path so top-level
# imports (db_utils, services.*, etc.) resolve there first, and
# (b) rewriting THIS package's __path__ so subsequent
# `from cli.commands import ...` finds submodules in the checkout even
# though `cli` itself was already loaded from nix.
#
# If dev mode is set but no checkout exists, warn to stderr so it's
# obvious you asked for something the environment can't deliver.
# Design in reports/2026-08-16-nix-profile-staleness-design.html
# ────────────────────────────────────────────────────────────────────
def _resolve_dev_checkout():
    """Delegate to _devmode, the single implementation.

    Importable from both layouts: the nix install flattens src/ into
    site-packages, and a dev tree has <tree>/src on sys.path.
    """
    from _devmode import resolve_dev_checkout
    return resolve_dev_checkout()


# Only resolved when actually asked for: this opens the DB and stats a
# few hundred paths, which every non-dev invocation would otherwise pay
# for at startup to answer a question it never asks.
_DEV_CHECKOUT = _resolve_dev_checkout() if os.environ.get("TEMPLEDB_DEV_MODE") else None

if os.environ.get("TEMPLEDB_DEV_MODE"):
    if _DEV_CHECKOUT and _DEV_CHECKOUT.exists() and (_DEV_CHECKOUT / "cli").exists():
        _dev_src = str(_DEV_CHECKOUT)
        if _dev_src not in sys.path:
            sys.path.insert(0, _dev_src)
        # Redirect submodule search for the cli package to the checkout.
        __path__ = [str(_DEV_CHECKOUT / "cli")]
    else:
        print(
            "⚠  TEMPLEDB_DEV_MODE=1 but no usable dev tree "
            f"({_DEV_CHECKOUT or 'every candidate was behind the DB'}) — "
            "running the installed package instead. "
            "`templedb publish run templedb` refreshes the canonical tree.",
            file=sys.stderr,
        )

# Ensure parent directory is in path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from cli.commands import (
    project, vcs, env, var, search, deploy, storage, admin,
    gui_launcher, config, ai, merge,
    domain, nixos, config_compiler, ast,
    file, tutorial, dev, deploy_history,
    reports, edit, source, intent, entity, handoff, tool, provenance,
    reconcile, summary, hygiene, sync, claims, reload, nix_store,
    device, impact, verify, context, knowledge,
)
from cli.commands import test as test_cmd
from cli.core import cli


def _register_top_level_aliases():
    """Register simplified top-level commands for common operations.

    These are the everyday commands — the full subcommand hierarchy
    (project, vcs, deploy, etc.) is still available for power users.
    """
    from cli.commands.commit import CommitCommand
    from services.prolog_engine import NixosLogic, TestLogic, EnvLogic

    # templedb commit <slug> <dir> -m "msg"  →  project commit
    commit_cmd = CommitCommand()
    commit_parser = cli.register_command(
        'commit', commit_cmd.commit,
        help_text='Commit workspace changes to database (alias for project commit)'
    )
    commit_parser.add_argument('project_slug', help='Project slug')
    commit_parser.add_argument('workspace_dir', help='Workspace directory')
    # The registration that `templedb commit` actually uses. Three
    # parsers declare this command — here, project.py's `project commit`
    # subparser, and commit.py's own — so an option added to one of the
    # other two is invisible from the top level, which is how -F reached
    # `vcs commit` and not this one. See cli/commit_message.py.
    from cli.commit_message import add_message_args
    add_message_args(commit_parser)
    commit_parser.add_argument('--force', action='store_true', help='Force commit (ignore conflicts)')
    commit_parser.add_argument('--strategy',
                               choices=['abort', 'force'],
                               help='Auto-resolve conflicts non-interactively '
                                    '(bypasses the interactive prompt; '
                                    'no-TTY invocations auto-abort by default)')
    commit_parser.add_argument(
        '--allow-revert-intents', action='store_true',
        help='With --strategy force, allow reverting DB writes from '
             'templedb file set (workspace-behind-DB conflicts). Off by '
             'default: --strategy force alone will refuse these to prevent '
             'silent loss of file_set writes.',
    )
    commit_parser.add_argument(
        '--allow-mass-delete', action='store_true',
        help='Permit a commit in which most tracked files are missing from '
             'the workspace and would be recorded as deletions. Off by '
             'default: that pattern almost always means the wrong directory '
             'was passed (e.g. the PARENT of a session workspace).',
    )
    commit_parser.add_argument(
        '--allow-mojibake', action='store_true', dest='allow_mojibake',
        help='Permit modifications that add double-encoded UTF-8 sequences '
             '(UTF-8 read as Latin-1 and written back as UTF-8). Refused by '
             'default, because the result is valid UTF-8 that no hash or '
             'build step can catch and that renders as invisible control '
             'characters. New files only warn.',
    )
    commit_parser.add_argument(
        '--allow-conflicts', action='store_true',
        help='Permit a commit while files still hold unsettled conflict '
             'markers in the working state. Refused by default: that text '
             'is neither side of the merge, and this path cannot even see '
             'it, so the commit it writes excludes the conflicted file '
             'while recording everything else as settled. '
             '`templedb vcs reset <slug> --all` settles them.',
    )
    cli.commands['commit'] = commit_cmd.commit

    # templedb build <slug>  →  deploy nix build
    def build_cmd(args):
        from cli.commands.deploy_nix import NixDeployCommands
        cmd = NixDeployCommands()
        return cmd.build_closure(args)

    build_parser = cli.register_command(
        'build', build_cmd,
        help_text='Build project from database (alias for deploy nix build)'
    )
    build_parser.add_argument('slug', help='Project slug')
    cli.commands['build'] = build_cmd

    # templedb push <slug>  →  publish run --force
    def push_cmd(args):
        from cli.commands.publish import PublishCommands
        cmd = PublishCommands()
        args.project = args.slug
        args.force = True
        if not hasattr(args, 'message') or not args.message:
            args.message = "TempleDB publish"
        return cmd.publish(args)

    push_parser = cli.register_command(
        'push', push_cmd,
        help_text='Publish project to git mirrors (alias for publish run --force)'
    )
    push_parser.add_argument('slug', help='Project slug')
    push_parser.add_argument('-m', '--message', help='Commit message', default='TempleDB publish')
    cli.commands['push'] = push_cmd

    # templedb validate <slug>  →  run all Prolog validators
    def validate_cmd(args):
        import db_utils
        slug = args.slug
        project = db_utils.query_one("SELECT id FROM projects WHERE slug = ?", (slug,))
        if not project:
            print(f"Project '{slug}' not found")
            return 1

        print(f"Validating {slug}...\n")
        issues = 0
        # A check that raises has NOT passed — it has told us nothing. Counted
        # separately from issues so the verdict can distinguish "your config is
        # wrong" from "this validator is broken", but either one fails the run.
        # Reporting these as "skipped" and still exiting 0 is what let the
        # nix_services/nixos_packages schema drift hide for weeks.
        errored = 0

        # Env validation
        try:
            env_logic = EnvLogic()
            env_logic.load_from_db(db_utils, slug)
            result = env_logic.audit_project(slug)
            if result.get('missing'):
                print(f"  ENV: {len(result['missing'])} missing vars: {', '.join(result['missing'])}")
                issues += len(result['missing'])
            else:
                print(f"  ENV: OK")
        except Exception as e:
            print(f"  ENV: ERROR — check could not run: {e}")
            errored += 1

        # NixOS validation (fleet-level)
        try:
            nixos_logic = NixosLogic()
            nixos_logic.load_from_db(db_utils)
            result = nixos_logic.validate_all()
            host_issues = sum(h.get('issues', 0) for h in result.get('hosts', []))
            if host_issues:
                print(f"  NIXOS: {host_issues} issues across hosts")
                issues += host_issues
            else:
                print(f"  NIXOS: OK ({len(result.get('hosts', []))} hosts)")
        except Exception as e:
            print(f"  NIXOS: ERROR — check could not run: {e}")
            errored += 1

        # Deploy validation
        try:
            from services.prolog_engine import DeploymentLogic
            pl_path = Path(__file__).parent.parent / "services" / "deploy_logic.pl"
            deploy_logic = DeploymentLogic(pl_path)
            deploy_logic.load_from_db(db_utils)
            result = deploy_logic.validate(slug)
            if result.get('has_cycle'):
                print(f"  DEPLOY: CYCLE DETECTED")
                issues += 1
            elif not result.get('can_deploy'):
                print(f"  DEPLOY: cannot deploy (missing deps: {result.get('deps', [])})")
                issues += 1
            else:
                print(f"  DEPLOY: OK (deps: {result.get('deps', [])})")
        except Exception as e:
            print(f"  DEPLOY: ERROR — check could not run: {e}")
            errored += 1

        if issues == 0 and errored == 0:
            print("\nPASS")
            return 0
        verdict = []
        if issues:
            verdict.append(f"{issues} issue{'s' if issues != 1 else ''}")
        if errored:
            verdict.append(f"{errored} check{'s' if errored != 1 else ''} errored")
        print(f"\nFAIL ({', '.join(verdict)})")
        return 1

    validate_parser = cli.register_command(
        'validate', validate_cmd,
        help_text='Run all validators (env, nixos, deploy) against a project'
    )
    validate_parser.add_argument('slug', help='Project slug')
    cli.commands['validate'] = validate_cmd


def _dev_mode_staleness_banner():
    """When TEMPLEDB_DEV_MODE=1, warn if the running checkout is behind DB.

    Cheap check: hash cli/__init__.py on disk (i.e. what we're actually
    running from) and compare to the DB's current content_hash for
    src/cli/__init__.py in the templedb project. If they differ, the
    checkout is stale relative to the DB — usually because someone did a
    `file set` without `file checkout` to refresh the disk copy.

    Silent on success. Prints one line to stderr on mismatch. Never raises.
    """
    if not os.environ.get("TEMPLEDB_DEV_MODE"):
        return
    if not _DEV_CHECKOUT or not _DEV_CHECKOUT.exists():
        return  # Already warned at module load
    try:
        import hashlib
        import sqlite3
        marker = _DEV_CHECKOUT / "cli" / "__init__.py"
        if not marker.exists():
            return
        disk_hash = hashlib.sha256(marker.read_bytes()).hexdigest()
        db_path = Path.home() / ".local" / "share" / "templedb" / "templedb.sqlite"
        if not db_path.exists():
            return
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                """SELECT fc.content_hash FROM file_contents fc
                     JOIN project_files pf ON pf.id = fc.file_id
                     JOIN projects p ON p.id = pf.project_id
                    WHERE p.slug = 'templedb'
                      AND pf.file_path = 'src/cli/__init__.py'
                      AND fc.is_current = 1""",
            ).fetchone()
        finally:
            conn.close()
        if row and row[0] != disk_hash:
            print(
                f"⚠  templedb checkout is behind DB for src/cli/__init__.py "
                f"(disk {disk_hash[:8]}, DB {row[0][:8]}). "
                f"Run `templedb publish run templedb` to refresh.",
                file=sys.stderr,
            )
    except Exception:
        # Never let a diagnostic banner break the CLI itself.
        pass


def register_all():
    """Register every command module onto the global parser.

    Extracted from main() to give the CLI's own invariants a seam.
    cli_help_is_populated and help_groups_cover_all_commands both read
    `cli.core.cli.parser`, which is EMPTY until something registers.
    That is harmless in production -- doctor runs inside main(), after
    this -- but it meant neither check could be exercised from a test
    without duplicating the list below, and a drifting duplicate of the
    registration list would defeat the purpose of having the checks at
    all.

    Idempotent it is NOT: argparse raises on a duplicate subparser
    name, so callers that may run twice must guard. main() runs once.
    """
    # Register all command modules — primary hierarchy
    dev.register(cli)
    project.register(cli)
    vcs.register(cli)
    file.register(cli)
    env.register(cli)
    var.register(cli)
    search.register(cli)
    deploy.register(cli)
    deploy_history.register(cli)
    storage.register(cli)
    admin.register(cli)
    gui_launcher.register(cli)
    config.register(cli)
    ai.register(cli)
    nixos.register(cli)
    config_compiler.register(cli)
    ast.register(cli)
    reports.register(cli)
    edit.register(cli)
    source.register(cli)
    intent.register(cli)
    entity.register(cli)
    handoff.register(cli)
    device.register(cli)
    tool.register(cli)
    provenance.register(cli)

    # `impact` is the forward-looking sibling of `provenance`: the same
    # graph, walked in the direction impact flows rather than the
    # direction provenance came from. Registered next to it so the pair
    # is discoverable together in `templedb --help`.
    impact.register(cli)
    knowledge.register(cli)

    # `verify` consumes impact (the affected set) and doctor (the check
    # roster), so it registers after the first and is grouped with the
    # second. It never replaces either: `doctor entities` stays the
    # unconditional full pass, and `verify` is the one that has to argue
    # for every check it skips.
    verify.register(cli)

    # `context` reads the same graph as the three above but answers for
    # an agent rather than for an operator: not "what did this come
    # from" or "what can it break", but "what should a run know before
    # it starts". Registered last of the four because it cites the
    # others in its own `verification-step` facet.
    context.register(cli)
    reconcile.register(cli)
    summary.register(cli)
    hygiene.register(cli)
    sync.register(cli)
    claims.register(cli)
    reload.register(cli)

    # `nix` was written with a full register() and then never called from
    # here, so the whole group (scan, generations, closure, gc-roots,
    # stats, cache) was unreachable. That is also why a generation created
    # by a direct `nixos-rebuild` could never be recorded: scan_generations
    # is the only backfill and `_record_nix_generation` on the switch path
    # was the only other writer of nix_generations.
    nix_store.register(cli)

    # `test` has exactly the same history as `nix` above: a full
    # register() written and never called, so `templedb test` has never
    # existed -- the runner was reachable only by importing `run_tests`
    # in-process or through run_tests.sh. That is why nothing noticed
    # that its revision pin was `ORDER BY commit_timestamp DESC LIMIT 1`
    # over the whole project: the command that would have shown you was
    # not wired up. Registered under the alias `test_cmd` because the
    # bare name would read as the stdlib-adjacent `test` package at the
    # top of this module.
    test_cmd.register(cli)

    # Lazy imports for optional modules
    try:
        from cli.commands import graph
        graph.register(cli)
    except ImportError:
        pass

    from cli.commands import publish, system
    publish.register(cli)
    tutorial.register(cli)
    domain.register(cli)
    merge.register(cli)

    # Top-level aliases for convenience
    system.register(cli)

    # Simplified top-level commands
    _register_top_level_aliases()


def main():
    """Main CLI entry point"""
    _dev_mode_staleness_banner()
    register_all()

    # Execute
    exit_code = cli.execute()
    sys.exit(exit_code)


if __name__ == '__main__':
    main()
