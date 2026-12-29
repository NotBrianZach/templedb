#!/usr/bin/env python3
"""
Deployment operational commands: changes, history, stats, health checks,
rollback, list, path, shell, exec, nixos-install.

Split from deploy.py to reduce file size. These are mixed into DeployCommands
via inheritance.
"""
import sys
import json
import subprocess
import re
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from logger import get_logger

logger = get_logger(__name__)


# ----------------------------------------------------------------------
# `deploy health-check` exit codes.
#
# The command folded every failure into `return 0 if all_passed else 1`,
# and its two checks are not remotely alike. Production serving an older
# commit means somebody committed and nobody has deployed yet — routine,
# and `scripts/verify-live-sha.sh` says so in its own comments: "deploys
# here are manual, so drift between releases is the normal state rather
# than a fault". Production not answering at all means nobody can reach
# the site, or this laptop cannot resolve it. One of those needs waking
# somebody up.
#
# Both exited 1, so `systemctl --user status templedb-deploy-verify-bza`
# reported the same `status=1/FAILURE` either way and the only way to
# learn which happened was to open the journal. The unit fired three
# times on 2026-11-22 and failed all three with three different
# meanings; the 2026-11-23 07:03 firing was a NameResolutionError that
# cleared on its own. Red is the resting state of this unit — 87 bza
# commits against 21 production deploys since 2026-11-16 — which is how
# a signal gets ignored before the one failure that matters.
#
# Drift stays red deliberately. The unit's own description is "is bza
# (production) still serving the graph head", so drift being a failure is
# the author's intent; making the two distinguishable is not a change to
# that.
#
# Why 10/11/12 rather than 2/3/4, which is what the rest of the CLI
# would suggest:
#
#   - The consumer is systemd, which labels low exit codes from its LSB
#     table. Verified on this host with `systemd-run --user`: exit 2
#     prints `status=2/INVALIDARGUMENT` and exit 3 prints
#     `status=3/NOTIMPLEMENTED`, both actively false here, while 10 and
#     11 print `status=10/n/a`. A code is a worse signal than no code if
#     the place it is read mislabels it.
#   - 1 through 4 are spoken for CLI-wide — see
#     templedb-rust/crates/templedb-db/src/exit.rs, which documents 1
#     bad input, 2 not found, 3 a valid negative answer, 4 stale base.
#     Giving 2 or 3 a second meaning here would collide with that.
#
# A bare number needs a key, so the generated unit file carries one: see
# `_verify_schedule_install`.
VERIFY_OK = 0
VERIFY_DRIFT = 10
VERIFY_UNREACHABLE = 11
VERIFY_DEGRADED = 12


def classify_verify_result(http_result, version_result) -> int:
    """Fold two health check results into one exit code.

    Takes `HealthCheckResult`s, either of which may be None when the
    check was not attempted — no `access_url` to probe, or a project
    with no commits to compare against. Pure so that the classification
    can be tested without a network, a database or systemd, which is the
    only way to exercise the unreachable branch on a host whose DNS
    works.

    Precedence is unreachable, then degraded, then drift, and that order
    is load-bearing. A 503 from `/` alongside a stale sha is not drift:
    the site answered and answered wrong, so the urgent condition has to
    win over the routine one it happens to co-occur with.

    `status_code` is the discriminator for reachability rather than the
    error text, because both runners in DeploymentTrackingService set it
    exactly when an HTTP response came back and leave it None on timeout
    or connection error. Parsing error_message would work today and
    break the next time urllib3 rewords an exception.

    `details` is the discriminator for drift for the same reason: the
    version runner fills it with the live and expected shas only in the
    branch where it actually read a live value. A `/api/version` that
    answers 200 with no `sha` field is a fail with no details, and
    calling that drift would report "nobody deployed" about an endpoint
    that is broken — the same category error this function exists to
    stop.
    """
    results = [r for r in (http_result, version_result) if r is not None]

    # 'skip' is not failure — a host with no `requests` cannot make the
    # probe, and reporting that as a drifted deployment would make the
    # exit code useless to the timer this command is meant for.
    failed = [r for r in results if r.status in ('fail', 'timeout')]
    if not failed:
        return VERIFY_OK

    if any(r.status_code is None for r in failed):
        return VERIFY_UNREACHABLE

    drifted = (version_result is not None
               and version_result.status == 'fail'
               and version_result.details is not None)
    if drifted and len(failed) == 1 and failed[0] is version_result:
        return VERIFY_DRIFT

    return VERIFY_DEGRADED


