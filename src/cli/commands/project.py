#!/usr/bin/env python3
"""
Project management commands
"""
import sys
import os
import subprocess
from pathlib import Path
from typing import Optional

# Import will be resolved at runtime
sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from cli.commands.checkout import CheckoutCommand
from cli.commands.commit import CommitCommand
from project_context import ProjectContext, get_project_context
from logger import get_logger

logger = get_logger(__name__)


class ProjectCommands(Command):
    """Project management command handlers"""

    def __init__(self):
        super().__init__()
        """Initialize with service context"""
        from services.context import ServiceContext
        self.ctx = ServiceContext()
        self.service = self.ctx.get_project_service()

        # Keep repositories for backward compatibility with methods not yet refactored
        self.project_repo = self.ctx.project_repo
        self.file_repo = self.ctx.file_repo

    def create_project(self, args) -> int:
        """Create a new project in the DB — no filesystem directory needed."""
        from error_handler import ValidationError

        slug = args.slug
        name = getattr(args, 'name', None) or slug

        try:
            self.service._validate_slug(slug)
            project_id = self.service.create_project(
                slug=slug,
                name=name,
                repo_url=f"templedb://{slug}",
                git_branch='main'
            )

            # Create default main branch
            from db_utils import execute
            execute(
                "INSERT OR IGNORE INTO vcs_branches (project_id, branch_name, is_default) VALUES (?, 'main', 1)",
                (project_id,)
            )

            edit_workspace = Path.home() / ".config" / "templedb" / "edit-workspaces" / slug

            print(f"Created project: {slug} (ID {project_id})")
            print(f"   Edit workspace: {edit_workspace}/ (create with: templedb edit {slug})")
            print()
            print("Start working:")
            print(f"   templedb edit {slug}                       # opens $EDITOR in a writable workspace")
            print(f"   templedb file set {slug} README.md < /path/to/content  # or a single-file edit")
            print(f"   templedb commit {slug} {edit_workspace} -m 'initial commit'")

            return 0

        except ValidationError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"{e.solution}")
            return 1
        except Exception as e:
            logger.error(f"Failed to create project: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    def init_project(self, args) -> int:
        """Initialize current directory as a TempleDB project"""
        from error_handler import ValidationError

        project_path = Path(os.getcwd()).resolve()

        try:
            result = self.service.init_project(
                project_path=project_path,
                slug=args.slug,
                name=args.name
            )

            print(f"✅ Initialized TempleDB project: {result['slug']}")
            print(f"   Project root: {result['root']}")
            print(f"   .templedb marker created")
            print()
            print("Next steps:")
            print(f"   templedb sync      # Scan and import files")
            print(f"   templedb status    # Show current project status")

            return 0

        except ValidationError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"{e.solution}")
            return 1
        except Exception as e:
            logger.error(f"Failed to initialize project: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    def import_project(self, args) -> int:
        """Import a project from filesystem into database"""
        from error_handler import ValidationError

        try:
            project_path = Path(args.path).resolve()
            dry_run = hasattr(args, 'dry_run') and args.dry_run
            allow_non_nix = hasattr(args, 'allow_non_nix') and args.allow_non_nix
            generate_flake = hasattr(args, 'generate_flake') and args.generate_flake
            project_category = getattr(args, 'category', 'package')

            stats = self.service.import_project(
                project_path=project_path,
                slug=args.slug,
                dry_run=dry_run,
                allow_non_nix=allow_non_nix,
                generate_flake=generate_flake,
                project_category=project_category
            )

            print(f"\n📈 Import Statistics:")
            print(f"   Files scanned: {stats.total_files_scanned}")
            print(f"   Files imported: {stats.files_imported}")
            print(f"   Content stored: {stats.content_stored}")
            print(f"   Versions created: {stats.versions_created}")
            print(f"   SQL objects: {stats.sql_objects_found}")

            return 0

        except ValidationError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"{e.solution}")
            return 1
        except Exception as e:
            logger.error(f"Import failed: {e}")
            logger.debug("Full error:", exc_info=True)
            logger.info("  Common fixes:")
            logger.info("    - Ensure the path exists and is a directory")
            logger.info("    - Add --allow-non-nix if the project has no flake.nix")
            logger.info("    - Use --slug <name> if the directory name isn't a valid slug")
            return 1

    def list_projects(self, args) -> int:
        """List all projects"""
        from db_utils import get_connection

        # Check for filters
        nix_only = hasattr(args, 'nix_only') and args.nix_only
        category_filter = getattr(args, 'category', None)
        # --type replaces `nixos list-configs`, which was this query with
        # project_type hardcoded to 'nixos-config'. Note it is a different
        # column from --category: project_type is regular/nixos-config/
        # service, project_category is package/home-module/nixos-module,
        # and the live data varies them independently.
        type_filter = getattr(args, 'type', None)

        if nix_only or category_filter or type_filter:
            # Use custom query for filtered results
            conn = get_connection()
            cursor = conn.cursor()

            query = """
                SELECT p.slug, p.name, p.project_category, p.project_type,
                       p.is_nix_project, p.flake_check_status,
                       COUNT(DISTINCT pf.id) as file_count,
                       SUM(pf.lines_of_code) as total_lines
                FROM projects p
                LEFT JOIN project_files pf ON pf.project_id = p.id
                WHERE 1=1
            """
            params = []

            if nix_only:
                query += " AND p.is_nix_project = 1"

            if category_filter:
                query += " AND p.project_category = ?"
                params.append(category_filter)

            if type_filter:
                query += " AND p.project_type = ?"
                params.append(type_filter)

            query += " GROUP BY p.id ORDER BY p.slug"

            cursor.execute(query, params)
            projects = [dict(row) for row in cursor.fetchall()]

            if not projects:
                print("No projects found matching filters")
                return 0

            # project_type is in the table only when it was filtered on,
            # so `--type nixos-config` shows the column it selected by.
            # "Nix Projects" is wrong as a title for a --type filter;
            # that heading belongs to the --nix-only/--category case.
            if type_filter and not (nix_only or category_filter):
                columns = ['slug', 'name', 'project_type',
                           'project_category', 'file_count', 'total_lines']
                title = f"Projects of type {type_filter!r}"
            else:
                columns = ['slug', 'name', 'project_category',
                           'flake_check_status', 'file_count', 'total_lines']
                title = "Nix Projects"
            print(self.format_table(projects, columns, title=title))

        else:
            # Default: show all projects
            projects = self.service.get_all()

        from cli.json_output import emit_list
        fields = ['slug', 'name', 'file_count', 'total_lines']
        items = [{k: p.get(k) for k in fields} for p in (projects or [])]

        def _human(items):
            if not items:
                print("No projects found")
                return
            print(self.format_table(items, fields, title="Projects"))

        return emit_list(args, items, human_fn=_human)

    def show_project(self, args) -> int:
        """Show detailed project information"""
        from error_handler import ResourceNotFoundError

        try:
            project = self.service.get_by_slug(args.slug, required=True)

            print(f"\nProject: {project['slug']}")
            print(f"Name: {project['name']}")
            print(f"Repository: {project.get('repo_url', 'N/A')}")
            print(f"Branch: {project.get('git_branch', 'N/A')}")

            # Get file statistics
            stats = self.service.get_statistics(project['id'])

            if stats:
                # total_lines is SUM(lines_of_code), and SUM over no
                # non-NULL values is NULL — format(None, ',') raises, so
                # the command printed six of its eight lines and exited 1
                # on 10 of 30 projects. prediction_dashboards has 32 files,
                # 8 file types, a branch and a commit, none of which was
                # ever shown because it died on the line before.
                print(f"\nFiles: {stats['file_count']}")
                print(f"Lines of code: {stats['total_lines'] or 0:,}")
                print(f"File types: {stats['file_types']}")

            # Get VCS info
            vcs_info = self.service.get_vcs_info(project['id'])

            if vcs_info and vcs_info['branch_count'] > 0:
                print(f"\nVCS Branches: {vcs_info['branch_count']}")
                print(f"VCS Commits: {vcs_info['commit_count']}")

            print()
            return 0

        except ResourceNotFoundError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"{e.solution}")
            return 1

    def validate_project(self, args) -> int:
        """Validate a project's Nix flake"""
        from error_handler import ResourceNotFoundError, ValidationError
        from db_utils import get_connection
        from services.nix_validation_service import NixValidationService
        from pathlib import Path

        try:
            project = self.service.get_by_slug(args.slug, required=True)

            # Check if it's a Nix project
            if not project.get('is_nix_project'):
                print(f"⚠  Project '{args.slug}' is not a Nix project")
                print("   Import with a flake.nix to enable Nix validation")
                return 1

            # Get project path — prefer the operational checkout over
            # the legacy repo_url import path.
            from sync.manager import SyncManager
            try:
                project_path = SyncManager(args.slug).get_checkout_path()
            except (ValueError, KeyError):
                project_path = Path(project['repo_url'])
            if not project_path.exists():
                raise ValidationError(
                    f"Project path does not exist: {project_path}",
                    solution="Run: templedb project checkout " + args.slug
                )

            print(f"Validating Nix flake for project: {args.slug}")
            print(f"Path: {project_path}\n")

            # Run validation
            db_conn = get_connection()
            nix_service = NixValidationService(db_conn)

            validation_result = nix_service.validate_and_store(
                project['id'],
                project_path,
                quick=False  # Full validation including build
            )

            if validation_result.success:
                print("✅ Validation successful!")
                print(f"   Duration: {validation_result.duration_seconds:.2f}s")
                return 0
            else:
                print("❌ Validation failed")
                print(f"\nError: {validation_result.error}")
                if validation_result.error_log:
                    print(f"\nDetails:\n{validation_result.error_log}")
                return 1

        except (ResourceNotFoundError, ValidationError) as e:
            logger.error(f"{e}")
            if hasattr(e, 'solution') and e.solution:
                logger.info(f"{e.solution}")
            return 1
        except Exception as e:
            logger.error(f"Validation failed: {e}", exc_info=True)
            return 1

    def sync_project(self, args) -> int:
        """Re-import project from filesystem"""
        # If no slug provided, try CWD-based discovery
        if hasattr(args, 'slug') and args.slug:
            slug = args.slug
            project = self.project_repo.get_by_slug(slug)
            if not project:
                logger.error(f"Project '{slug}' not found")
                return 1

            repo_path = project.get('repo_url')
            if not repo_path or not Path(repo_path).exists():
                logger.error(f"Project path not found: {repo_path}")
                return 1
        else:
            # CWD-based discovery
            ctx = get_project_context(required=True)
            slug = ctx.slug
            repo_path = str(ctx.root)
            logger.info(f"Discovered project from CWD: {slug}")

        logger.info(f"Syncing {slug} from {repo_path}...")

        try:
            from importer import ProjectImporter
            from cli.json_output import emit, emit_error

            importer = ProjectImporter(slug, repo_path, dry_run=False)
            stats = importer.import_files()

            data = {
                "project": slug,
                "path": repo_path,
                "files_scanned": stats.total_files_scanned,
                "files_imported": stats.files_imported,
                "content_stored": stats.content_stored,
                "versions_created": stats.versions_created,
                "sql_objects": stats.sql_objects_found,
            }

            def _human(d):
                print(f"Synced {d['project']} from {d['path']}")
                print(f"  Files scanned:    {d['files_scanned']}")
                print(f"  Files imported:   {d['files_imported']}")
                print(f"  Content stored:   {d['content_stored']}")
                print(f"  Versions created: {d['versions_created']}")
                print(f"  SQL objects:      {d['sql_objects']}")

            return emit(args, data, human_fn=_human)
        except Exception as e:
            from cli.json_output import emit_error
            return emit_error(args, "SYNC_FAILED", f"Sync failed: {e}")

    def remove_project(self, args) -> int:
        """Remove a project from database"""
        from error_handler import ResourceNotFoundError

        try:
            # Verify project exists
            project = self.service.get_by_slug(args.slug, required=True)

            if not args.force:
                response = input(f"Remove project '{args.slug}' and all its data? (yes/no): ")
                if response.lower() != 'yes':
                    print("Cancelled")
                    return 0

            # Delete project via service
            detached = self.service.delete_project(args.slug)
            logger.info(f"Removed project: {args.slug}")
            # Agent history is detached, not deleted — it is a true
            # record of work that happened, and the schema says so for
            # `nix_generations` already. Printed rather than logged at
            # debug: "the project is gone but 839 work-log rows are not"
            # is something the operator should be told once, not have to
            # go looking for.
            for table, n in sorted(detached.items()):
                print(f"  kept {n} {table} row(s), detached from the project")
            return 0

        except ResourceNotFoundError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"{e.solution}")
            return 1

    def set_category(self, args) -> int:
        """Set project category and Nix flags"""
        from db_utils import get_connection

        conn = get_connection()
        row = conn.execute("SELECT id, slug, project_category, is_nix_project, flake_check_status FROM projects WHERE slug = ?", (args.slug,)).fetchone()
        if not row:
            print(f"Project '{args.slug}' not found", file=sys.stderr)
            return 1

        updates = {}
        if args.category:
            updates['project_category'] = args.category
            # home-module and nixos-module imply is_nix_project
            if args.category in ('home-module', 'nixos-module', 'service') and not args.no_nix:
                updates['is_nix_project'] = 1
        if args.nix:
            updates['is_nix_project'] = 1
        if args.no_nix:
            updates['is_nix_project'] = 0
        if args.flake_status:
            updates['flake_check_status'] = args.flake_status

        if not updates:
            print("Nothing to update. Specify --category, --nix/--no-nix, or --flake-status.", file=sys.stderr)
            return 1

        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE projects SET {set_clause} WHERE slug = ?", list(updates.values()) + [args.slug])
        conn.commit()

        print(f"Updated '{args.slug}':")
        for k, v in updates.items():
            print(f"  {k} = {v}")
        return 0

    def set_path(self, args) -> int:
        """Point a project at where it actually lives.

        `repo_url` carries two different kinds of value: a filesystem
        origin, or the `templedb://<slug>` sentinel that `project create`
        writes for a project with no filesystem origin at all. Nothing
        could set either after creation, so a project whose directory
        moved or was a tmpdir kept a dead pointer, and the only remedies
        were raw SQL or `project checkout --force`, which overwrites the
        target. Hence this command.
        """
        from db_utils import get_connection

        conn = get_connection()
        row = conn.execute(
            "SELECT id, slug, repo_url FROM projects WHERE slug = ?",
            (args.slug,)
        ).fetchone()
        if not row:
            print(f"Project '{args.slug}' not found", file=sys.stderr)
            return 1

        sentinel = f"templedb://{args.slug}"
        registered = None

        if args.path in ('db', 'db-native') or args.path == sentinel:
            # Match `project create`'s spelling exactly rather than
            # inventing a second one readers would also have to learn.
            new_url = sentinel
        else:
            path = Path(args.path).expanduser()
            if not path.is_absolute():
                path = (Path.cwd() / path).resolve()
            if not path.exists() and not args.force:
                print(f"Path does not exist: {path}", file=sys.stderr)
                print("  Pass 'db' for a project with no filesystem "
                      "origin, or --force to set it anyway.",
                      file=sys.stderr)
                return 1
            new_url = str(path)

            # A tree under checkouts/ or edit-workspaces/ is one templedb
            # resolves against, so record it in `checkouts` too. An
            # unregistered canonical tree is invisible to resolve() even
            # while it sits on disk fully current, which is its own
            # confusing failure: commands report no checkout and then
            # refuse to overwrite the directory that is right there.
            if path.exists() and not args.no_register:
                from repositories.checkout_repository import CheckoutRepository
                kind = CheckoutRepository.classify_path(str(path))
                if kind == 'scratch':
                    print(f"Note: {path} is not under checkouts/ or "
                          "edit-workspaces/, so it was not registered as "
                          "a resolvable tree.", file=sys.stderr)
                else:
                    CheckoutRepository().create_or_update(
                        row['id'], str(path),
                        branch_name=args.branch, kind=kind)
                    registered = kind

        conn.execute("UPDATE projects SET repo_url = ? WHERE slug = ?",
                     (new_url, args.slug))
        conn.commit()

        print(f"Updated '{args.slug}':")
        print(f"  repo_url was: {row['repo_url'] or '(empty)'}")
        print(f"  repo_url now: {new_url}")
        if registered:
            print(f"  registered in checkouts as kind={registered}")
        return 0

    def generate_envrc(self, args) -> int:
        """Generate .envrc file for a project"""
        project = self.project_repo.get_by_slug(args.slug)
        if not project:
            logger.error(f"Project '{args.slug}' not found")
            return 1

        repo_url = project.get('repo_url')
        if not repo_url:
            logger.error(f"Project '{args.slug}' has no repo_url set")
            return 1

        project_path = Path(repo_url)
        if not project_path.exists():
            logger.error(f"Project path does not exist: {project_path}")
            return 1

        envrc_path = project_path / ".envrc"

        if envrc_path.exists() and not args.force:
            logger.info(f"✓ .envrc already exists at {envrc_path}")
            logger.info("  Use --force to overwrite")
            return 0

        # Standard .envrc content that calls templedb env direnv.
        #
        # Resolved off PATH deliberately, not as an absolute path. This
        # used to derive one from __file__ ('../../../templedb'), which
        # was wrong twice over: in a deployed build it computes
        # <store>/lib/python3.13/templedb -- the package keeps its
        # entrypoint in <store>/bin -- so the generated .envrc named a
        # file that has never existed and direnv failed on every cd
        # into the project. And even the corrected store path would be
        # wrong to write down, because it rotates on every rebuild and
        # is garbage-collectable: a committed .envrc pinning one breaks
        # as soon as the generation that produced it is collected.
        #
        # `templedb` on PATH is what every other generated artifact and
        # every doc already assumes, and it survives rebuilds.
        envrc_content = 'eval "$(templedb env direnv)"\n'

        envrc_path.write_text(envrc_content)
        logger.info(f"✅ Generated .envrc at {envrc_path}")
        return 0


