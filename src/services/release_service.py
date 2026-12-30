#!/usr/bin/env python3
"""Releases: builds that were uploaded once and can be pointed at again.

Staging, promoting and rolling back are the same act, which is pointing a
target at a release. docs/RELEASE_SPEC.md is the design. A target opts in with
"activate" in the app deploy config; one without it is deployed by
AppDeployService as before.

What is live is asked of the platform and never read from our own tables,
which only say what we did.
"""
import hashlib
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional

import db_utils
from services.app_deploy_service import (
    AppDeployConfig, AppDeployResult, AppDeployService, _derive_worker_secrets, _fhs_work_dir,
)
from services.base import BaseService
from services.deployment_tracking_service import DeploymentTrackingService


class ReleaseError(Exception):
    """It was refused or it failed. The message says what changed."""


class CloudflareWorkers:
    """Versions of one Worker. A version is an upload; a deployment gives it traffic."""

    def __init__(self, worker: str, cwd: str, env: Dict[str, str]):
        self.worker, self.cwd, self.env = worker, cwd, env
        self.wrangler = os.path.join(cwd, 'node_modules/.bin/wrangler')

    def _json(self, *args) -> dict:
        r = subprocess.run([self.wrangler, *args, '--name', self.worker, '--json'],
                           cwd=self.cwd, env=self.env, capture_output=True, text=True)
        starts = [i for i in (r.stdout.find('{'), r.stdout.find('[')) if i >= 0]
        if r.returncode or not starts:
            raise ReleaseError(f"wrangler {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return json.JSONDecoder().raw_decode(r.stdout[min(starts):])[0]

    def upload(self, commit: str, target: str, alias: Optional[str], secrets: Dict[str, str]) -> str:
        """Upload the build in cwd as a version with no traffic. Returns its id.

        The secrets go up with it. `wrangler secret put` makes a version of its
        own for each one and puts it live at once.
        """
        with tempfile.TemporaryDirectory(prefix='templedb-release-') as private:  # mode 0700
            secret_file, output = Path(private, 'secrets.json'), Path(private, 'out.ndjson')
            secret_file.touch(mode=0o600)
            secret_file.write_text(json.dumps(secrets))
            args = [self.wrangler, 'versions', 'upload', '--name', self.worker, '--tag', commit,
                    '--message', f'{target} {commit}', '--secrets-file', str(secret_file)]
            if alias:
                args += ['--preview-alias', alias]
            r = subprocess.run(args, cwd=self.cwd, env={**self.env, 'WRANGLER_OUTPUT_FILE_PATH': str(output)})
            if r.returncode:
                raise ReleaseError(f'wrangler versions upload failed (exit {r.returncode})')
            for line in output.read_text().splitlines() if output.exists() else []:
                entry = json.loads(line)
                if entry.get('type') == 'version-upload' and entry.get('version_id'):
                    return entry['version_id']
        raise ReleaseError('wrangler uploaded the build but did not report its version id')

    def activate(self, platform_id: str, message: str) -> None:
        r = subprocess.run([self.wrangler, 'versions', 'deploy', f'{platform_id}@100', '--name', self.worker,
                            '--yes', '--message', message], cwd=self.cwd, env=self.env,
                           capture_output=True, text=True)
        if r.returncode:
            raise ReleaseError(f'wrangler versions deploy failed: {(r.stderr or r.stdout).strip()[-400:]}')

    def current(self) -> str:
        """The version with all of the live traffic."""
        versions = self._json('deployments', 'status')['versions']
        if len(versions) != 1:
            raise ReleaseError('live traffic is split between versions: '
                               + ', '.join(f"{v['version_id']} {v['percentage']}%" for v in versions)
                               + '. Finish that by hand first. Nothing was changed.')
        return versions[0]['version_id']

    def commit_of(self, platform_id: str) -> Optional[str]:
        return (self._json('versions', 'view', platform_id).get('annotations') or {}).get('workers/tag')

    def exists(self, platform_id: str) -> bool:
        try:
            self._json('versions', 'view', platform_id)
            return True
        except ReleaseError:
            return False


BACKENDS = {'cloudflare-workers': CloudflareWorkers}


def _get(url: str, timeout: int = 30):
    """(status, body); status 0 when nothing answered."""
    request = urllib.request.Request(url, headers={'User-Agent': 'templedb-release-check',
                                                   'Cache-Control': 'no-cache'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, b''
    except (OSError, ValueError):
        return 0, b''


def running(address: str) -> Optional[str]:
    """The commit an address says it is running."""
    status, body = _get(f'{address}/api/version', timeout=15)
    try:
        return json.loads(body).get('sha') if status == 200 else None
    except (ValueError, AttributeError):
        return None


class ReleaseService(BaseService):
    PAUSE = 2.0

    def __init__(self):
        super().__init__()
        self.apps = AppDeployService()
        self.tracker = DeploymentTrackingService()

    # -- reading ----------------------------------------------------------

    def config(self, slug: str) -> AppDeployConfig:
        config = self.apps.get_config(slug)
        if not config:
            raise ReleaseError(f"No app_deploy config found for '{slug}'.")
        return config

    def manages(self, slug: str, target: str) -> bool:
        config = self.apps.get_config(slug)
        return bool(config and config.activation(target))

    def _target(self, config: AppDeployConfig, target: str) -> dict:
        refusal = config.refuse_target(target)
        if refusal:
            raise ReleaseError(refusal)
        how = config.activation(target)
        if not how:
            raise ReleaseError(f"'{target}' has no \"activate\" in the app deploy config, so it has no "
                               "releases. Nothing was changed.")
        if how not in ('preview', 'live'):
            raise ReleaseError(f"\"activate\" for '{target}' is '{how}'. Use 'preview' or 'live'.")
        if config.platform not in BACKENDS:
            raise ReleaseError(f"platform '{config.platform}' has no releases (only: {', '.join(BACKENDS)})")
        if not config.for_target(target).worker_name:
            raise ReleaseError('worker_name is not set in the app deploy config')
        return config.targets[target]

    @staticmethod
    def _project_id(slug: str) -> int:
        row = db_utils.query_one('SELECT id FROM projects WHERE slug = ?', (slug,))
        if not row:
            raise ReleaseError(f'Project not found: {slug}')
        return row['id']

    def address(self, project_id: int, target: str) -> str:
        row = db_utils.query_one(
            """SELECT access_url FROM deployment_targets
                WHERE project_id = ? AND target_name = ? AND COALESCE(access_url, '') <> ''
                ORDER BY target_type = 'web_app' DESC LIMIT 1""", (project_id, target))
        if not row:
            raise ReleaseError(f"No address is known for '{target}', so nobody could tell whether it worked. "
                               "Add one: templedb deploy targets add --help")
        return row['access_url'].rstrip('/')

    @staticmethod
    def _place(project_id: int, commit: Optional[str]) -> Optional[int]:
        """Where a commit is on the default branch; larger is newer."""
        row = db_utils.query_one(
            """SELECT c.id FROM vcs_commits c JOIN vcs_branches b ON b.id = c.branch_id
                WHERE c.project_id = ? AND b.is_default = 1 AND c.commit_hash = ?""", (project_id, commit))
        return row['id'] if row else None

    def _commits_after(self, project_id: int, commit: Optional[str]) -> Optional[int]:
        place = self._place(project_id, commit)
        if place is None:
            return None
        return db_utils.query_one(
            """SELECT COUNT(*) n FROM vcs_commits c JOIN vcs_branches b ON b.id = c.branch_id
                WHERE c.project_id = ? AND b.is_default = 1 AND c.id > ?""", (project_id, place))['n']

    def _backend(self, slug: str, config: AppDeployConfig, target: str, env=None, cwd=None):
        """The platform, run from whichever build tree has its tool installed."""
        config_t = config.for_target(target)
        if cwd is None:
            trees = [self.work_dir(slug, config, t) for t in (config.targets or {})] + [
                self.work_dir(slug, config, target)]
            cwd = next((t for t in trees if os.path.exists(os.path.join(t, 'node_modules/.bin/wrangler'))), None)
            if not cwd:
                raise ReleaseError(f'wrangler is not installed in any build directory: {", ".join(trees)}')
        env = env or self.apps.build_env(slug, config_t, target)
        return BACKENDS[config.platform](config_t.worker_name, cwd, env)

    def work_dir(self, slug: str, config: AppDeployConfig, target: str) -> str:
        """A preview is built beside the live tree, so neither disturbs the other."""
        from services.app_deploy_service import _resolve_work_dir
        configured = Path(_resolve_work_dir(slug, config.working_dir))
        base = _fhs_work_dir(slug)
        if config.activation(target) == 'preview' and configured.is_relative_to(base):
            return str(base.parent / target / configured.relative_to(base))
        return str(configured)

    # -- checking ---------------------------------------------------------

    def _settled(self, address: str, commit: str) -> bool:
        """An address takes a moment to change over, and must hold the answer, not flash it."""
        good = 0
        for _ in range(40):
            good = good + 1 if running(address) == commit else 0
            if good == 3:
                return True
            time.sleep(self.PAUSE)
        return False

    def _check(self, address: str, commit: str, paths: List[str]) -> Optional[str]:
        """What is wrong with an address that should be running commit."""
        if not self._settled(address, commit):
            return f'{address} is not answering with {commit}'
        with ThreadPoolExecutor(6) as pool:
            got = list(pool.map(lambda p: (p, _get(address + p)[0]), paths))
        bad = [f"{p} ({s or 'no answer'})" for p, s in got if s != 200]
        return f"{address} is running {commit}, but these pages fail: {', '.join(bad)}" if bad else None

    # -- recording --------------------------------------------------------

    @staticmethod
    def _record(project_id, built_for, commit, platform, platform_id, config_hash=None) -> dict:
        db_utils.execute(
            """INSERT OR IGNORE INTO releases (project_id, built_for, commit_hash, platform, platform_id, config_hash)
               VALUES (?, ?, ?, ?, ?, ?)""", (project_id, built_for, commit, platform, platform_id, config_hash))
        return db_utils.query_one('SELECT * FROM releases WHERE project_id = ? AND platform = ? AND platform_id = ?',
                                  (project_id, platform, platform_id))

    def _identify(self, backend, project_id, target, address, platform, platform_id) -> Optional[dict]:
        """The release row for what a target has, adding one when it was put there by something else."""
        row = db_utils.query_one('SELECT * FROM releases WHERE project_id = ? AND platform = ? AND platform_id = ?',
                                 (project_id, platform, platform_id))
        if row:
            return row
        commit = backend.commit_of(platform_id) or running(address)
        return self._record(project_id, target, commit, platform, platform_id) if commit else None

    @contextmanager
    def _turn(self, slug: str, target: str):
        """One change to what is live at a time. Building has a lock of its own."""
        fd, holder = self.apps._acquire_work_dir_lock(slug, str(_fhs_work_dir(slug).parent), target)
        if holder:
            raise ReleaseError(f'Another release of {slug} is in flight. Nothing was changed.\n{holder}')
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)

    def _point(self, slug, config, backend, target, release, kind, deployment_id=None) -> dict:
        """Give a live target one release, and check that it arrived."""
        project_id, address = release['project_id'], self.address(release['project_id'], target)
        before = backend.current()
        if before == release['platform_id']:
            raise ReleaseError(f"{target} already has r{release['id']} ({release['commit_hash']}). Nothing was changed.")
        previous = self._identify(backend, project_id, target, address, config.platform, before)
        if not previous:
            print(f'  Note: what {target} has now ({before}) names no commit, so it cannot be rolled back to.')
        if deployment_id is None:
            deployment_id = self.tracker.start_deployment(
                project_id=project_id, target=target, commit_hash=release['commit_hash'], deployment_type=kind)
        db_utils.execute('UPDATE deployment_history SET release_id = ?, previous_release_id = ? WHERE id = ?',
                         (release['id'], previous and previous['id'], deployment_id))
        start = time.time()

        def fail(message):
            self.tracker.complete_deployment(deployment_id, success=False, notes=message,
                                             duration_seconds=time.time() - start)
            raise ReleaseError(message)

        print(f"  Giving {target} r{release['id']} ({release['commit_hash']})...")
        try:
            backend.activate(release['platform_id'], f"{kind} {release['commit_hash']} was:{before}")
        except ReleaseError as e:
            try:
                now = backend.current()
            except ReleaseError:
                now = None
            state = (f'{target} has not changed.' if now == before else
                     f'Whether {target} changed is not known: see templedb deploy releases {slug}')
            fail(f'{e}\n{state}')
        problem = self._check(address, release['commit_hash'], config.for_target(target).check_paths)
        if problem:
            fail(f'{problem}. {target} HAS changed. Undo: templedb deploy rollback {slug} --target {target}')
        self.tracker.complete_deployment(deployment_id, success=True, duration_seconds=time.time() - start)
        return {'release': release, 'previous': previous, 'address': address}

    # -- the commands -----------------------------------------------------

    def deploy(self, slug: str, target: str, dry_run: bool = False, skip_tests: bool = False) -> AppDeployResult:
        """Build, upload, and for a live target activate."""
        start, deployment_id, changed = time.time(), None, False
        config = self.config(slug)
        try:
            spec = self._target(config, target)
            live = spec['activate'] == 'live'
            project_id = self._project_id(slug)
            address = self.address(project_id, target)
            mine = config.for_target(target)
            commit = self.tracker.default_branch_head(project_id)
            if not commit:
                raise ReleaseError(f'{slug} has no commit to release')
            if live and spec.get('promote_from'):
                print(f"  Going straight to {target}. {spec['promote_from']} was skipped.")
            if spec.get('data', target) != target:
                print(f"  {target} uses the real data of {spec['data']}.")

            work_dir = self.work_dir(slug, config, target)
            os.makedirs(work_dir, exist_ok=True)
            fd, holder = self.apps._acquire_work_dir_lock(slug, work_dir, target)
            if holder:
                raise ReleaseError(f'A deploy is already in flight on {work_dir}. Nothing was changed.\n{holder}')
            try:
                self.apps._sync_from_checkout(slug, work_dir, strict=True)
                if self.tracker.default_branch_head(project_id) != commit:
                    raise ReleaseError(f'{slug} got a new commit while its files were being copied. Run this again.')
                live_dir = self.work_dir(slug, config, None)
                if live_dir != work_dir and os.path.isdir(f'{live_dir}/node_modules'):
                    subprocess.run(['rsync', '-a', '--delete', f'{live_dir}/node_modules/',
                                    f'{work_dir}/node_modules/'], check=True)

                # The same build is promoted, so it is built with what the target it is for would get.
                ships_to = [t for t, s in config.targets.items() if s.get('promote_from') == target]
                seen_by = ships_to[0] if len(ships_to) == 1 else target
                stored = self.apps.stored_env(slug, mine, seen_by)
                env = {**os.environ, **stored, 'BUILD_SHA': commit}
                secrets = self._secrets(slug, mine, stored, work_dir)

                deployment_id = self.tracker.start_deployment(
                    project_id=project_id, target=target, work_dir=Path(work_dir), commit_hash=commit)
                if dry_run:
                    print(f'\n  [DRY RUN] Would build {commit} in {work_dir}: {mine.build_cmd}')
                    print(f"  Would upload it to {mine.worker_name} with {len(secrets)} secrets: {', '.join(sorted(secrets))}")
                    print(f"  Would {'give it all traffic at' if live else 'leave live traffic alone and show it at'} {address}")
                    self.tracker.complete_deployment(deployment_id, success=True, status='dry_run')
                    return AppDeployResult(True, time.time() - start, deployment_id)

                for name, cmd in (('Pre-deploy tests', None if skip_tests else mine.pre_deploy_test),
                                  ('Build', mine.build_cmd)):
                    if cmd:
                        print(f'  {name} ({cmd})...', flush=True)
                        code = subprocess.run(cmd, shell=True, env=env, cwd=work_dir).returncode
                        if code:
                            raise ReleaseError(f'{name} failed (exit {code}). Nothing was uploaded.')

                backend = self._backend(slug, config, target, env=env, cwd=work_dir)
                print(f'  Uploading {commit} with {len(secrets)} secrets...', flush=True)
                platform_id = backend.upload(commit, target, None if live else spec.get('alias', target), secrets)
                seen = json.dumps([stored, mine.build_cmd], sort_keys=True).encode()
                release = self._record(project_id, target, commit, config.platform, platform_id,
                                       hashlib.sha256(seen).hexdigest())
                db_utils.execute('UPDATE deployment_history SET release_id = ? WHERE id = ?',
                                 (release['id'], deployment_id))
                if live:
                    changed = True  # from here _point records the outcome and says what changed
                    with self._turn(slug, target):
                        self._point(slug, config, backend, target, release, 'standard', deployment_id)
                else:
                    problem = self._check(address, commit, mine.check_paths)
                    if problem:
                        raise ReleaseError(problem)
                    self.tracker.complete_deployment(deployment_id, success=True, duration_seconds=time.time() - start)
            finally:
                if fd is not None:
                    os.close(fd)
            print(f"\n  {target} has r{release['id']} ({commit})\n  {address}")
            if ships_to:
                print(f"  Try it, then: templedb deploy promote {slug} --to {ships_to[0]}")
            return AppDeployResult(True, time.time() - start, deployment_id)
        except (ReleaseError, subprocess.CalledProcessError) as e:
            message = str(e)
            if not changed:
                message += '\nNo live traffic was moved.'
            if deployment_id:
                db_utils.execute(
                    """UPDATE deployment_history SET status = 'failed', completed_at = CURRENT_TIMESTAMP,
                              error_message = ? WHERE id = ? AND status = 'in_progress'""", (message, deployment_id))
            return AppDeployResult(False, time.time() - start, deployment_id, message)

    @staticmethod
    def _secrets(slug, config, stored, work_dir) -> Dict[str, str]:
        """The stored values the server code names. NEXT_PUBLIC_* and static_env are built into the page."""
        names = _derive_worker_secrets(work_dir, project_slug=slug, work_dir_root_in_project=Path(work_dir).name)
        names |= set(config.worker_secrets) | set(config.worker_secrets_extra)
        return {n: stored[n] for n in names if stored.get(n) and n not in config.static_env
                and n != 'BUILD_SHA' and not n.startswith('NEXT_PUBLIC_')}

    def promote(self, slug: str, target: str = 'production', force: bool = False) -> dict:
        config = self.config(slug)
        spec = self._target(config, target)
        source = spec.get('promote_from')
        if spec['activate'] != 'live' or not source:
            raise ReleaseError(f"'{target}' does not accept a promote: it needs \"activate\": \"live\" and \"promote_from\"")
        self._target(config, source)
        if config.for_target(source).worker_name != config.for_target(target).worker_name:
            raise ReleaseError(f'{source} and {target} are different Workers, so the same build cannot serve both')
        project_id = self._project_id(slug)
        with self._turn(slug, target):
            staged = running(self.address(project_id, source))
            if not staged:
                raise ReleaseError(f'{source} is not answering. Run: templedb deploy project {slug} --target {source}')
            release = db_utils.query_one(
                """SELECT * FROM releases WHERE project_id = ? AND built_for = ? AND commit_hash = ? AND platform = ?
                    ORDER BY id DESC LIMIT 1""", (project_id, source, staged, config.platform))
            if not release:
                raise ReleaseError(f'{source} is running {staged}, which TempleDB did not upload. '
                                   f'Run: templedb deploy project {slug} --target {source}')
            backend = self._backend(slug, config, target)
            if backend.current() != release['platform_id'] and not force:
                live = running(self.address(project_id, target))
                here, there = self._place(project_id, staged), self._place(project_id, live)
                if here is None or there is None or here < there:
                    raise ReleaseError(f'{source} ({staged}) is not known to be as new as {target} ({live}), so this could '
                                       f'take work away. Stage the newest commit, or pass --force. Nothing was changed.')
            if not backend.exists(release['platform_id']):
                raise ReleaseError(f"r{release['id']} is no longer on the platform. Stage it again. Nothing was changed.")
            newer = self._commits_after(project_id, staged)
            if newer:
                print(f'  Note: {newer} commit(s) newer than {source} will not ship.')
            self._warn_migrations(project_id, target)
            return self._point(slug, config, backend, target, release, 'promote')

    def _warn_migrations(self, project_id: int, target: str) -> None:
        try:
            from migration_tracker import MigrationTracker
            pending = [s for s in MigrationTracker(db_utils).get_migration_statuses(project_id, target) if not s.applied]
        except Exception as e:
            print(f'  Note: could not check for pending migrations: {e}')
            return
        if pending:
            print(f'  Note: {len(pending)} migration(s) are not recorded as applied to {target}: '
                  + ', '.join(s.migration.file_path for s in pending[:3]))

    def rollback_plan(self, slug: str, target: str, to_release: Optional[int] = None) -> dict:
        """What a rollback would do. Changes nothing, so a person can be asked first."""
        config = self.config(slug)
        if self._target(config, target)['activate'] != 'live':
            raise ReleaseError(f"'{target}' takes no live traffic, so there is nothing to roll back")
        project_id = self._project_id(slug)
        backend = self._backend(slug, config, target)
        current = self._identify(backend, project_id, target, self.address(project_id, target),
                                 config.platform, backend.current())
        if to_release is None:
            last = db_utils.query_one(
                """SELECT * FROM deployment_history WHERE project_id = ? AND target_name = ? AND release_id IS NOT NULL
                    AND previous_release_id IS NOT NULL ORDER BY id DESC LIMIT 1""", (project_id, target))
            if last and current and last['status'] == 'failed' and last['previous_release_id'] == current['id']:
                raise ReleaseError(f"The last deployment failed before {target} changed: it still has r{current['id']} "
                                   f"({current['commit_hash']}). To go further back, name a release with --to-release.")
            # Rollbacks are left out, or a second rollback would undo the first.
            row = current and db_utils.query_one(
                """SELECT previous_release_id id FROM deployment_history
                    WHERE project_id = ? AND target_name = ? AND release_id = ? AND deployment_type <> 'rollback'
                      AND previous_release_id IS NOT NULL ORDER BY id DESC LIMIT 1""",
                (project_id, target, current['id']))
            if not row:
                raise ReleaseError(f'TempleDB did not record what {target} had before. Name one with --to-release: '
                                   f'templedb deploy releases {slug}')
            to_release = row['id']
        release = db_utils.query_one('SELECT * FROM releases WHERE id = ? AND project_id = ? AND platform = ?',
                                     (to_release, project_id, config.platform))
        if not release:
            raise ReleaseError(f'r{to_release} is not a release of {slug}')
        if current and current['id'] == release['id']:
            raise ReleaseError(f"{target} already has r{release['id']} ({release['commit_hash']})")
        if not backend.exists(release['platform_id']):
            raise ReleaseError(f"r{release['id']} is no longer on the platform, so it cannot be used again")
        return {'config': config, 'backend': backend, 'current': current, 'release': release}

    def rollback(self, slug: str, target: str, plan: dict) -> dict:
        with self._turn(slug, target):
            return self._point(slug, plan['config'], plan['backend'], target, plan['release'], 'rollback')

    def releases(self, slug: str, limit: int = 10) -> dict:
        """The newest releases, and which target has which according to the platform."""
        config, project_id = self.config(slug), self._project_id(slug)
        on, notes, at = {}, [], {}
        for target in config.targets or {}:
            if not config.activation(target):
                continue
            try:
                spec, address = self._target(config, target), self.address(project_id, target)
                if spec['activate'] == 'live':
                    backend = self._backend(slug, config, target)
                    row = self._identify(backend, project_id, target, address, config.platform, backend.current())
                else:
                    commit = running(address)
                    row = db_utils.query_one(
                        """SELECT * FROM releases WHERE project_id = ? AND built_for = ? AND commit_hash = ?
                            ORDER BY id DESC LIMIT 1""", (project_id, target, commit))
                    if commit and not row:
                        notes.append(f'{target} is running {commit}, which TempleDB did not upload')
                if not row:
                    notes.append(f'{target}: could not tell which release it has')
                    continue
                on.setdefault(row['id'], []).append(target)
                at[target] = row
                last = db_utils.query_one(
                    """SELECT release_id, status FROM deployment_history WHERE project_id = ? AND target_name = ?
                        AND release_id IS NOT NULL AND status IN ('success', 'failed') ORDER BY id DESC LIMIT 1""",
                    (project_id, target))
                if last and last['status'] == 'success' and last['release_id'] != row['id']:
                    notes.append(f"{target} has r{row['id']}, but the last deployment recorded here was "
                                 f"r{last['release_id']}: something else changed it")
            except ReleaseError as e:
                notes.append(f'{target}: {e}')
        rows = db_utils.query_all('SELECT * FROM releases WHERE project_id = ? ORDER BY id DESC LIMIT ?',
                                  (project_id, limit))
        rows += [r for r in at.values() if r['id'] not in {x['id'] for x in rows}]
        for row in {r['id']: r for r in at.values()}.values():
            behind = self._commits_after(project_id, row['commit_hash'])
            if behind:
                notes.append(f"{' and '.join(on[row['id']])}: {behind} commit(s) behind the newest")
        return {'releases': [{**r, 'on': on.get(r['id'], [])} for r in {r['id']: r for r in rows}.values()],
                'notes': notes}