class DeployOpsMixin:
    """Mixin providing operational deploy commands. Mixed into DeployCommands."""

    def changes(self, args) -> int:
        """Show what changed since the last successful deploy.

        Was `graph changes` until 2026-10-29. It reads
        deployment_history for the last success, then vcs_commits after
        that timestamp and vcs_working_state for uncommitted files --
        no entities, no relations, no traversal, so it never used the
        graph substrate its noun advertised. "What has changed since I
        last deployed" is a deploy question.

        Not to be confused with `deploy fleet diff`, which compares
        built system closures on remote machines over SSH. This one
        never leaves the database.

        The frecency key moved with the command, orphaning 5 rows of
        `graph.changes` history in graph_query_log. Left rather than
        rewritten: the key is an opaque grouping label, and five rows
        of candidate-ranking boost is not worth a data migration.
        """
        from knowledge_graph import changes_since_deploy
        from graph_frecency import log_query, rank_candidates, print_candidates

        if not args.project:
            log_query("deploy.changes")
            cands = rank_candidates("project", "deploy.changes", limit=12)
            print_candidates(
                "deploy changes — show commits & uncommitted files since last deploy.\n"
                "  Recently updated projects:",
                cands, [("project", "name"), ("full name", "project_name")],
                "Usage: templedb deploy changes <PROJECT>")
            return 0

        log_query("deploy.changes", target_kind="project", target_key=args.project,
                  args={"project": args.project})
        results = changes_since_deploy(args.project)

        if args.json:
            print(json.dumps(results, indent=2, default=str))
            return 0

        if "error" in results:
            print(f"Error: {results['error']}")
            return 1

        print(f"\nChanges for {args.project} since last deploy")
        print(f"  Last deploy: {results['last_deploy'] or 'never'}\n")

        commits = results.get("commits_since", [])
        if commits:
            print(f"  Commits ({len(commits)}):")
            for c in commits[:10]:
                print(f"    {c['commit_hash'][:8]} {c.get('commit_message', '')[:60]} ({c['author']})")
        else:
            print("  No new commits")

        changes = results.get("uncommitted_changes", [])
        if changes:
            print(f"\n  Uncommitted ({len(changes)}):")
            for w in changes:
                staged = "+" if w.get("staged") else " "
                print(f"    {staged} [{w['state']:8s}] {w['file_path']}")

        print()
        return 0

    def history(self, args) -> int:
        """Show deployment history with timestamps and health checks.

        `--compact` is the former `deploy project-history`, which ran
        the same query against the same `deployment_history` rows and
        differed only in rendering -- one line per deploy instead of a
        six-line block. It was a strict subset otherwise (no
        `--target`), so the rendering is the only thing worth carrying
        across, and it is the better default for scanning. Compact also
        skips the per-deployment health-check lookup, which is one
        query per row.
        """
        try:
            from services.deployment_tracking_service import DeploymentTrackingService

            project_slug = args.slug
            target = args.target if hasattr(args, 'target') and args.target else None
            limit = args.limit if hasattr(args, 'limit') and args.limit else 10

            tracking_service = DeploymentTrackingService()
            deployments = tracking_service.get_deployment_history(
                project_slug=project_slug, target=target, limit=limit
            )

            if not deployments:
                print(f"\nNo deployments found for {project_slug}")
                if target:
                    print(f"(filtered by target: {target})")
                return 0

            if getattr(args, 'compact', False):
                print(f"\nDeploy history for {project_slug} (last {len(deployments)}):\n")
                for d in deployments:
                    icon = {'success': '✓', 'failed': '✗'}.get(d.get('status'), '…')
                    secs = d.get('duration_seconds')
                    duration = f"{secs:.1f}s" if secs else '?'
                    ts = (d.get('deployed_at') or '?')[:16]
                    line = (f"  {icon} {ts}  {str(d.get('target') or ''):12s}  "
                            f"{duration:>8s}  {d.get('deployed_by') or ''}")
                    if d.get('notes'):
                        line += f"  ({str(d['notes'])[:50]})"
                    print(line)
                return 0

            print(f"\nDeployment History: {project_slug}")
            if target:
                print(f"   Target: {target}")
            print(f"   Showing last {len(deployments)} deployments\n")

            for deployment in deployments:
                status_icon = {
                    'success': 'OK', 'failed': 'FAIL',
                    'in_progress': '...', 'rolled_back': 'BACK'
                }.get(deployment.get('status'), '?')

                deployed_at = deployment.get('deployed_at')
                if isinstance(deployed_at, str):
                    try:
                        dt = datetime.fromisoformat(deployed_at.replace('Z', '+00:00'))
                        deployed_at = dt.strftime('%Y-%m-%d %H:%M:%S')
                    except Exception:
                        pass

                print(f"[{status_icon:>4}] #{deployment.get('id')}")
                print(f"   Target:    {deployment.get('target')}")
                print(f"   Status:    {deployment.get('status')}")
                print(f"   Deployed:  {deployed_at}")

                if deployment.get('duration_seconds'):
                    print(f"   Duration:  {deployment.get('duration_seconds'):.2f}s")
                if deployment.get('deployment_hash'):
                    print(f"   Hash:      {deployment.get('deployment_hash')[:12]}...")
                if deployment.get('deployed_by'):
                    print(f"   By:        {deployment.get('deployed_by')}")
                if deployment.get('notes'):
                    print(f"   Notes:     {deployment.get('notes')}")

                health_checks = tracking_service.get_health_checks(deployment.get('id'))
                if health_checks:
                    print(f"   Health Checks:")
                    for check in health_checks:
                        check_icon = {'pass': 'OK', 'fail': 'FAIL', 'skip': 'SKIP', 'timeout': 'TIMEOUT'
                                      }.get(check.get('status'), '?')
                        print(f"      [{check_icon}] {check.get('check_name')}: {check.get('status')}")
                        if check.get('response_time_ms'):
                            print(f"         ({check.get('response_time_ms')}ms)")
                print()

            return 0
        except Exception as e:
            logger.error(f"Failed to get deployment history: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    def stats(self, args) -> int:
        """Show deployment statistics"""
        try:
            from services.deployment_tracking_service import DeploymentTrackingService

            project_slug = args.slug
            tracking_service = DeploymentTrackingService()
            stats = tracking_service.get_deployment_stats(project_slug)

            if not stats:
                print(f"\nNo deployment statistics for {project_slug}")
                return 0

            print(f"\nDeployment Statistics: {project_slug}\n")
            print(f"  Total Deployments:    {stats.get('total', 0)}")
            print(f"  Successful:           {stats.get('successful', 0)}")
            print(f"  Failed:               {stats.get('failed', 0)}")

            if stats.get('total', 0) > 0:
                success_rate = (stats.get('successful', 0) / stats['total']) * 100
                print(f"  Success Rate:         {success_rate:.1f}%")

            if stats.get('avg_duration'):
                print(f"  Avg Duration:         {stats['avg_duration']:.2f}s")
            if stats.get('last_deployment'):
                print(f"  Last Deployment:      {stats['last_deployment']}")
            if stats.get('last_success'):
                print(f"  Last Success:         {stats['last_success']}")

            # Per-target breakdown
            if stats.get('by_target'):
                print(f"\n  By Target:")
                for target_name, target_stats in stats['by_target'].items():
                    print(f"    {target_name}: {target_stats.get('total', 0)} deployments "
                          f"({target_stats.get('successful', 0)} successful)")
            print()
            return 0
        except Exception as e:
            logger.error(f"Failed to get deployment stats: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    def health_check(self, args) -> int:
        """Run health checks on deployed project"""
        try:
            from services.deployment_tracking_service import DeploymentTrackingService
            import time

            project_slug = args.slug
            target = args.target if hasattr(args, 'target') and args.target else 'production'

            tracking_service = DeploymentTrackingService()

            # Get latest deployment
            deployments = tracking_service.get_deployment_history(
                project_slug=project_slug, target=target, limit=1
            )

            if not deployments:
                print(f"\nNo deployments found for {project_slug} (target: {target})")
                print(f"  Deploy first: templedb deploy run {project_slug} --target {target}")
                return 1

            deployment = deployments[0]
            deployment_id = deployment['id']

            print(f"\nRunning health checks for {project_slug} (target: {target})")
            print(f"  Deployment: #{deployment_id} ({deployment.get('status')})\n")

            # Get deployment targets for health check config
            targets = self.query_all("""
                SELECT * FROM deployment_targets
                WHERE project_id = (SELECT id FROM projects WHERE slug = ?)
                AND target_name = ?
            """, (project_slug, target))

            if not targets:
                print("  No health check configuration found for this target")
                return 0

            target_config = targets[0]

            # `access_url` first, `host` only as a fallback with a scheme put
            # back on.
            #
            # This is why the command has never worked. It read `host`, which
            # for bza/production is the bare 'aireadalong.com', and handed it
            # to urllib — which answers "unknown url type: 'aireadalong.com'"
            # because a bare authority is not a URL. The column holding a
            # usable one, `access_url` = 'https://aireadalong.com', was in the
            # same row the whole time.
            url = (target_config.get('access_url') or '').strip()
            if not url:
                host = (target_config.get('host') or '').strip()
                if host:
                    url = host if '://' in host else f"https://{host}"
            if not url:
                print("  No URL configured for health checks")
                print(f"  Set with: templedb deploy targets update {project_slug} {target} --host <url>")
                return 0

            checks_run = 0

            # Is it answering?
            #
            # Through the service rather than a local urllib call, which is the
            # second reason this command did nothing: it called
            # `tracking_service.record_health_check(...)`, and the service has
            # no such method — it is `add_health_check`, taking a
            # `HealthCheckResult`. Every invocation therefore raised
            # AttributeError, the outer handler logged it, and the row was
            # never written. That is why `deployment_health_checks` held three
            # rows against 436 deployments: not an unused feature, a broken
            # one. `run_http_health_check` records its own result, so there is
            # no second call to get wrong.
            http_result = tracking_service.run_http_health_check(
                deployment_id=deployment_id,
                check_name='HTTP Response',
                url=url,
            )
            checks_run += 1
            print(f"  [{'OK' if http_result.status == 'pass' else http_result.status.upper()}] "
                  f"HTTP Response: {http_result.status_code or '-'} "
                  f"({http_result.response_time_ms or 0}ms)"
                  + (f" - {http_result.error_message}"
                     if http_result.error_message else ""))

            # Is it answering with what we deployed?
            #
            # The check this command existed to make and did not. The one
            # above says the service is up; a deploy that uploaded cleanly and
            # left the edge serving last week's bundle passes it. See
            # run_version_health_check for why that distinction is the whole
            # point.
            version_result = None
            expected = tracking_service.default_branch_head(target_config['project_id'])
            if expected:
                version_result = tracking_service.run_version_health_check(
                    deployment_id=deployment_id,
                    base_url=url,
                    expected_commit=expected,
                )
                checks_run += 1
                print(f"  [{'OK' if version_result.status == 'pass' else version_result.status.upper()}] "
                      f"live commit: {expected[:16]} expected"
                      + (f" - {version_result.error_message}"
                         if version_result.error_message else ""))

            print()
            code = classify_verify_result(http_result, version_result)

            # Say which failure this was in the output too, not only in the
            # exit code. The journal is what a human reads after systemd has
            # told them the number, and a one-line verdict there is cheaper
            # than reconstructing it from two check lines.
            if code == VERIFY_UNREACHABLE:
                print("  UNREACHABLE: production did not answer. Either the "
                      "site is down or this")
                print("  host cannot resolve it — check `getent hosts` before "
                      "escalating.")
            elif code == VERIFY_DEGRADED:
                print("  DEGRADED: production answered, but not usably. This "
                      "is not deploy drift.")
            elif code == VERIFY_DRIFT:
                print("  DRIFT: production is answering, with an older commit. "
                      "Expected between")
                print("  manual deploys; a deploy is what clears it.")
            if code != VERIFY_OK:
                print()
            return code

        except Exception as e:
            logger.error(f"Health check failed: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    # ------------------------------------------------------------------
    # deploy schedule — the timer that asks whether production is current
    # ------------------------------------------------------------------

    def schedule(self, args) -> int:
        """Manage the systemd user timer that health-checks a deployment.

        Parallel to `templedb ai agent schedule`, deliberately and down to
        the dev-mode probe: that one already taught this machine what a
        templedb-owned timer looks like, and a second set of conventions
        would just be a thing to remember.

        Why a timer at all, when `deploy run` now runs the same check: a
        check that only runs during a deploy only ever answers "did THIS
        deploy arrive". The question that went unanswered for sixteen
        commits is "is production still current" — which nothing asks
        between deploys, and which is false for days before anybody
        notices. On 2026-11-21 a deploy was also interrupted after shipping
        and before verifying, so even the during-deploy answer went
        missing. A timer is what makes the question independent of
        remembering to ask it.
        """
        action = args.action
        if action == 'install':
            return self._verify_schedule_install(args)
        if action == 'uninstall':
            return self._verify_schedule_uninstall(args)
        if action == 'status':
            return self._verify_schedule_status(args)
        print(f"error: unknown schedule action: {action}", file=sys.stderr)
        return 1

    @staticmethod
    def _verify_unit_names(slug: str):
        """Per-slug units rather than one templated unit.

        `ai agent tick` gets a single fixed-name unit because there is one
        queue. A verify timer is per project AND per target, and a systemd
        template has one service file shared by every instance — so the
        target would have to be encoded in the instance name, or be the
        same for everybody. Two short files per project is the cheaper
        honesty.
        """
        base = f"templedb-deploy-verify-{slug}"
        return f"{base}.service", f"{base}.timer"

    def _verify_schedule_install(self, args) -> int:
        import os as _os
        import shutil
        import subprocess
        from pathlib import Path

        slug = args.slug
        target = getattr(args, 'target', None) or 'production'
        interval = getattr(args, 'interval', None) or 'hourly'

        project = self.query_one(
            "SELECT id FROM projects WHERE slug = ?", (slug,))
        if not project:
            print(f"error: no such project: {slug}", file=sys.stderr)
            return 1

        # Refuse to schedule a check that can never pass. The command
        # reports "No URL configured" and exits 0 in that case, so a timer
        # over it would be green forever while answering nothing — the
        # exact decoration this is meant to replace.
        row = self.query_one(
            """SELECT access_url, host FROM deployment_targets
                WHERE project_id = ? AND target_name = ?""",
            (project['id'], target))
        if not row:
            print(f"error: {slug} has no '{target}' target", file=sys.stderr)
            return 1
        if not (row['access_url'] or row['host']):
            print(f"error: the '{target}' target has no access_url or host, "
                  f"so there is nothing to probe", file=sys.stderr)
            return 1

        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        service_name, timer_name = self._verify_unit_names(slug)

        templedb_bin = (shutil.which('templedb')
                        or '/home/zach/.nix-profile/bin/templedb')

        # Whether the INSTALLED binary can actually do this, probed with
        # dev mode stripped — the same trap `ai agent schedule` documents:
        # installing from a dev-mode shell is the normal way to reach a
        # brand-new subcommand, and a probe that inherited it would resolve
        # the caller's own workspace and report a false green.
        #
        # Unlike that one, the subcommand existing is NOT enough here.
        # `deploy health-check` has existed all along and was broken — it
        # called a method the service does not have — so a `--help` probe
        # would pass against a binary whose every firing writes no row. The
        # decisive question is whether the fix is in the package, so that
        # is what gets asked.
        probe_env = {k: v for k, v in _os.environ.items()
                     if k not in ("TEMPLEDB_DEV_MODE", "TEMPLEDB_DEV_SRC")}
        probe = subprocess.run(
            [templedb_bin, 'deploy', 'health-check', '--help'],
            capture_output=True, text=True, env=probe_env)
        supported = probe.returncode == 0
        fix_present = False
        if supported:
            try:
                pkg = Path(templedb_bin).resolve().parent.parent
                fix_present = any(
                    'run_version_health_check' in p.read_text(errors='ignore')
                    for p in pkg.rglob('deployment_tracking_service.py'))
            except Exception:
                fix_present = False

        dev_src = getattr(args, 'dev_src', None)
        env_lines = ""
        if dev_src:
            dev_path = Path(dev_src).expanduser().resolve()
            if not (dev_path / "cli").is_dir():
                print(f"error: {dev_path} does not look like a templedb "
                      f"src tree (no cli/ inside)", file=sys.stderr)
                return 1
            env_lines = (f"Environment=TEMPLEDB_DEV_MODE=1\n"
                         f"Environment=TEMPLEDB_DEV_SRC={dev_path}\n")

        service = f"""[Unit]
Description=TempleDB deploy verify — is {slug} ({target}) serving the graph head
Documentation=man:templedb(1)
# Needs the network to reach the deployment's own version endpoint.
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
{env_lines}# Exits non-zero when a check fails, which is the whole signal. The code
# says WHICH failure, because `status=1/FAILURE` on its own sent people
# to the journal to find out whether the site was down or merely behind:
#
#   10  DRIFT        — answering, with an older commit. Routine between
#                      manual deploys; a deploy clears it.
#   11  UNREACHABLE  — no answer at all. The site is down, or this host
#                      cannot resolve it. Check DNS before escalating.
#   12  DEGRADED     — answered, but not usably: a non-200, or a version
#                      endpoint with no sha in it. Not drift.
#    1  the check could not be run (no deployment, no target, crash).
#
# Codes start at 10 because systemd labels 2 and 3 from its LSB table as
# INVALIDARGUMENT and NOTIMPLEMENTED, which would both be lies here.
# 'skip' is not a failure — see classify_verify_result.
ExecStart={templedb_bin} deploy health-check {slug} --target {target}
# One HTTP request and a DB read. Anything beyond a minute is a hang.
TimeoutStartSec=120
"""

        timer = f"""[Unit]
Description=Ask hourly whether {slug} ({target}) is still serving the graph head
Documentation=man:templedb(1)

[Timer]
OnCalendar={interval}
# A missed window runs on the next boot. Drift does not heal while the
# laptop is shut, so the answer after a weekend is still worth having.
Persistent=true
# Jitter, unlike the agent tick: this one makes an outbound request to a
# third party on a round number, and every templedb-managed timer firing
# at :00 together is a thundering herd of one.
RandomizedDelaySec=5m
AccuracySec=1m

[Install]
WantedBy=timers.target
"""

        (unit_dir / service_name).write_text(service)
        (unit_dir / timer_name).write_text(timer)

        for cmd, label in (
            (['systemctl', '--user', 'daemon-reload'], 'reload'),
            (['systemctl', '--user', 'enable', '--now', timer_name],
             'enable + start'),
        ):
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"error: systemctl failed ({label}): "
                      f"{r.stderr.strip()}", file=sys.stderr)
                return 2

        print(f"✓ Installed {timer_name}")
        print(f"  units:      {unit_dir}")
        print(f"  oncalendar: {interval}")
        print(f"  checks:     {slug} ({target}) → {row['access_url'] or row['host']}")
        if dev_src:
            print(f"  dev src:    {dev_src}")
        print()
        if not supported:
            print("  WARNING: the installed binary at")
            print(f"    {templedb_bin}")
            print("  has no `deploy health-check`, so every firing will fail "
                  "until the")
            print("  package is rebuilt.")
            print()
        elif not fix_present:
            print("  WARNING: the installed binary at")
            print(f"    {templedb_bin}")
            print("  has `deploy health-check` but NOT the version check — it "
                  "predates")
            print("  run_version_health_check, so every firing will log an "
                  "error and")
            print("  record nothing. Either rebuild, or re-run this install "
                  "with")
            print("    --dev-src <edit-workspace>/src")
            print("  to point the unit at DB-current code in the meantime.")
            print()
        print(f"  status:  templedb deploy schedule {slug} status")
        print(f"  logs:    journalctl --user -u templedb-deploy-verify-{slug} "
              "--since '24 hours ago'")
        print(f"  disable: templedb deploy schedule {slug} uninstall")
        return 0 if (supported and fix_present) or dev_src else 3

    def _verify_schedule_uninstall(self, args) -> int:
        import subprocess
        from pathlib import Path

        slug = args.slug
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        service_name, timer_name = self._verify_unit_names(slug)
        subprocess.run(
            ['systemctl', '--user', 'disable', '--now', timer_name],
            capture_output=True, text=True)
        removed = []
        for name in (timer_name, service_name):
            path = unit_dir / name
            if path.exists():
                path.unlink()
                removed.append(name)
        subprocess.run(['systemctl', '--user', 'daemon-reload'],
                       capture_output=True, text=True)
        if removed:
            print(f"✓ Uninstalled {', '.join(removed)}")
        else:
            print(f"No templedb-deploy-verify units for {slug} were installed.")
        print("Recorded health checks are untouched — "
              f"`templedb deploy history {slug}` still shows them.")
        return 0

    def _verify_schedule_status(self, args) -> int:
        import subprocess
        from pathlib import Path

        slug = args.slug
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        service_name, timer_name = self._verify_unit_names(slug)
        if not (unit_dir / timer_name).exists():
            print(f"Timer not installed for {slug}. Install it with:")
            print(f"  templedb deploy schedule {slug} install")
            return 1

        r = subprocess.run(
            ['systemctl', '--user', 'list-timers', timer_name, '--no-pager'],
            capture_output=True, text=True)
        print(r.stdout.strip() or "(no timer output)")

        # The timer being healthy says nothing about what it last found,
        # which is the question people actually mean. Same reasoning as
        # `ai agent schedule status` printing the queue underneath.
        checks = self.query_all("""
            SELECT hc.check_name, hc.status, hc.checked_at, hc.error_message
              FROM deployment_health_checks hc
              JOIN deployment_history dh ON dh.id = hc.deployment_id
             WHERE dh.project_id = (SELECT id FROM projects WHERE slug = ?)
             ORDER BY hc.id DESC LIMIT 4
        """, (slug,))
        if not checks:
            print("\nNo health checks recorded yet.")
            return 0
        print("\nlast checks:")
        for c in checks:
            print(f"  [{c['status']}] {c['check_name']} — {c['checked_at']}"
                  + (f" :: {c['error_message']}" if c['error_message'] else ""))
        return 0

    def rollback(self, args) -> int:
        """Rollback to a previous deployment"""
        try:
            from services.deployment_pipeline import DeploymentPipelineService
            from services.deployment_tracking_service import DeploymentTrackingService

            project_slug = args.slug
            target = args.target if hasattr(args, 'target') and args.target else 'production'
            to_id = args.to_id if hasattr(args, 'to_id') and args.to_id else None
            reason = args.reason if hasattr(args, 'reason') and args.reason else None

            tracking_service = DeploymentTrackingService()

            # Get deployment to roll back to
            if to_id:
                target_deployment = tracking_service.get_deployment(to_id)
                if not target_deployment:
                    print(f"Deployment #{to_id} not found")
                    return 1
            else:
                # Get previous successful deployment
                from db_utils import query_one
                project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
                target_deployment = project and DeploymentPipelineService().rollback_target(
                    project['id'], target)
                if not target_deployment:
                    print(f"No previous successful deployment found for {project_slug}")
                    return 1

            print(f"\nRollback {project_slug} to deployment #{target_deployment['id']}")
            print(f"  Target: {target}")
            print(f"  Date:   {target_deployment.get('deployed_at') or target_deployment.get('started_at')}")
            if reason:
                print(f"  Reason: {reason}")

            if not (hasattr(args, 'yes') and args.yes):
                response = input("\nProceed? [y/N] ").strip().lower()
                if response != 'y':
                    print("Cancelled")
                    return 0

            # Execute rollback via pipeline service
            pipeline = DeploymentPipelineService()
            result = pipeline.rollback(
                project_slug=project_slug,
                target=target,
                to_deployment_id=target_deployment['id'],
                reason=reason or "Manual rollback",
            )

            if result['success']:
                print(f"\nRolled back to deployment #{result.get('rolled_back_to', '?')}")
                return 0
            else:
                print(f"\nRollback failed: {result['message']}")
                return 1

        except Exception as e:
            logger.error(f"Rollback failed: {e}")
            logger.debug("Full error:", exc_info=True)
            return 1

    def list_deployed(self, args) -> int:
        """List all deployed projects with their paths"""
        try:
            from config import DEPLOYMENT_USE_FHS, DEPLOYMENT_FHS_DIR

            deployed_projects = []

            if DEPLOYMENT_USE_FHS and DEPLOYMENT_FHS_DIR.exists():
                for project_dir in DEPLOYMENT_FHS_DIR.iterdir():
                    if not project_dir.is_dir():
                        continue
                    working_dir = project_dir / "working"
                    if working_dir.exists():
                        mtime = working_dir.stat().st_mtime
                        modified = datetime.fromtimestamp(mtime)
                        has_envrc = (working_dir / ".envrc").exists()
                        deployed_projects.append({
                            'slug': project_dir.name, 'path': str(working_dir),
                            'modified': modified, 'has_envrc': has_envrc, 'location': 'FHS'
                        })

            for item in Path("/tmp").glob("templedb_deploy_*"):
                if item.is_dir():
                    working_dir = item / "working"
                    if working_dir.exists():
                        mtime = working_dir.stat().st_mtime
                        modified = datetime.fromtimestamp(mtime)
                        has_envrc = (working_dir / ".envrc").exists()
                        deployed_projects.append({
                            'slug': item.name.replace("templedb_deploy_", ""),
                            'path': str(working_dir), 'modified': modified,
                            'has_envrc': has_envrc, 'location': '/tmp'
                        })

            if not deployed_projects:
                print("No deployed projects found")
                print("  Deploy with: templedb deploy run <project>")
                return 0

            deployed_projects.sort(key=lambda x: x['modified'], reverse=True)
            print(f"\nDeployed Projects ({len(deployed_projects)}):\n")

            for proj in deployed_projects:
                envrc = "+" if proj['has_envrc'] else "-"
                age = self._format_time_ago(proj['modified'])
                loc = f"[{proj['location']}]"
                print(f"  {envrc} {proj['slug']} {loc}")
                print(f"     Path: {proj['path']}")
                print(f"     Updated: {age}")
                print()

            return 0
        except Exception as e:
            print(f"Failed to list deployed projects: {e}", file=sys.stderr)
            return 1

    def get_deployed_path(self, args) -> int:
        """Get the path to a deployed project"""
        try:
            from config import DEPLOYMENT_USE_FHS, DEPLOYMENT_FHS_DIR

            project_slug = args.slug
            working_dir = None

            if DEPLOYMENT_USE_FHS:
                fhs_working_dir = DEPLOYMENT_FHS_DIR / project_slug / "working"
                if fhs_working_dir.exists():
                    working_dir = fhs_working_dir

            if not working_dir:
                tmp_working_dir = Path(f"/tmp/templedb_deploy_{project_slug}/working")
                if tmp_working_dir.exists():
                    working_dir = tmp_working_dir

            if not working_dir:
                print(f"No deployment found for '{project_slug}'", file=sys.stderr)
                print(f"  Deploy with: templedb deploy run {project_slug}", file=sys.stderr)
                return 1

            print(working_dir)
            return 0
        except Exception as e:
            print(f"Failed to get deployment path: {e}", file=sys.stderr)
            return 1

    def shell(self, args) -> int:
        """Enter FHS shell for a deployed project"""
        try:
            from config import DEPLOYMENT_USE_FHS, DEPLOYMENT_FHS_DIR
            import os

            project_slug = args.slug
            working_dir = None
            fhs_env_file = None

            if DEPLOYMENT_USE_FHS:
                fhs_working_dir = DEPLOYMENT_FHS_DIR / project_slug / "working"
                fhs_nix_file = DEPLOYMENT_FHS_DIR / project_slug / "fhs-env.nix"
                if fhs_working_dir.exists():
                    working_dir = fhs_working_dir
                    if fhs_nix_file.exists():
                        fhs_env_file = fhs_nix_file

            if not working_dir:
                tmp_working_dir = Path(f"/tmp/templedb_deploy_{project_slug}/working")
                if tmp_working_dir.exists():
                    working_dir = tmp_working_dir

            if not working_dir:
                print(f"No deployment found for '{project_slug}'", file=sys.stderr)
                print(f"  Deploy first: templedb deploy run {project_slug}", file=sys.stderr)
                return 1

            if fhs_env_file:
                print(f"Entering FHS environment for {project_slug}")
                print(f"  Project: {working_dir}")
                print(f"  FHS: {fhs_env_file}")
                print(f"  Type 'exit' to leave\n")
                os.chdir(str(working_dir))
                os.execvp("nix-shell", ["nix-shell", str(fhs_env_file)])
            else:
                print(f"Entering shell for {project_slug}")
                print(f"  Location: {working_dir}")
                print(f"  Type 'exit' to leave\n")
                os.chdir(str(working_dir))
                shell = os.environ.get("SHELL", "/bin/bash")
                os.execvp(shell, [shell])

        except Exception as e:
            print(f"Failed to enter shell: {e}", file=sys.stderr)
            return 1

    def exec_command(self, args) -> int:
        """Execute a command in the deployment environment"""
        if not args.slug or not args.exec_command:
            print("Error: Project slug and command are required", file=sys.stderr)
            print("  Usage: templedb deploy exec <project> '<command>'", file=sys.stderr)
            return 1

        try:
            from config import DEPLOYMENT_USE_FHS, DEPLOYMENT_FHS_DIR

            project_slug = args.slug
            command = args.exec_command
            working_dir = None
            fhs_env_file = None

            if DEPLOYMENT_USE_FHS:
                fhs_working_dir = DEPLOYMENT_FHS_DIR / project_slug / "working"
                fhs_nix_file = DEPLOYMENT_FHS_DIR / project_slug / "fhs-env.nix"
                if fhs_working_dir.exists():
                    working_dir = fhs_working_dir
                    if fhs_nix_file.exists():
                        fhs_env_file = fhs_nix_file

            if not working_dir:
                tmp_working_dir = Path(f"/tmp/templedb_deploy_{project_slug}/working")
                if tmp_working_dir.exists():
                    working_dir = tmp_working_dir

            if not working_dir:
                print(f"No deployment found for '{project_slug}'", file=sys.stderr)
                return 1

            if fhs_env_file:
                result = subprocess.run(
                    ["nix-shell", str(fhs_env_file), "--run", command],
                    cwd=str(working_dir)
                )
                return result.returncode
            else:
                result = subprocess.run(command, shell=True, cwd=str(working_dir))
                return result.returncode

        except Exception as e:
            print(f"Failed to execute command: {e}", file=sys.stderr)
            return 1

    def _format_time_ago(self, dt: datetime) -> str:
        """Format datetime as human-readable time ago"""
        now = datetime.now()
        diff = now - dt
        seconds = diff.total_seconds()

        if seconds < 60:
            return "just now"
        elif seconds < 3600:
            minutes = int(seconds / 60)
            return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
        elif seconds < 86400:
            hours = int(seconds / 3600)
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        else:
            days = int(seconds / 86400)
            return f"{days} day{'s' if days != 1 else ''} ago"

    def nixos_install(self, args) -> int:
        """Install project as NixOS/home-manager package"""
        try:
            project_slug = args.slug
            project = self.get_project_or_exit(project_slug)

            system_config_slug = args.system_config if hasattr(args, 'system_config') else 'system_config'
            dry_run = hasattr(args, 'dry_run') and args.dry_run
            quiet = hasattr(args, 'quiet') and args.quiet

            print(f"\nInstalling {project_slug} to NixOS config\n")

            # Route through SyncManager so we scan the operational
            # checkout, not the (possibly stale) legacy repo_url import
            # path. Same class of bug as the vcs-status scanner had.
            from sync.manager import SyncManager
            from repositories.checkout_repository import CheckoutRepository
            try:
                # BUILD: a deploy must build the published tree, not an
                # in-progress edit workspace that happens to be newer.
                project_path = SyncManager(project_slug).get_checkout_path(
                    CheckoutRepository.PURPOSE_BUILD)
            except (ValueError, KeyError):
                project_path = Path(project['repo_url'])
            flake_path = project_path / 'flake.nix'

            if not flake_path.exists():
                print(f"Project {project_slug} doesn't have a flake.nix")
                print(f"  Create one: cd {project_path} && nix flake init")
                return 1

            system_config = self.query_one(
                "SELECT id, slug, repo_url FROM projects WHERE slug = ?",
                (system_config_slug,)
            )

            if not system_config:
                print(f"System config project '{system_config_slug}' not found")
                print(f"  Import it: templedb project import ~/.config/templedb/checkouts/system_config")
                return 1

            system_config_path = Path(system_config['repo_url'])
            system_flake = system_config_path / 'flake.nix'
            system_home = system_config_path / 'home.nix'

            if not system_flake.exists():
                print(f"System config doesn't have flake.nix at {system_flake}")
                return 1

            print(f"  Found flake.nix in {project_slug}")
            print(f"  Found system config at {system_config_path}\n")

            if dry_run:
                print("DRY RUN - Would make these changes:\n")

                # Check if already present
                flake_content = system_flake.read_text() if system_flake.exists() else ""
                home_content = system_home.read_text() if system_home.exists() else ""

                already_in_flake = f'{project_slug}.url' in flake_content
                already_in_home = f'{project_slug}.packages' in home_content

                if already_in_flake:
                    print(f"1. flake.nix: {project_slug} already in inputs (no change)")
                else:
                    print(f"1. Add to {system_flake}:")
                    print(f"   + {project_slug}.url = \"path:{project_path}\";")
                    print(f"   + {project_slug} added to outputs params")
                    print(f"   + {project_slug} added to extraSpecialArgs")

                if already_in_home:
                    print(f"\n2. home.nix: {project_slug} already in packages (no change)")
                else:
                    print(f"\n2. Add to {system_home}:")
                    print(f"   + {project_slug} added to module args")
                    print(f"   + {project_slug}.packages.${{pkgs.system}}.default to home.packages")

                if already_in_flake and already_in_home:
                    print(f"\n3. No changes needed — {project_slug} already installed")
                else:
                    print("\n3. Commit changes to git")
                    print("4. Run: sudo nixos-rebuild switch (with home-manager)")
                    print(f"\n   Requires: sudo access, nix flake evaluation")
                return 0

            # Update flake.nix
            print(f"Updating {system_flake}...")
            with open(system_flake, 'r') as f:
                flake_content = f.read()

            if f'{project_slug}.url' in flake_content:
                print(f"  {project_slug} already in flake.nix inputs")
            else:
                inputs_match = re.search(r'(inputs = \{.*?)(  \};)', flake_content, re.DOTALL)
                if inputs_match:
                    before_close = inputs_match.group(1)
                    close_brace = inputs_match.group(2)
                    new_input = f'\n    # {project["name"] or project_slug}\n    {project_slug}.url = "path:{project_path}";\n'
                    updated_inputs = before_close + new_input + '\n' + close_brace
                    flake_content = flake_content.replace(inputs_match.group(0), updated_inputs)

                    outputs_match = re.search(r'outputs = \{ ([^}]+) \}@inputs:', flake_content)
                    if outputs_match:
                        params = outputs_match.group(1)
                        if project_slug not in params:
                            new_params = params.rstrip() + f', {project_slug}'
                            flake_content = flake_content.replace(
                                f'outputs = {{ {params} }}@inputs:',
                                f'outputs = {{ {new_params} }}@inputs:'
                            )

                    special_args_match = re.search(r'extraSpecialArgs = \{ inherit ([^}]+) \};', flake_content)
                    if special_args_match:
                        args_list = special_args_match.group(1)
                        if project_slug not in args_list:
                            new_args = args_list.rstrip() + f' {project_slug}'
                            flake_content = flake_content.replace(
                                f'extraSpecialArgs = {{ inherit {args_list} }};',
                                f'extraSpecialArgs = {{ inherit {new_args} }};'
                            )

                    with open(system_flake, 'w') as f:
                        f.write(flake_content)
                    print(f"  Added {project_slug} to flake inputs")
                else:
                    print(f"  Could not parse flake.nix inputs section")
                    return 1

            # Update home.nix
            print(f"Updating {system_home}...")
            with open(system_home, 'r') as f:
                home_content = f.read()

            args_pattern = r'\{ ([^}]+) \}:'
            args_match = re.search(args_pattern, home_content)
            if args_match:
                current_args = args_match.group(1)
                if not re.search(rf'\b{project_slug}\b', current_args):
                    new_args = current_args.replace(', ...', f', {project_slug}, ...')
                    home_content = home_content.replace(
                        f'{{ {current_args} }}:', f'{{ {new_args} }}:'
                    )

            package_ref = f'{project_slug}.packages.${{pkgs.system}}.default'
            if package_ref not in home_content:
                packages_match = re.search(r'(home\.packages = with pkgs; \[)', home_content)
                if packages_match:
                    insert_pos = home_content.find('[', packages_match.start()) + 1
                    new_package = f'\n    # {project["name"] or project_slug}\n    {package_ref}\n'
                    home_content = home_content[:insert_pos] + new_package + home_content[insert_pos:]
                    with open(system_home, 'w') as f:
                        f.write(home_content)
                    print(f"  Added {project_slug} to home.packages")
                else:
                    print(f"  Could not find home.packages in home.nix")
            else:
                print(f"  {project_slug} already in home.packages")

            # Commit
            print(f"\nCommitting changes...")
            subprocess.run(['git', '-C', str(system_config_path), 'add', 'flake.nix', 'home.nix'], check=True)
            commit_msg = f"Add {project_slug} to NixOS installation\n\nGenerated with TempleDB"
            subprocess.run(['git', '-C', str(system_config_path), 'commit', '-m', commit_msg], check=True)
            print(f"  Changes committed")

            # Rebuild — pass system_config_path so switch_system skips redundant materialize
            print(f"\nDeploying to NixOS with home-manager...")
            from services.system_service import SystemService, SystemServiceError
            service = SystemService()

            try:
                result = service.switch_system(
                    system_config_slug,
                    with_home_manager=True,
                    quiet=quiet,
                    checkout_path=system_config_path,
                )
            except SystemServiceError as e:
                print(f"\nDeployment failed: {e}", file=sys.stderr)
                return 1

            if result['success']:
                print(f"\n{project_slug} installed successfully!")
                if project_slug != system_config_slug:
                    print(f"  Verify: which {project_slug}")
                return 0
            else:
                stderr = result.get('stderr', '')
                # Classify the error for a clearer message
                if 'error: getting Git object' in stderr or 'object not found' in stderr:
                    print(f"\nNix evaluation failed: stale flake.lock references a missing git commit.")
                    print(f"  Fix: nix flake update <input> in {system_config_path}")
                elif 'does not provide attribute' in stderr:
                    print(f"\nNix evaluation failed: flake output attribute not found.")
                    print(f"  Check flake.nix outputs match your hostname.")
                elif 'Failed to fetch git repository' in stderr:
                    repo_match = re.search(r'Failed to fetch git repository (\S+)', stderr)
                    repo = repo_match.group(1) if repo_match else 'unknown'
                    print(f"\nNix evaluation failed: cannot fetch git repo {repo}")
                    print(f"  Ensure the repo exists and is a valid git repository.")
                elif 'sudo' in stderr.lower() and 'password' in stderr.lower():
                    print(f"\nDeployment failed: sudo requires a password.")
                    print(f"  Run in an interactive terminal or configure passwordless sudo.")
                else:
                    # Show first meaningful error line
                    error_lines = [l for l in stderr.split('\n') if 'error:' in l.lower()]
                    if error_lines:
                        print(f"\nDeployment failed: {error_lines[0].strip()}")
                    else:
                        print(f"\nDeployment failed. Check output above for details.")
                return 1

        except Exception as e:
            print(f"Failed to install to NixOS: {e}", file=sys.stderr)
            logger.debug("Full error:", exc_info=True)
            return 1

    def hardware_config(self, args) -> int:
        """Generate hardware config for this machine and save to system_config project."""
        import socket
        import os

        try:
            system_config_slug = args.system_config if hasattr(args, 'system_config') else 'system_config'
            hostname = args.hostname if hasattr(args, 'hostname') and args.hostname else socket.gethostname()
            dry_run = hasattr(args, 'dry_run') and args.dry_run

            system_config = self.query_one(
                "SELECT * FROM projects WHERE slug = ?", (system_config_slug,))
            if not system_config:
                print(f"System config project '{system_config_slug}' not found")
                return 1

            checkout_path = Path(os.path.expanduser(
                f"~/.config/templedb/checkouts/{system_config_slug}"))
            hardware_dir = checkout_path / "hardwareConfigs"
            dest_file = hardware_dir / f"{hostname}-hardware.nix"

            print(f"\nGenerating hardware config for {hostname}")

            if dry_run:
                print(f"  Would run: sudo nixos-generate-config")
                print(f"  Would copy to: {dest_file}")
                print(f"  Would strip nixpkgs.hostPlatform line")
                return 0

            # Run nixos-generate-config
            print(f"  Running nixos-generate-config...")
            result = subprocess.run(
                ["sudo", "nixos-generate-config"],
                capture_output=True, text=True)
            if result.returncode != 0:
                print(f"  nixos-generate-config failed: {result.stderr}")
                return 1

            # Read generated hardware config
            src = Path("/etc/nixos/hardware-configuration.nix")
            if not src.exists():
                print(f"  {src} not found after nixos-generate-config")
                return 1

            content = src.read_text()

            # Strip nixpkgs.hostPlatform line (conflicts with nixpkgs.nixosModules.readOnlyPkgs in flake.nix)
            import re as re_mod
            content = re_mod.sub(
                r'^\s*nixpkgs\.hostPlatform\s*=.*$',
                '  # nixpkgs.hostPlatform is set via nixpkgs.pkgs in flake.nix',
                content,
                flags=re_mod.MULTILINE)

            # Write to system_config
            hardware_dir.mkdir(parents=True, exist_ok=True)
            dest_file.write_text(content)
            print(f"  Saved to {dest_file}")

            # Commit via templedb VCS
            print(f"  Committing to TempleDB...")
            subprocess.run([
                sys.argv[0] if sys.argv else "templedb",
                "vcs", "add", "-p", system_config_slug, "--all"
            ], capture_output=True)
            commit_result = subprocess.run([
                sys.argv[0] if sys.argv else "templedb",
                "vcs", "commit", "-p", system_config_slug,
                "-m", f"Add hardware config for {hostname}"
            ], capture_output=True, text=True)

            if commit_result.returncode == 0:
                print(f"  Committed to {system_config_slug}")
            else:
                print(f"  Commit skipped (no changes or error)")

            print(f"\nHardware config ready: {dest_file.name}")
            return 0

        except Exception as e:
            print(f"Failed to generate hardware config: {e}", file=sys.stderr)
            logger.debug("Full error:", exc_info=True)
            return 1

    def bootstrap(self, args) -> int:
        """Bootstrap NixOS on this machine from TempleDB database.

        Single command that: checks out system_config, generates hardware config,
        clones flake dependencies, symlinks flake.nix, and runs nixos-rebuild switch.
        """
        import socket
        import os

        try:
            system_config_slug = args.system_config if hasattr(args, 'system_config') else 'system_config'
            hostname = args.hostname if hasattr(args, 'hostname') and args.hostname else socket.gethostname()
            quiet = hasattr(args, 'quiet') and args.quiet
            dry_run = hasattr(args, 'dry_run') and args.dry_run

            # Pre-check sudo access before doing expensive work
            if not dry_run:
                from services.system_service import SystemService as _SS
                if not _SS().check_sudo_access():
                    print("Error: sudo requires a password.", file=sys.stderr)
                    print("  Run in an interactive terminal or configure passwordless sudo.", file=sys.stderr)
                    return 1

            checkout_path = Path(os.path.expanduser(
                f"~/.config/templedb/checkouts/{system_config_slug}"))

            # Step 1: Checkout system_config
            print(f"\n[1/5] Checking out {system_config_slug}...")
            if checkout_path.exists() and (checkout_path / "flake.nix").exists():
                # Ensure checkout is writable (may be read-only from previous checkout)
                subprocess.run(["chmod", "-R", "u+w", str(checkout_path)],
                               capture_output=True)
                print(f"  Already checked out at {checkout_path}")
            else:
                # Use service directly instead of subprocess to avoid sys.argv issues
                from services.system_service import SystemService
                svc = SystemService()
                result_path = svc.materialize_from_db(system_config_slug)
                if not result_path:
                    print(f"  Checkout failed: could not materialize {system_config_slug}")
                    return 1
                checkout_path = Path(result_path)
                print(f"  Checked out to {checkout_path}")

            # Ensure checkout is a valid git repo (nix flakes require it)
            git_dir = checkout_path / ".git"
            if not git_dir.exists() or not (git_dir / "HEAD").exists():
                print(f"  Initializing git repo (required by nix flakes)...")
                subprocess.run(["git", "init"], cwd=str(checkout_path), capture_output=True)
                subprocess.run(["git", "add", "-A"], cwd=str(checkout_path), capture_output=True)
                subprocess.run(["git", "commit", "-m", "TempleDB bootstrap"], cwd=str(checkout_path), capture_output=True)

            # Step 2: Generate hardware config
            print(f"\n[2/5] Generating hardware config for {hostname}...")
            hardware_dir = checkout_path / "hardwareConfigs"
            dest_file = hardware_dir / f"{hostname}-hardware.nix"

            if dry_run:
                print(f"  Would generate hardware config to {dest_file}")
            else:
                result = subprocess.run(
                    ["sudo", "nixos-generate-config"],
                    capture_output=True, text=True)
                if result.returncode != 0:
                    print(f"  nixos-generate-config failed: {result.stderr}")
                    return 1

                src = Path("/etc/nixos/hardware-configuration.nix")
                if not src.exists():
                    print(f"  {src} not found")
                    return 1

                content = src.read_text()
                import re as re_mod
                content = re_mod.sub(
                    r'^\s*nixpkgs\.hostPlatform\s*=.*$',
                    '  # nixpkgs.hostPlatform is set via nixpkgs.pkgs in flake.nix',
                    content, flags=re_mod.MULTILINE)

                hardware_dir.mkdir(parents=True, exist_ok=True)
                # Ensure writable in case of read-only checkout
                if dest_file.exists():
                    subprocess.run(["chmod", "u+w", str(dest_file)], capture_output=True)
                dest_file.write_text(content)
                print(f"  Saved to {dest_file.name}")

            # Step 3: Clone flake dependencies that use local paths
            print(f"\n[3/5] Checking flake dependencies...")
            flake_nix = checkout_path / "flake.nix"
            if flake_nix.exists():
                flake_content = flake_nix.read_text()
                import re as re_mod
                # Find git+file:// and path: inputs
                local_deps = re_mod.findall(
                    r'(\w+)\.url\s*=\s*"(?:git\+file://|path:)([^"]+)"',
                    flake_content)
                for dep_name, dep_path in local_deps:
                    dep_path = os.path.expanduser(dep_path)
                    if os.path.exists(dep_path):
                        print(f"  {dep_name}: {dep_path} (exists)")
                    else:
                        # Try to checkout from templedb
                        dep_project = self.query_one(
                            "SELECT * FROM projects WHERE slug = ?", (dep_name,))
                        if dep_project:
                            print(f"  {dep_name}: checking out from TempleDB to {dep_path}...")
                            if not dry_run:
                                from services.system_service import SystemService
                                dep_svc = SystemService()
                                materialized = dep_svc.materialize_from_db(dep_name)
                                if materialized and str(materialized) != dep_path:
                                    # Symlink from expected path to materialized checkout
                                    dep_path_obj = Path(dep_path)
                                    dep_path_obj.parent.mkdir(parents=True, exist_ok=True)
                                    if not dep_path_obj.exists():
                                        dep_path_obj.symlink_to(materialized)
                                        print(f"    Symlinked {dep_path} -> {materialized}")
                        else:
                            print(f"  {dep_name}: MISSING at {dep_path} (not in TempleDB either)")
                            print(f"    Clone it manually or update flake.nix")

            # Step 4: Symlink flake.nix
            print(f"\n[4/5] Symlinking flake.nix...")
            if dry_run:
                print(f"  Would symlink /etc/nixos/flake.nix -> {flake_nix}")
            else:
                subprocess.run([
                    "sudo", "ln", "-sf", str(flake_nix), "/etc/nixos/flake.nix"
                ], check=True)
                print(f"  /etc/nixos/flake.nix -> {flake_nix}")

            # Step 5: nixos-rebuild switch
            print(f"\n[5/5] Building NixOS configuration for {hostname}...")
            if dry_run:
                print(f"  Would run: sudo nixos-rebuild switch --flake {checkout_path}#{hostname}")
                return 0

            from services.system_service import SystemService
            service = SystemService()

            # Render templates before rebuild
            service._render_templates(system_config_slug)

            # Run rebuild directly — checkout_path is already materialized from step 1,
            # no need to re-materialize via switch_system()
            result = service.run_nixos_rebuild(
                "switch",
                flake_path=checkout_path,
                quiet=quiet)

            if result['success']:
                service.record_deployment(
                    system_config_slug, checkout_path,
                    checkout_path / "flake.nix", 'switch (bootstrap)', result
                )
                print(f"\nBootstrap complete! {hostname} is now running your NixOS config.")
                print(f"  Next: sudo tailscale up")
                return 0
            else:
                stderr = result.get('stderr', '')
                error_lines = [l for l in stderr.split('\n') if 'error:' in l.lower()]
                if error_lines:
                    print(f"\nBuild failed: {error_lines[0].strip()}")
                else:
                    print(f"\nBuild failed. Check output above for details.")
                return 1

        except Exception as e:
            print(f"Bootstrap failed: {e}", file=sys.stderr)
            logger.debug("Full error:", exc_info=True)
            return 1
