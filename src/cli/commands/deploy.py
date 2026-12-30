#!/usr/bin/env python3
"""
Deployment management commands for TempleDB
"""
import os
import sys
import subprocess
import shutil
import re
from pathlib import Path
from typing import Optional
from datetime import datetime

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from deployment_config import DeploymentConfigManager
from logger import get_logger
import db_utils

logger = get_logger(__name__)


def _iso(epoch: float) -> str:
    """
    A UTC timestamp in the format the rest of deployment_history uses.

    `datetime('now')` and CURRENT_TIMESTAMP are both UTC 'YYYY-MM-DD HH:MM:SS'
    in SQLite, so an override has to match or the column holds two formats and
    nothing can order by it.
    """
    return datetime.utcfromtimestamp(epoch).strftime('%Y-%m-%d %H:%M:%S')


def _verify_live(tracking_service, project, target: str, deployment_id: int) -> None:
    """
    Ask the deployed thing which commit it is now serving, and record it.

    Runs only on a successful deploy, and only for a target that declares an
    `access_url` — a NixOS host or a local target has nothing to probe, and a
    skipped check is better recorded as nothing than as a failure.

    Deliberately swallows everything. This is bookkeeping about a deploy that
    has already happened: a probe that cannot be made must not turn a
    successful deploy into a failed command. The row not appearing IS the
    signal, and `templedb deploy status` reports a deployment whose check is
    missing differently from one whose check failed.
    """
    try:
        head = tracking_service.default_branch_head(project['id'])
        if not head:
            return
        row = db_utils.query_one(
            """SELECT access_url FROM deployment_targets
                WHERE project_id = ? AND target_name = ?
                  AND access_url IS NOT NULL AND access_url != ''""",
            (project['id'], target),
        )
        if not row:
            return
        result = tracking_service.run_version_health_check(
            deployment_id=deployment_id,
            base_url=row['access_url'],
            expected_commit=head,
        )
        if result.status == 'pass':
            print(f"✓ live commit matches graph ({head[:16]})")
        elif result.status == 'skip':
            print(f"• live commit not checked: {result.error_message}")
        else:
            # Printed, not raised. The deploy succeeded; what failed is the
            # agreement between what shipped and what is being served, and the
            # operator is the one who decides what that means.
            print(f"✗ live commit does not match graph: {result.error_message}")
    except Exception as e:
        logger.warning(f"Failed to verify the live commit: {e}")


from cli.commands.deploy_ops import DeployOpsMixin


