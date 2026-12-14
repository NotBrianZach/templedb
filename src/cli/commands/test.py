#!/usr/bin/env python3
"""
Test command — run QA tests against TempleDB-managed projects.

Usage:
    templedb test <project>           # auto-detect and test
    templedb test <project> -v        # verbose output
    templedb test <project> --dry-run # show what would be tested
    templedb test --list              # list testable projects
"""
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class TestCommands(Command):
    """Test command handlers"""

    def run(self, args) -> int:
        """Run tests for a project."""
        if hasattr(args, 'list_projects') and args.list_projects:
            return self._list_testable()

        slug = args.project
        verbose = getattr(args, 'verbose', False)
        dry_run = getattr(args, 'dry_run', False)
        production = getattr(args, 'production', False)

        # Production QA mode — test against live site
        if production and slug == 'bza':
            from test_runner import run_bza_production_qa
            success = run_bza_production_qa(verbose=verbose)
            return 0 if success else 1

        # Find project path
        project = self.query_one("SELECT * FROM projects WHERE slug = ?", (slug,))
        if not project:
            print(f"Project '{slug}' not found")
            return 1

        # Determine project path — prefer FHS deployment dir, then repo_url, then checkout
        fhs_path = Path.home() / ".local" / "share" / "templedb" / "fhs-deployments" / slug / "working"
        checkout = Path.home() / ".config" / "templedb" / "checkouts" / slug
        repo_path = Path(project.get("repo_url", "")) if project.get("repo_url") else None

        if fhs_path.exists() and (fhs_path / "frontend").exists():
            project_path = fhs_path
        elif repo_path and repo_path.exists() and (
            (repo_path / "src" / "gui.py").exists() or
            (repo_path / "frontend" / "package.json").exists() or
            (repo_path / "package.json").exists() or
            (repo_path / "backend" / "app.py").exists() or
            (repo_path / "app.py").exists()
        ):
            project_path = repo_path
        elif checkout.exists():
            project_path = checkout
        elif repo_path and repo_path.exists():
            project_path = repo_path
        else:
            print(f"No checkout or repo found for '{slug}'")
            print(f"  Try: templedb project checkout {slug}")
            return 1

        # Identity-only: answer "what would this run be attributed to?"
        # without running anything. The question people were previously
        # answering by reading test_runs.commit_id after the fact, which
        # is where the unearned pin was invisible.
        if getattr(args, 'identity', False):
            return self._print_identity(slug, project_path)

        # Import and run
        from test_runner import run_tests
        if getattr(args, 'snapshot', False):
            return self._run_on_snapshot(slug, verbose, dry_run)
        success = run_tests(slug, project_path, verbose=verbose, dry_run=dry_run)
        return 0 if success else 1

    def _print_identity(self, slug: str, project_path: Path) -> int:
        from test_runner import capture_identity
        ident = capture_identity(slug, project_path)
        if ident is None:
            print("Execution identity unavailable (pre-158 database?)")
            return 1
        print(f"\n  tree          {ident.tree_path}")
        print(f"  kind          {ident.tree_kind}")
        print(f"  digest        {ident.tree_digest}")
        print(f"  files         {len(ident.manifest)}")
        print(f"  branch        {ident.branch_name or '-'}")
        print(f"  session       {ident.session_id or '-'}")
        print(f"  host          {ident.host_name}")
        print(f"  env digest    {ident.env_digest}")
        print(f"  resolution    {ident.resolution}")
        print(f"  would pin     {ident.commit_id or '(nothing — unpinned)'}")
        print(f"  because       {ident.resolution_detail}")
        if ident.dirty_files:
            print(f"  differing     {len(ident.dirty_files)} file(s):")
            for p in ident.dirty_files[:10]:
                print(f"                  {p}")
        print()
        return 0 if ident.is_verified else 1

    def _run_on_snapshot(self, slug: str, verbose: bool, dry_run: bool) -> int:
        """Run against an immutable materialization of the DB snapshot.

        The difference from a normal run is not convenience. Against a
        live workspace, `dirty` and `mutated` are *detected*; against a
        read-only tree nothing else knows the path of, they are
        unreachable, so a green run here is the strongest form of the
        evidence this command can produce.
        """
        import shutil
        import stat
        from services.execution_identity import materialize_snapshot
        from test_runner import run_tests

        root = materialize_snapshot(slug)
        if root is None:
            print(f"Could not materialize a snapshot for '{slug}'")
            return 1
        print(f"Snapshot: {root} (read-only)")
        try:
            success = run_tests(slug, root, verbose=verbose, dry_run=dry_run,
                                tree_kind='snapshot')
            return 0 if success else 1
        finally:
            # The tree is 0444/0555 by design, so rmtree needs the write
            # bit back first — deepest-first, or chmod on a directory
            # locks out the children still inside it.
            for p in sorted(root.rglob("*"), reverse=True):
                try:
                    p.chmod(p.stat().st_mode | stat.S_IWUSR)
                except OSError:
                    pass
            try:
                root.chmod(root.stat().st_mode | stat.S_IWUSR)
                shutil.rmtree(root)
            except OSError as e:
                print(f"  (snapshot left at {root}: {e})")

    def _list_testable(self) -> int:
        """List projects that can be tested."""
        from test_runner import detect_project_type, PROJECT_TESTS

        projects = self.query_all(
            "SELECT slug, repo_url FROM projects ORDER BY slug")

        print(f"\nTestable projects:\n")
        for p in projects:
            slug = p["slug"]
            checkout = Path.home() / ".config" / "templedb" / "checkouts" / slug
            repo_path = Path(p.get("repo_url", "")) if p.get("repo_url") else None
            path = checkout if checkout.exists() else repo_path

            if path and path.exists():
                ptype = detect_project_type(path)
                has_tests = slug in PROJECT_TESTS
                marker = "***" if has_tests else "   "
                print(f"  {marker} {slug:30s}  type={ptype:10s}  {'(has test defs)' if has_tests else ''}")

        print(f"\n  *** = has project-specific test definitions")
        print(f"  Others will get basic page-load tests if auto-detected as a web project")
        return 0


def register(cli):
    """Register test commands"""
    cmd = TestCommands()

    test_parser = cli.register_command(
        'test',
        cmd.run,
        help_text='Run QA tests against a TempleDB-managed project'
    )
    test_parser.add_argument('project', nargs='?', help='Project slug to test')
    test_parser.add_argument('-v', '--verbose', action='store_true', help='Verbose output')
    test_parser.add_argument('--dry-run', action='store_true', help='Show what would be tested')
    test_parser.add_argument('--production', action='store_true',
                            help='Test against live production site')
    test_parser.add_argument('--snapshot', action='store_true',
                            help='Run against an immutable materialization of '
                                 'the DB snapshot, so the revision pin cannot '
                                 'be invalidated by a mid-run edit')
    test_parser.add_argument('--identity', action='store_true',
                            help='Print the execution identity this run would '
                                 'be attributed to, and exit without running')
    test_parser.add_argument('--list', dest='list_projects', action='store_true',
                            help='List testable projects')