def register(cli):
    """Register project commands with CLI"""
    cmd = ProjectCommands()

    # Create project command group
    project_parser = cli.register_command(
        'project',
        None,  # No handler for parent
        help_text='Project management'
    )
    subparsers = project_parser.add_subparsers(dest='project_subcommand', required=True)

    # project create
    create_parser = subparsers.add_parser('create', help='Create project in DB (no directory needed; use `templedb edit` to work on it)')
    create_parser.add_argument('slug', help='Project slug')
    create_parser.add_argument('--name', help='Project name (default: slug)')
    cli.commands['project.create'] = cmd.create_project

    # project init
    init_parser = subparsers.add_parser('init', help='Initialize current directory as TempleDB project')
    init_parser.add_argument('--slug', help='Project slug (default: directory name)')
    init_parser.add_argument('--name', help='Project name (default: slug)')
    cli.commands['project.init'] = cmd.init_project

    # project import
    import_parser = subparsers.add_parser('import', help='Import project from filesystem')
    import_parser.add_argument('path', help='Path to project directory')
    import_parser.add_argument('--slug', help='Project slug (default: directory name)')
    import_parser.add_argument('--dry-run', action='store_true', help='Dry run (no changes)')
    import_parser.add_argument('--allow-non-nix', action='store_true', dest='allow_non_nix',
                               help='Allow importing projects without flake.nix (limited features)')
    import_parser.add_argument('--generate-flake', action='store_true', dest='generate_flake',
                               help='Generate a starter flake.nix if missing')
    import_parser.add_argument('--category', choices=['package', 'service', 'desktop-app', 'nixos-module', 'home-module'],
                               default='package', help='Project category (default: package)')
    cli.commands['project.import'] = cmd.import_project

    # project list
    list_parser = subparsers.add_parser('list', help='List all projects', aliases=['ls'])
    list_parser.add_argument('--nix-only', action='store_true', dest='nix_only',
                            help='Show only Nix projects')
    list_parser.add_argument('--category', choices=['package', 'service', 'desktop-app', 'nixos-module', 'home-module'],
                            help='Filter by project category')
    # Replaces `nixos list-configs`, which was `--type nixos-config`.
    # Distinct from --category: project_type and project_category are
    # separate columns with separate vocabularies.
    list_parser.add_argument('--type', dest='type',
                            choices=['regular', 'nixos-config', 'service'],
                            help='Filter by project type (was: nixos '
                                 'list-configs, i.e. --type nixos-config)')
    cli.commands['project.list'] = cmd.list_projects
    cli.commands['project.ls'] = cmd.list_projects

    # project show
    show_parser = subparsers.add_parser('show', help='Show project details')
    show_parser.add_argument('slug', help='Project slug')
    cli.commands['project.show'] = cmd.show_project

    # project validate
    validate_parser = subparsers.add_parser('validate', help='Validate Nix flake')
    validate_parser.add_argument('slug', help='Project slug')
    cli.commands['project.validate'] = cmd.validate_project

    # project sync
    sync_parser = subparsers.add_parser('sync', help='Re-import project from filesystem')
    sync_parser.add_argument('slug', nargs='?', help='Project slug (optional, uses CWD if omitted)')
    cli.commands['project.sync'] = cmd.sync_project

    # project set-category
    set_cat_parser = subparsers.add_parser('set-category', help='Set project category and Nix flags')
    set_cat_parser.add_argument('slug', help='Project slug')
    set_cat_parser.add_argument('--category', '-c',
                                choices=['package', 'service', 'desktop-app', 'nixos-module', 'home-module'],
                                help='Project category')
    set_cat_parser.add_argument('--nix', action='store_true', help='Mark as a Nix project (is_nix_project=1)')
    set_cat_parser.add_argument('--no-nix', action='store_true', dest='no_nix', help='Unmark as Nix project')
    set_cat_parser.add_argument('--flake-status',
                                choices=['valid', 'invalid', 'unknown'],
                                dest='flake_status',
                                help='Set flake_check_status')
    cli.commands['project.set-category'] = cmd.set_category

    # project set-path
    set_path_parser = subparsers.add_parser(
        'set-path',
        help="Set where a project lives (repo_url), and register the tree")
    set_path_parser.add_argument('slug', help='Project slug')
    set_path_parser.add_argument(
        'path',
        help="Directory the project lives in, or 'db' for a project with "
             "no filesystem origin (stores templedb://<slug>)")
    set_path_parser.add_argument(
        '--branch', default='main',
        help='Branch to record for the checkout (default: main)')
    set_path_parser.add_argument(
        '--no-register', action='store_true', dest='no_register',
        help='Update repo_url only; do not register the tree in checkouts')
    set_path_parser.add_argument(
        '--force', '-f', action='store_true',
        help='Set the path even though it does not exist')
    cli.commands['project.set-path'] = cmd.set_path

    # project rm
    rm_parser = subparsers.add_parser('rm', help='Remove project from database')
    rm_parser.add_argument('slug', help='Project slug')
    rm_parser.add_argument('--force', '-f', action='store_true', help='Skip confirmation')
    cli.commands['project.rm'] = cmd.remove_project

    # project generate-envrc
    envrc_parser = subparsers.add_parser('generate-envrc', help='Generate .envrc file for project')
    envrc_parser.add_argument('slug', help='Project slug')
    envrc_parser.add_argument('--force', '-f', action='store_true', help='Overwrite existing .envrc')
    cli.commands['project.generate-envrc'] = cmd.generate_envrc

    # project checkout
    checkout_cmd = CheckoutCommand()
    checkout_parser = subparsers.add_parser('checkout', help='Checkout project to filesystem')
    checkout_parser.add_argument('project_slug', help='Project slug')
    checkout_parser.add_argument('target_dir', help='Target directory for checkout')
    checkout_parser.add_argument('--force', '-f', action='store_true', help='Overwrite existing directory')
    checkout_parser.add_argument('--writable', '-w', action='store_true', help='Make checkout writable (default: read-only)')
    cli.commands['project.checkout'] = checkout_cmd.checkout

    # project checkout-list
    checkout_list_parser = subparsers.add_parser('checkout-list', help='List active checkouts')
    checkout_list_parser.add_argument('project_slug', nargs='?', help='Project slug (optional, lists all if omitted)')
    cli.commands['project.checkout-list'] = checkout_cmd.list_checkouts

    # project checkout-status
    checkout_status_parser = subparsers.add_parser('checkout-status', help='Show checkout status')
    checkout_status_parser.add_argument('project_slug', help='Project slug')
    checkout_status_parser.add_argument('checkout_path', help='Checkout directory path')
    cli.commands['project.checkout-status'] = checkout_cmd.status

    # project checkout-pull
    checkout_pull_parser = subparsers.add_parser('checkout-pull', help='Pull latest changes to checkout')
    checkout_pull_parser.add_argument('project_slug', help='Project slug')
    checkout_pull_parser.add_argument('checkout_path', help='Checkout directory path')
    cli.commands['project.checkout-pull'] = checkout_cmd.pull

    # project checkout-diff
    checkout_diff_parser = subparsers.add_parser('checkout-diff', help='Show diff between checkout and database')
    checkout_diff_parser.add_argument('project_slug', help='Project slug')
    checkout_diff_parser.add_argument('checkout_path', help='Checkout directory path')
    checkout_diff_parser.add_argument('file', nargs='?', help='File pattern to diff (optional)')
    checkout_diff_parser.add_argument(
        '--since-checkout', action='store_true',
        help='Compare against what was materialized into this tree, not the '
             'current database — i.e. what was edited here. Use this before '
             'deleting a workspace; the default answers the different '
             'question of what committing this tree would change. Files '
             'created in the tree have no checkout baseline and are not '
             'listed.')
    cli.commands['project.checkout-diff'] = checkout_cmd.diff

    # project commit
    commit_cmd = CommitCommand()
    commit_parser = subparsers.add_parser('commit', help='Commit workspace changes to database')
    commit_parser.add_argument('project_slug', help='Project slug')
    commit_parser.add_argument('workspace_dir', help='Workspace directory')
    # -F as well as -m, and -m no longer required=True. This command
    # diffs a whole directory, so it is the more dangerous of the two
    # `commit`s — and until now it was also the only one that could
    # still eat a message to shell command substitution (`vcs commit`
    # got -F first). See cli/commit_message.py.
    from cli.commit_message import add_message_args
    add_message_args(commit_parser)
    commit_parser.add_argument('--force', '-f', action='store_true', help='Force commit, overwrite conflicts')
    commit_parser.add_argument('--strategy', choices=['abort', 'force', 'rebase'], help='Conflict resolution strategy')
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
        '--allow-conflicts', action='store_true',
        help='Permit a commit while files still hold unsettled conflict '
             'markers in the working state. Refused by default; '
             '`templedb vcs reset <slug> --all` settles them.',
    )

    # Metadata options
    commit_parser.add_argument('--interactive', '-i', action='store_true', help='Interactive mode for rich metadata')
    commit_parser.add_argument('--intent', help='High-level intent/purpose of the commit')
    commit_parser.add_argument('--type', choices=['feature', 'bugfix', 'refactor', 'docs', 'test', 'chore', 'perf', 'style'], help='Type of change')
    commit_parser.add_argument('--scope', help='Scope/area of codebase affected')
    commit_parser.add_argument('--breaking', action='store_true', help='Mark as breaking change')
    commit_parser.add_argument('--impact', choices=['low', 'medium', 'high', 'critical'], help='Impact level')
    commit_parser.add_argument('--ai-assisted', action='store_true', help='Mark as AI-assisted')
    commit_parser.add_argument('--ai-tool', help='AI tool used (e.g., Claude, GPT-4)')
    commit_parser.add_argument('--confidence', choices=['low', 'medium', 'high'], help='Confidence level')
    commit_parser.add_argument('--tags', help='Comma-separated tags')

    cli.commands['project.commit'] = commit_cmd.commit