class DeployCommands(DeployOpsMixin, Command):
    """Deployment command handlers"""

    def __init__(self):
        super().__init__()
        """Initialize with service context"""
        from services.context import ServiceContext
        self.ctx = ServiceContext()
        self.service = self.ctx.get_deployment_service()

    def _get_available_targets(self, project_slug: str) -> list:
        """Get list of available deployment targets for a project"""
        from services.context import ServiceContext
        ctx = ServiceContext()

        project = ctx.project_repo.get_by_slug(project_slug)
        if not project:
            return []

        # Query environment variables to find target prefixes
        rows = ctx.base_repo.query_all("""
            SELECT DISTINCT
                CASE
                    WHEN var_name LIKE '%:%'
                    THEN substr(var_name, 1, instr(var_name, ':') - 1)
                    ELSE NULL
                END as target
            FROM environment_variables
            WHERE scope_type = 'project' AND scope_id = ?
              AND var_name LIKE '%:%'
        """, (project['id'],))

        targets = [row['target'] for row in rows if row['target']]
        return sorted(set(targets))  # Return unique sorted list

    def _deploy_via_ast(self, project_slug: str, ast_target: dict, dry_run: bool) -> int:
        """Deploy the AST-emitted config for a host via the ast pipeline.

        Called from deploy() when a target's provider is 'ast'. Wraps
        AstBuildService.build (with --nix-build) → promote → deploy,
        and records the outcome in deployment_history so the unified
        `templedb deploy history` view sees ast deploys too.
        """
        import socket
        import time
        from services.ast_build_service import AstBuildService

        host_name = ast_target['target_name']
        project = db_utils.query_one(
            "SELECT id FROM projects WHERE slug = ?", (project_slug,)
        )
        started = time.time()

        # Insert an in_progress row up front so failures show up in history.
        db_utils.execute(
            """INSERT INTO deployment_history
               (project_id, target_name, deployment_type, status, deployment_method)
               VALUES (?, ?, 'deploy', 'in_progress', 'ast')""",
            (project['id'], host_name),
        )
        row = db_utils.query_one("SELECT last_insert_rowid() as id")
        deployment_id = row['id']

        def _finish(status: str, msg: str = None, commit_hash: str = None) -> int:
            duration_ms = int((time.time() - started) * 1000)
            db_utils.execute(
                """UPDATE deployment_history
                     SET status = ?, completed_at = datetime('now'),
                         duration_ms = ?, commit_hash = ?, error_message = ?
                   WHERE id = ?""",
                (status, duration_ms, commit_hash, msg, deployment_id),
            )
            return 0 if status == 'success' else 1

        try:
            svc = AstBuildService()
            print(f"AST deploy: {project_slug} → {host_name}")

            # Stage 1: build + nix-build verify
            print(f"  building & verifying...")
            result = svc.build(host_name=host_name, run_nix_build=True,
                               copy_support_files=True)
            build_hash = result['output_hash']
            print(f"  hash: {build_hash[:12]}  nix build: "
                  f"{'OK' if result.get('nix_buildable') == 1 else 'FAILED'}")
            if result.get('nix_buildable') != 1:
                err = (result.get('nix_build_error') or 'unknown').splitlines()[-1]
                return _finish('failed', f"nix-build failed: {err}",
                               commit_hash=build_hash[:16])

            if dry_run:
                print(f"  (dry-run) would promote {build_hash[:12]} and "
                      f"nixos-rebuild switch --host {host_name}")
                return _finish('success', 'dry-run', commit_hash=build_hash[:16])

            # Stage 2: promote — write emitted .nix files into system_config checkout
            print(f"  promoting into system_config checkout...")
            svc.promote(build_hash[:12], host_name=host_name,
                        require_buildable=True)

            # Stage 3: activate (only if we are on the target host)
            local_host = socket.gethostname()
            if host_name != local_host:
                print(f"  ✓ promoted (not activating: local={local_host} "
                      f"!= target={host_name}; run nixos-rebuild on the "
                      f"target machine to activate)")
                return _finish('success', 'promoted-no-activation',
                               commit_hash=build_hash[:16])

            print(f"  running nixos-rebuild switch...")
            from services.system_service import SystemService, SystemServiceError
            from pathlib import Path
            sysvc = SystemService()
            checkout_path = Path.home() / ".config" / "templedb" / "checkouts" / "system_config"
            try:
                rebuild = sysvc.switch_system(project_slug='system_config',
                                              checkout_path=checkout_path)
            except SystemServiceError as e:
                return _finish('failed', f"nixos-rebuild switch: {e}",
                               commit_hash=build_hash[:16])

            if isinstance(rebuild, dict) and rebuild.get('success'):
                print(f"  ✓ activated")
                return _finish('success', 'switched', commit_hash=build_hash[:16])
            return _finish('failed', f"nixos-rebuild returned: {rebuild}",
                           commit_hash=build_hash[:16])

        except Exception as e:
            print(f"  ✗ {e}", file=sys.stderr)
            return _finish('failed', str(e))

    def deploy(self, args) -> int:
        """Deploy project from TempleDB"""
        from error_handler import ResourceNotFoundError, DeploymentError
        import os

        # Check if slug was provided
        if not args.slug:
            print("❌ Error: Project slug is required", file=sys.stderr)
            print("\nUsage: ./templedb deploy run <project> [options]", file=sys.stderr)
            print("       ./templedb deploy run --help  # Show options", file=sys.stderr)
            return 1

        try:
            project_slug = args.slug

            # Multi-target deploy
            all_targets = getattr(args, 'all_targets', False)
            targets_csv = getattr(args, 'targets', None)
            if all_targets or targets_csv:
                from services.deployment_pipeline import DeploymentPipelineService
                pipeline = DeploymentPipelineService()
                target_list = targets_csv.split(',') if targets_csv else None
                dry_run = getattr(args, 'dry_run', False)
                results = pipeline.deploy_multi(project_slug, targets=target_list, dry_run=dry_run)
                success_count = sum(1 for r in results if r['success'])
                fail_count = len(results) - success_count
                print(f"\nMulti-target deploy: {success_count} succeeded, {fail_count} failed")
                for r in results:
                    status = "OK" if r['success'] else "FAILED"
                    print(f"  {r['target']}: {status} — {r.get('message', '')}")
                return 0 if fail_count == 0 else 1

            # Check if target was explicitly provided
            target_provided = hasattr(args, 'target') and args.target

            if not target_provided:
                # Get available targets
                available_targets = self._get_available_targets(project_slug)

                if len(available_targets) > 1:
                    # Multiple targets available - show list and exit
                    print(f"📋 Available deployment targets for {project_slug}:\n")
                    for i, t in enumerate(available_targets, 1):
                        print(f"  {i}. {t}")
                    print(f"\n💡 Please specify a target:")
                    print(f"   ./templedb deploy run {project_slug} --target <target>\n")
                    print(f"Example:")
                    print(f"   ./templedb deploy run {project_slug} --target {available_targets[0]}")
                    return 0
                elif len(available_targets) == 1:
                    # Only one target - use it automatically
                    target = available_targets[0]
                    print(f"ℹ️  Auto-selected target: {target} (only available target)\n")
                else:
                    # No targets configured - default to production
                    target = 'production'
                    print(f"⚠️  No deployment targets configured - using default: production\n")
            else:
                target = args.target

            dry_run = args.dry_run if hasattr(args, 'dry_run') and args.dry_run else False
            skip_validation = hasattr(args, 'skip_validation') and args.skip_validation
            mutable = hasattr(args, 'mutable') and args.mutable
            no_fhs = hasattr(args, 'no_fhs') and args.no_fhs
            no_script = hasattr(args, 'no_script') and args.no_script

            # AST provider: dispatch to the AST-build/promote/deploy pipeline
            # instead of the app-deploy path. This makes system_config a
            # first-class deploy project so `templedb deploy run system_config
            # --target zMothership2` is equivalent to the older
            # `templedb ast deploy <hash> --host zMothership2` invocation.
            # Recorded in deployment_history so the unified audit works.
            ast_target = db_utils.query_one(
                """SELECT dt.id, dt.target_name, dt.host, dt.provider
                     FROM deployment_targets dt
                     JOIN projects p ON p.id = dt.project_id
                    WHERE p.slug = ? AND dt.target_name = ? AND dt.provider = 'ast'""",
                (project_slug, target),
            )
            if ast_target:
                return self._deploy_via_ast(project_slug, ast_target, dry_run)

            # Check for registered deployment script (skip if --no-script flag)
            deploy_script = None
            if not no_script:
                deploy_script = db_utils.query_one(
                    "SELECT * FROM deployment_scripts WHERE project_slug = ? AND enabled = 1",
                    (project_slug,)
                )

            if deploy_script:
                script_path = deploy_script['script_path']

                # Verify script exists
                if not os.path.exists(script_path):
                    print(f"⚠️  Warning: Registered deployment script not found: {script_path}")
                    print(f"   Falling back to standard deployment...")
                else:
                    # Use custom deployment script
                    print(f"📜 Using deployment script: {os.path.basename(script_path)}")
                    if deploy_script['description']:
                        print(f"   {deploy_script['description']}")
                    print()

                    # Build command arguments
                    cmd = [script_path]
                    if dry_run:
                        cmd.append('--dry-run')
                    # Pass target to deployment script
                    cmd.extend(['--target', target])
                    # Pass --only if specified
                    only = getattr(args, 'only', None)
                    if only:
                        cmd.extend(['--only', only])

                    # Wrap in nix develop if project has flake.nix
                    script_dir = os.path.dirname(script_path)
                    flake_path = os.path.join(script_dir, 'flake.nix')
                    if os.path.exists(flake_path) and shutil.which('nix'):
                        cmd = ['nix', 'develop', script_dir, '--command'] + cmd

                    # Run the deployment script and track it
                    import time
                    deploy_start_time = time.time()

                    try:
                        result = subprocess.run(cmd, check=False)
                        deploy_duration = time.time() - deploy_start_time

                        # Record deployment (if not dry run)
                        if not dry_run:
                            try:
                                from services.deployment_tracking_service import DeploymentTrackingService
                                tracking_service = DeploymentTrackingService()

                                # Get project ID
                                project = self.ctx.project_repo.get_by_slug(project_slug)
                                if project:
                                    deployment_id = tracking_service.start_deployment(
                                        project_id=project['id'],
                                        target=target,
                                        commit_hash=tracking_service.default_branch_head(project['id']),
                                        started_at=_iso(deploy_start_time),
                                    )

                                    tracking_service.complete_deployment(
                                        deployment_id=deployment_id,
                                        success=(result.returncode == 0),
                                        exit_code=result.returncode,
                                        duration_seconds=deploy_duration,
                                        notes=None if result.returncode == 0 else "Deployment script failed"
                                    )
                                    if result.returncode == 0:
                                        _verify_live(tracking_service, project, target, deployment_id)
                            except Exception as e:
                                # Don't fail deployment if tracking fails
                                logger.warning(f"Failed to record deployment: {e}")

                        return result.returncode
                    except Exception as e:
                        print(f"❌ Deployment script execution failed: {e}")
                        print(f"   Falling back to standard deployment...")
                        # Continue with standard deployment on error

            # Show warnings for non-default modes
            if mutable:
                print("⚠️  MUTABLE MODE: Files can be edited directly")
                print("   Note: Deployment will not be isolated or reproducible")
                print()

            if no_fhs:
                print("⚠️  WARNING: FHS isolation disabled (--no-fhs)")
                print("   This uses system packages and may not be reproducible")
                print("   Remove --no-fhs to use FHS (recommended)")
                print()

            print(f"🚀 Deploying {project_slug} to {target}...")

            if dry_run:
                print("📋 DRY RUN - No actual deployment will occur\n")

            # Use service for deployment
            import time
            deploy_start_time = time.time()

            deploy_commit = getattr(args, 'commit', None)
            deploy_branch = getattr(args, 'deploy_branch', None)

            result = self.service.deploy(
                project_slug=project_slug,
                target=target,
                dry_run=dry_run,
                skip_validation=skip_validation,
                mutable=mutable or no_fhs,  # Both disable FHS
                use_full_fhs=not no_fhs if not mutable else False,
                commit_hash=deploy_commit,
                branch_name=deploy_branch,
            )

            deploy_duration = time.time() - deploy_start_time

            # Record deployment (if not dry run)
            if not dry_run:
                try:
                    from services.deployment_tracking_service import DeploymentTrackingService
                    tracking_service = DeploymentTrackingService()

                    # Get project ID
                    project = self.ctx.project_repo.get_by_slug(project_slug)
                    if project:
                        deployment_id = tracking_service.start_deployment(
                            project_id=project['id'],
                            target=target,
                            work_dir=result.work_dir,
                            commit_hash=tracking_service.default_branch_head(project['id']),
                            started_at=_iso(deploy_start_time),
                        )

                        tracking_service.complete_deployment(
                            deployment_id=deployment_id,
                            success=result.success,
                            exit_code=result.exit_code,
                            duration_seconds=deploy_duration,
                            notes=result.message if not result.success else None
                        )
                        if result.success:
                            _verify_live(tracking_service, project, target, deployment_id)
                except Exception as e:
                    # Don't fail deployment if tracking fails
                    logger.warning(f"Failed to record deployment: {e}")

            # Present results
            if result.success:
                if result.message and 'No deployment configuration' in result.message:
                    # No deployment method configured
                    print("⚠️  No deployment configuration or deploy.sh found")
                    print("\n📝 To enable automated deployment:")
                    print(f"   Option 1 - Use deployment config (recommended):")
                    print(f"      ./templedb deploy config {project_slug} --init")
                    print(f"   Option 2 - Use deploy.sh script:")
                    print(f"      1. Create a deploy.sh script in {project_slug}")
                    print(f"      2. Re-import: ./templedb project sync {project_slug}")

                    if not dry_run:
                        print(f"\n💡 Deployment files available at: {result.work_dir}")
                        print("   You can manually deploy from this location")
                else:
                    print(f"\n✅ Deployment complete!")
                    if dry_run:
                        print("✓ Dry run complete - no actual deployment performed")

                    # Show FHS info if available
                    from config import DEPLOYMENT_USE_FHS, DEPLOYMENT_FHS_DIR
                    if DEPLOYMENT_USE_FHS:
                        fhs_nix = DEPLOYMENT_FHS_DIR / project_slug / "fhs-env.nix"
                        if fhs_nix.exists():
                            print(f"\n🔧 FHS environment available")
                            print(f"   Enter shell:  ./templedb deploy shell {project_slug}")
                            print(f"   Run command:  ./templedb deploy exec {project_slug} '<command>'")
                        else:
                            print(f"\n📁 Deployed to: {result.work_dir}")
                            print(f"   💡 Deploy with --use-fhs for FHS environment")
                    else:
                        print(f"\n📁 Deployed to: {result.work_dir}")

                return 0
            else:
                logger.error(f"Deployment failed: {result.message}")
                return result.exit_code

        except ResourceNotFoundError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"💡 {e.solution}")
            return 1

        except DeploymentError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"💡 {e.solution}")
            return 1

        except Exception as e:
            logger.error(f"Deployment failed: {e}")
            logger.debug("Full error details:", exc_info=True)
            return 1

    def status(self, args) -> int:
        """Show deployment status for project"""
        from error_handler import ResourceNotFoundError

        try:
            project_slug = args.slug

            print(f"\n📊 Deployment Status: {project_slug}\n")

            # Get status from service
            status = self.service.get_deployment_status(project_slug)

            # Display targets
            if status['targets']:
                print("🎯 Deployment Targets:")
                for target in status['targets']:
                    print(f"   • {target['target_name']} ({target['target_type']})")
                    print(f"     Provider: {target['provider'] or 'unknown'}")
                    if target['host']:
                        print(f"     Host: {target['host']}")
                print()
            else:
                print("⚠️  No deployment targets configured")
                print("   Use: ./templedb deploy targets add <project> <target_name> ...\n")

            # Display deployment scripts
            if status['deploy_scripts']:
                print("📜 Deployment Scripts:")
                for file_path in status['deploy_scripts']:
                    print(f"   • {file_path}")
                print()
            else:
                print("⚠️  No deployment scripts found\n")

            # Display migration count
            print(f"🗄️  Database Migrations: {status['migration_count']}")

            # Additional file counts (kept in command for now)
            result = self.query_one("""
                SELECT COUNT(*) as count
                FROM files_with_types_view
                WHERE project_slug = ? AND file_path LIKE '%/functions/%index.ts'
            """, (project_slug,))

            function_count = result['count'] if result else 0
            print(f"⚡ Edge Functions: {function_count}")

            result = self.query_one("""
                SELECT COUNT(*) as count
                FROM files_with_types_view
                WHERE project_slug = ? AND file_path LIKE '%.service'
            """, (project_slug,))

            service_count = result['count'] if result else 0
            print(f"🔧 Services: {service_count}")

            print()
            return 0

        except ResourceNotFoundError as e:
            logger.error(f"{e}")
            if e.solution:
                logger.info(f"💡 {e.solution}")
            return 1

        except Exception as e:
            print(f"✗ Failed to get deployment status: {e}", file=sys.stderr)
            return 1

    def init(self, args) -> int:
        """Initialize deployment configuration for a project"""
        try:
            from deployment_config import create_default_config

            project_slug = args.slug
            project = self.get_project_or_exit(project_slug)

            print(f"\n🏗️  Initializing deployment configuration for {project_slug}...\n")

            # Check if config already exists
            config_manager = DeploymentConfigManager(db_utils)
            existing_config = config_manager.get_config(project['id'])

            if existing_config.groups:
                print(f"⚠️  Deployment configuration already exists")
                print(f"\n💡 To view: ./templedb deploy config {project_slug} --show")
                print(f"💡 To edit: Edit in database or create new config\n")
                return 0

            # Create default config
            default_config = create_default_config()

            # Customize based on project
            print("📋 Creating default deployment configuration...")
            print("\n   Default groups:")
            for group in default_config.groups:
                print(f"      {group.order}. {group.name}")

            # Save config
            config_manager.set_config(project['id'], default_config)

            print(f"\n✅ Deployment configuration initialized!")
            print(f"\n📝 Next steps:")
            print(f"   1. Review config: ./templedb deploy config {project_slug} --show")
            print(f"   2. Set environment variables: ./templedb env set {project_slug} VAR_NAME value")
            print(f"   3. Deploy: ./templedb deploy run {project_slug} --target production --dry-run")

            return 0

        except Exception as e:
            print(f"✗ Failed to initialize deployment config: {e}", file=sys.stderr)
            import traceback
            traceback.print_exc()
            return 1

    def config_command(self, args) -> int:
        """Manage deployment configuration.

        `--init` is the former `deploy init`: scaffold a default config
        when the project has none. Delegated rather than inlined so the
        creation logic stays in one place.
        """
        try:
            if getattr(args, 'init', False):
                return self.init(args)

            project_slug = args.slug
            project = self.get_project_or_exit(project_slug)

            config_manager = DeploymentConfigManager(db_utils)
            config = config_manager.get_config(project['id'])

            if hasattr(args, 'show') and args.show:
                # Show configuration
                if not config.groups:
                    print(f"\n⚠️  No deployment configuration found for {project_slug}")
                    print(f"\n💡 Initialize with: ./templedb deploy config {project_slug} --init\n")
                    return 0

                print(f"\n📋 Deployment Configuration: {project_slug}\n")
                print(config.to_json())
                print()

                return 0

            elif hasattr(args, 'validate') and args.validate:
                # Validate configuration
                if not config.groups:
                    print(f"✗ No deployment configuration found", file=sys.stderr)
                    return 1

                errors = config.validate()
                if errors:
                    print(f"✗ Configuration validation failed:\n")
                    for error in errors:
                        print(f"   • {error}")
                    return 1
                else:
                    print(f"✅ Configuration is valid")
                    return 0

            else:
                print(f"Usage: ./templedb deploy config <project> [--show | --validate]")
                return 1

        except Exception as e:
            print(f"✗ Failed to manage deployment config: {e}", file=sys.stderr)
            return 1

    # `target` (singular) removed 2026-10-27. The `deploy targets`
    # group covers it; its one unique capability, writing
    # deployment_targets.connection_string, moved to
    # `deploy targets update --connection` first.

    # history, stats, health_check, rollback, list_deployed, get_deployed_path,
    # shell, exec_command, _format_time_ago, nixos_install
    # are provided by DeployOpsMixin (see deploy_ops.py)


def register(cli):
    """Register deployment commands with CLI"""
    deploy_handler = DeployCommands()

    # Create deploy command group
    deploy_parser = cli.register_command('deploy', None, help_text='Deploy project from TempleDB')
    subparsers = deploy_parser.add_subparsers(dest='deploy_subcommand', required=True)

    # Import deployment backend modules and consolidated subcommands
    from cli.commands import deploy_nix, fleet as fleet_module, deploy_script, deploy_appstore
    from cli.commands import target as target_module, migration as migration_module

    # deploy run command
    run_parser = subparsers.add_parser('run', help='Deploy project (uses FHS isolation by default)')
    run_parser.add_argument('slug', nargs='?', help='Project slug')
    run_parser.add_argument('--target', default=None, help='Deployment target (shows available targets if not specified)')
    run_parser.add_argument('--dry-run', action='store_true', help='Show what would be deployed without deploying')
    run_parser.add_argument('--skip-validation', action='store_true', help='Skip environment variable validation')
    run_parser.add_argument('--mutable', action='store_true',
                           help='Mutable mode: allow direct file editing (disables FHS isolation)')
    run_parser.add_argument('--no-fhs', action='store_true',
                           help='Disable FHS isolation completely (not recommended, uses system packages)')
    run_parser.add_argument('--no-script', action='store_true',
                           help='Skip custom deployment script and use standard deployment')
    run_parser.add_argument('--only', choices=['frontend', 'functions', 'migrations', 'secrets'],
                           help='Deploy only a specific component (passed through to the deploy script)')
    run_parser.add_argument('--commit', help='Deploy from a specific VCS commit hash')
    run_parser.add_argument('--branch', dest='deploy_branch',
                           help='Deploy from the head of a specific branch')
    run_parser.add_argument('--all-targets', action='store_true',
                           help='Deploy to all configured targets for this project')
    run_parser.add_argument('--targets', help='Comma-separated list of targets to deploy to')
    cli.commands['deploy.run'] = deploy_handler.deploy

    # deploy status command
    status_parser = subparsers.add_parser('status', help='Show deployment status')
    status_parser.add_argument('slug', help='Project slug')
    cli.commands['deploy.status'] = deploy_handler.status

    # deploy config command
    #
    # `--init` absorbed `deploy init` (2026-10-27). Both took nothing but
    # a slug and both act on one object -- the project's deployment
    # config -- so creating it is a third verb beside showing and
    # validating it, not a separate command.
    config_parser = subparsers.add_parser('config', help='Manage deployment configuration')
    config_parser.add_argument('slug', help='Project slug')
    config_parser.add_argument('--show', action='store_true', help='Show configuration')
    config_parser.add_argument('--validate', action='store_true', help='Validate configuration')
    config_parser.add_argument('--init', action='store_true',
                               help='Create a default configuration if the '
                                    'project has none (was: deploy init)')
    cli.commands['deploy.config'] = deploy_handler.config_command

    # `deploy target` (singular) removed 2026-10-27 in favour of the
    # `deploy targets` group, which already had add/list/show/update/
    # remove. The singular form offered only --show and --set-connection,
    # and the latter was the sole writer of
    # deployment_targets.connection_string -- so it moved to
    # `deploy targets update --connection` before this went, rather than
    # being dropped with it.

    # deploy changes command (was `graph changes` until 2026-10-29)
    changes_parser = subparsers.add_parser(
        'changes', help='What source changed since the last successful deploy')
    changes_parser.add_argument('project', nargs='?',
                                help='Project slug (omit for top candidates)')
    changes_parser.add_argument('--json', action='store_true')
    cli.commands['deploy.changes'] = deploy_handler.changes

    # deploy history command
    history_parser = subparsers.add_parser('history', help='Show deployment history with timestamps and health checks')
    history_parser.add_argument('slug', help='Project slug')
    history_parser.add_argument('--target', help='Filter by target')
    history_parser.add_argument('--limit', '-n', type=int, default=10, help='Number of deployments to show (default: 10)')
    history_parser.add_argument('--compact', action='store_true',
                                help='One line per deploy (was `deploy project-history`)')
    cli.commands['deploy.history'] = deploy_handler.history

    # deploy stats command
    stats_parser = subparsers.add_parser('stats', help='Show deployment statistics')
    stats_parser.add_argument('slug', help='Project slug')
    cli.commands['deploy.stats'] = deploy_handler.stats

    # deploy health-check command
    #
    # The exit codes are in the help text because they are the contract a
    # timer branches on, and `admin schema` is how the CLI surface gets
    # read. 10/11/12 rather than 2/3/4 because systemd labels low codes
    # from its LSB table — see classify_verify_result in deploy_ops.py.
    health_parser = subparsers.add_parser(
        'health-check',
        help='Run health checks on deployed project. Exits 0 current, '
             '10 drift (answering, older commit — routine between manual '
             'deploys), 11 unreachable (no answer; site down or local DNS), '
             '12 degraded (answered unusably — not drift), 1 the check '
             'could not be run.')
    health_parser.add_argument('slug', help='Project slug')
    health_parser.add_argument('--target', default='production', help='Deployment target (default: production)')
    cli.commands['deploy.health-check'] = deploy_handler.health_check

    # deploy schedule command — the timer that runs health-check unattended.
    # Same shape as `templedb ai agent schedule`, including the action
    # positional, so there is one convention for a templedb-owned timer.
    schedule_parser = subparsers.add_parser(
        'schedule',
        help='Manage the systemd user timer that health-checks a deployment')
    schedule_parser.add_argument('slug', help='Project slug')
    schedule_parser.add_argument(
        'action', choices=['install', 'uninstall', 'status'])
    schedule_parser.add_argument(
        '--target', default='production',
        help='Deployment target to check (default: production)')
    schedule_parser.add_argument(
        '--interval', default='hourly',
        help='systemd OnCalendar spec (default: hourly). One HTTP request per '
             'firing, so this can be frequent without costing anything.')
    schedule_parser.add_argument(
        '--dev-src',
        help='Point the unit at a templedb src tree via TEMPLEDB_DEV_MODE, for '
             'running DB-current code before a rebuild')
    cli.commands['deploy.schedule'] = deploy_handler.schedule

    # deploy rollback command
    rollback_parser = subparsers.add_parser('rollback', help='Rollback to previous deployment')
    rollback_parser.add_argument('slug', help='Project slug')
    rollback_parser.add_argument('--target', default='production', help='Deployment target (default: production)')
    rollback_parser.add_argument('--to-id', type=int, help='Deployment ID to rollback to (default: previous successful)')
    rollback_parser.add_argument('--to-release', metavar='ID',
                                 help="Release to go back to, for an app with releases (see 'deploy releases')")
    rollback_parser.add_argument('--reason', help='Reason for rollback')
    rollback_parser.add_argument('--yes', action='store_true', help='Skip confirmation prompt')
    cli.commands['deploy.rollback'] = deploy_handler.rollback

    # deploy list command
    list_parser = subparsers.add_parser('list', help='List all deployed projects')
    cli.commands['deploy.list'] = deploy_handler.list_deployed

    # deploy path command
    path_parser = subparsers.add_parser('path', help='Get path to deployed project (use with: cd $(tdb deploy path <project>))')
    path_parser.add_argument('slug', help='Project slug')
    cli.commands['deploy.path'] = deploy_handler.get_deployed_path

    # deploy nixos-install command
    nixos_install_parser = subparsers.add_parser('nixos-install', help='Install project as NixOS/home-manager package')
    nixos_install_parser.add_argument('slug', help='Project slug (must have flake.nix)')
    nixos_install_parser.add_argument('--system-config', default='system_config', help='System config project slug (default: system_config)')
    nixos_install_parser.add_argument('--dry-run', action='store_true', help='Show what would be done without making changes')
    nixos_install_parser.add_argument('--quiet', '-q', action='store_true', help='Hide nix store paths and copying lines from output')
    cli.commands['deploy.nixos-install'] = deploy_handler.nixos_install

    # deploy bootstrap command
    bootstrap_parser = subparsers.add_parser('bootstrap', help='Bootstrap NixOS on this machine from TempleDB database')
    bootstrap_parser.add_argument('--hostname', default=None, help='Hostname for flake target (default: current hostname)')
    bootstrap_parser.add_argument('--system-config', default='system_config', help='System config project slug (default: system_config)')
    bootstrap_parser.add_argument('--quiet', '-q', action='store_true', help='Hide nix store paths from output')
    bootstrap_parser.add_argument('--dry-run', action='store_true', help='Show what would be done without making changes')
    cli.commands['deploy.bootstrap'] = deploy_handler.bootstrap

    # deploy hardware-config command
    hw_config_parser = subparsers.add_parser('hardware-config', help='Generate and save hardware config for this machine')
    hw_config_parser.add_argument('--hostname', default=None, help='Hostname (default: current hostname)')
    hw_config_parser.add_argument('--system-config', default='system_config', help='System config project slug (default: system_config)')
    hw_config_parser.add_argument('--dry-run', action='store_true', help='Show what would be done without making changes')
    cli.commands['deploy.hardware-config'] = deploy_handler.hardware_config

    # deploy shell command
    shell_parser = subparsers.add_parser('shell', help='Enter interactive shell in deployment environment (FHS if available)')
    shell_parser.add_argument('slug', help='Project slug')
    cli.commands['deploy.shell'] = deploy_handler.shell

    # deploy exec command
    exec_parser = subparsers.add_parser('exec', help='Execute command in deployment environment')
    exec_parser.add_argument('slug', nargs='?', help='Project slug')
    exec_parser.add_argument('exec_command', nargs='?', metavar='command', help='Command to execute (quote if multiple words)')
    cli.commands['deploy.exec'] = deploy_handler.exec_command

    # === Nested deployment backend commands ===

    # deploy nix - Nix closures backend (from deploy-nix)
    deploy_nix.register_under_deploy(subparsers, cli)

    # deploy project - App deployment (Cloudflare Workers, Vercel, etc.)
    from cli.commands import deploy_project
    deploy_project.register_under_deploy(subparsers, cli)

    # deploy fleet - Multi-machine NixOS deployment with magic rollback
    fleet_module.register_under_deploy(subparsers, cli)

    # deploy hooks - Custom deployment hooks (renamed from plugin/script)
    deploy_script.register_under_deploy(subparsers, cli)

    # deploy appstore - App store and package manager deployment
    deploy_appstore.register_under_deploy(subparsers, cli)


    # Consolidated: targets and migration management under deploy
    target_module.register_subcommands(subparsers, cli, prefix='deploy')
    migration_module.register_subcommands(subparsers, cli, prefix='deploy')

    # === Pipeline automation commands ===
    from cli.commands.deploy_pipeline import register_pipeline_commands
    register_pipeline_commands(subparsers, cli)
