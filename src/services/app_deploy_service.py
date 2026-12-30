#!/usr/bin/env python3
"""
App Deploy Service - Deploy application projects (Cloudflare Workers, Vercel, etc.)

Replaces per-project bash deploy scripts by loading env vars and secrets
from the DB, injecting them into the subprocess environment, and running
the configured build + deploy commands.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional, Set

from services.base import BaseService
import db_utils


# Env-var reference patterns used by _derive_worker_secrets.
# JS/TS: process.env.NAME, process.env['NAME'], process.env["NAME"]
# Cloudflare Worker binding: env.NAME (only valid inside Worker handlers,
# but we grep everywhere — false positives are pruned by the intersect
# with TempleDB's known-secret store).
_ENV_REF_PATTERNS = [
    re.compile(r"process\.env\.([A-Z][A-Z0-9_]*)"),
    re.compile(r"""process\.env\[['"]([A-Z][A-Z0-9_]*)['"]\]"""),
    re.compile(r"\benv\.([A-Z][A-Z0-9_]*)"),
]
_SCAN_EXTENSIONS = {'.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'}
# tests and public never run on the server; tests name test-account passwords.
_SCAN_SKIP_DIRS = {'node_modules', '.next', '.open-next', 'dist', 'build', '.turbo', 'tests', 'public'}


def _derive_worker_secrets(
    work_dir: str,
    project_slug: Optional[str] = None,
    work_dir_root_in_project: Optional[str] = None,
) -> Set[str]:
    """Scan work_dir for env-var references, return the unique set of names.

    Walks source files under work_dir looking for `process.env.NAME` and
    `env.NAME` patterns. Skips node_modules and build artifacts.

    If `project_slug` is provided, only files that are `status='active'`
    in the project's DB record are scanned — even if stale copies of
    deleted files linger on disk (see materialize-doesn't-delete drift,
    task #13). `work_dir_root_in_project` is the subpath of the project
    that work_dir corresponds to (e.g. 'frontend' for bza), used to
    translate DB paths → on-disk paths.

    Deploy caller intersects the returned set with TempleDB's known-secret
    store to decide what to push to Cloudflare — false positives (e.g.
    `env.EXPORT_MAP` from unrelated JS) are naturally pruned by that
    intersect.

    Runtime-safe: never raises on unreadable files.
    """
    root = Path(work_dir)
    if not root.exists():
        return set()

    # Build the "allowed to scan" set. If we have a slug, ask the DB
    # for the authoritative active-file list. Otherwise walk the disk.
    active_paths: Optional[Set[Path]] = None
    if project_slug:
        try:
            rows = db_utils.query_all(
                """
                SELECT pf.file_path
                  FROM project_files pf
                  JOIN projects p ON p.id = pf.project_id
                 WHERE p.slug = ?
                   AND pf.status = 'active'
                """,
                (project_slug,),
            )
            prefix = (work_dir_root_in_project or '').strip('/')
            active_paths = set()
            for r in rows:
                fp = r['file_path']
                if prefix:
                    if not fp.startswith(prefix + '/'):
                        continue
                    rel = fp[len(prefix) + 1:]
                else:
                    rel = fp
                active_paths.add((root / rel).resolve())
        except Exception:
            # Fall back to full disk scan on any DB hiccup
            active_paths = None

    names: Set[str] = set()
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        if path.suffix not in _SCAN_EXTENSIONS:
            continue
        if any(part in _SCAN_SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if active_paths is not None and path.resolve() not in active_paths:
            continue
        try:
            text = path.read_text(encoding='utf-8', errors='ignore')
        except (OSError, UnicodeDecodeError):
            continue
        for pattern in _ENV_REF_PATTERNS:
            names.update(pattern.findall(text))
    return names


# Serialising deploys on the working directory.
#
# deploy() rsyncs `-a --delete` into config.working_dir and then builds with
# cwd set to it, so two deploys of one project overlap on one tree: the second
# one's sync deletes and rewrites the sources the first one is in the middle of
# building. The first then records `Build failed (exit 1)` against sources that
# build. bza's deployment_history rows 450, 455 and 459 are each that — a
# failure with a success 32-35 seconds behind it, on the same commit, nothing
# committed between the two starts.
#
# The second deploy is usually not a second person. In the two pairs where the
# caller is recorded, one session launched both ~70 seconds apart: a deploy,
# then a deliberate relaunch of a deploy it believed had died, because a
# backgrounded deploy killed at an agent turn boundary looks exactly like one
# that is still building. So this refuses rather than queueing. A caller who
# cannot tell "still running" from "dead" is asking a question, and naming the
# live holder answers it; waiting in line would defer the same confusion and
# then deploy twice.
#
# flock on an open fd rather than a pidfile, because what kills deploys here is
# a signal rather than a clean exit: the kernel drops the lock when the process
# dies, so a killed deploy leaves nothing to clean up and no stale lock can
# wedge releases shut. The lock file is never unlinked, which is the other half
# of that — unlinking races a third process into a fresh inode that nobody else
# is locking.
#
# Keyed on the working directory rather than the project or the target, because
# the tree is the thing being rewritten: every config written so far gives
# production and staging the same working_dir, so they have to take turns.


def _work_dir_lock_path(project_slug: str, work_dir: str) -> Path:
    """Lock file path for a working directory.

    The slug is in the name only so a human can find the file; the digest of
    the resolved path is what makes it unique, since the directory is the
    resource being serialised.

    A literal /tmp and not tempfile.gettempdir(), which honours $TMPDIR: two
    callers with different TMPDIRs would then lock different files and never
    see each other, and a lock only the callers who happen to agree on its
    path can see is not a lock. nix-shell sets a private TMPDIR, so that is a
    live difference on this host rather than a hypothetical one. scripts/
    deploy.sh in bza hard-codes /tmp/bza-deploy.lock for the same reason.
    """
    digest = hashlib.sha256(os.path.realpath(work_dir).encode()).hexdigest()[:12]
    return Path('/tmp') / f"templedb-deploy-{project_slug}-{digest}.lock"


def _fhs_work_dir(project_slug: str) -> Path:
    """The FHS deploy working directory for a project.

    Deploys build here rather than in the materialized checkout, because the
    checkout is not a place a build can run: lock_checkout() chmods every file
    under it to 0444, untracked ones included, so a build there fails on its
    own toolchain rather than on anything it compiled. woofs_projects
    deployment 476 (2026-12-01) is that failure — exit 126 out of
    node_modules/.bin/webpack, "Permission denied" — and its dist/ was
    unwritable behind it for the same reason.
    """
    return (
        Path(os.path.expanduser("~")) / ".local" / "share" / "templedb"
        / "fhs-deployments" / project_slug / "working"
    )


def _resolve_work_dir(project_slug: str, working_dir: str) -> str:
    """Absolute directory to build in, for a configured working_dir.

    An absolute working_dir is taken as written — that is how every deploy
    config that names one (bza's '…/fhs-deployments/bza/working/frontend')
    already works, and it stays the escape hatch for a tree TempleDB does not
    manage.

    A relative one means a subpath *of the project*, and is resolved against
    the project's FHS working dir. It used to resolve against the caller's
    cwd, which is a different thing entirely: woofs_projects was configured
    `working_dir: "."`, so `templedb deploy project` built wherever it was
    invoked from, and invoked from the checkout — the obvious place to run it
    — it built inside the read-only tree and died exit 126. cwd is not a
    deploy input; two callers in different directories must not build two
    different trees from one config.
    """
    if os.path.isabs(os.path.expanduser(working_dir)):
        return os.path.expanduser(working_dir)
    return os.path.normpath(
        os.path.join(str(_fhs_work_dir(project_slug)), working_dir)
    )


@dataclass
class AppDeployConfig:
    """Deploy configuration stored in projects.deployment_config JSON."""
    platform: str                     # cloudflare-workers, vercel, docker, custom
    working_dir: str                  # abs path, or a subpath of the project's FHS working dir (see _resolve_work_dir)
    build_cmd: str                    # e.g. "npm run build:cf"
    deploy_cmd: str                   # e.g. "npx wrangler deploy"
    pre_deploy_test: Optional[str] = None   # e.g. "templedb test bza --production"
    post_deploy_secrets_cmd: Optional[str] = None  # e.g. "npx wrangler secret:bulk"
    env_projects: List[str] = field(default_factory=list)  # sibling projects to source vars from
    static_env: Dict[str, str] = field(default_factory=dict)  # extra env vars to inject
    worker_secrets: List[str] = field(default_factory=list)  # DEPRECATED (kept for backwards compat): secrets are now derived from code by default. See worker_secrets_extra.
    worker_secrets_extra: List[str] = field(default_factory=list)  # secrets not detectable via code scan (build scripts, dynamic lookups). Merged into the derived set.
    worker_name: Optional[str] = None  # e.g. "aireadalong" for wrangler --name
    targets: Optional[Dict[str, dict]] = None  # targets these commands deploy to; None means production only
    check_paths: List[str] = field(default_factory=lambda: ['/'])  # pages that must answer 200 after a release

    # What a target may set for itself. static_env is merged, the rest replace.
    PER_TARGET = ('build_cmd', 'deploy_cmd', 'worker_name', 'pre_deploy_test', 'check_paths')

    def for_target(self, target: Optional[str]) -> 'AppDeployConfig':
        own = (self.targets or {}).get(target) or {}
        return replace(self, static_env={**self.static_env, **own.get('static_env', {})},
                       **{k: own[k] for k in self.PER_TARGET if k in own})

    def activation(self, target: Optional[str]) -> Optional[str]:
        """'preview' or 'live' for a target with releases (services/release_service.py)."""
        return ((self.targets or {}).get(target) or {}).get('activate')

    def refuse_target(self, target: str) -> Optional[str]:
        """Why this config cannot deploy to `target`, or None if it can.

        deploy_cmd and worker_name are one set per project, so an undeclared
        target used to go wherever they point: `deploy project bza --target
        staging` released to production.
        """
        known = ['production'] if self.targets is None else sorted(self.targets)
        if target in known:
            return None
        return (f"'{target}' is not a configured target (configured: {', '.join(known) or 'none'}). "
                f"Nothing was run. Declare it under \"targets\" in the app deploy config, once the "
                f"deploy command really goes there.")

    @classmethod
    def from_dict(cls, d: dict) -> 'AppDeployConfig':
        return cls(
            platform=d.get('platform', 'custom'),
            working_dir=d['working_dir'],
            build_cmd=d['build_cmd'],
            deploy_cmd=d['deploy_cmd'],
            pre_deploy_test=d.get('pre_deploy_test'),
            post_deploy_secrets_cmd=d.get('post_deploy_secrets_cmd'),
            env_projects=d.get('env_projects', []),
            static_env=d.get('static_env', {}),
            worker_secrets=d.get('worker_secrets', []),
            worker_secrets_extra=d.get('worker_secrets_extra', []),
            worker_name=d.get('worker_name'),
            targets=d.get('targets'),
            check_paths=d.get('check_paths') or ['/'],
        )

    def to_dict(self) -> dict:
        return {
            'platform': self.platform,
            'working_dir': self.working_dir,
            'build_cmd': self.build_cmd,
            'deploy_cmd': self.deploy_cmd,
            'pre_deploy_test': self.pre_deploy_test,
            'post_deploy_secrets_cmd': self.post_deploy_secrets_cmd,
            'env_projects': self.env_projects,
            'static_env': self.static_env,
            'worker_secrets': self.worker_secrets,
            'worker_secrets_extra': self.worker_secrets_extra,
            'worker_name': self.worker_name,
            **({} if self.targets is None else {'targets': self.targets}),
            **({} if self.check_paths == ['/'] else {'check_paths': self.check_paths}),
        }


@dataclass
class AppDeployResult:
    success: bool
    duration_seconds: float
    deployment_id: Optional[int] = None
    error: Optional[str] = None


class AppDeployService(BaseService):
    """
    Deploys application projects using DB-stored configuration.

    Replaces bash deploy scripts by:
    1. Loading deploy config from projects.deployment_config JSON
    2. Building env from project vars + secrets (no subprocess shelling out)
    3. Running build and deploy commands with injected env
    4. Recording results in deployment_history
    """

    def get_config(self, project_slug: str) -> Optional[AppDeployConfig]:
        """Load deploy config from DB."""
        row = db_utils.query_one(
            "SELECT id, deployment_config FROM projects WHERE slug = ?",
            (project_slug,)
        )
        if not row or not row['deployment_config']:
            return None
        try:
            raw = json.loads(row['deployment_config'])
            # app_deploy key holds our config, separate from legacy deployment_config
            app_cfg = raw.get('app_deploy')
            if not app_cfg:
                return None
            return AppDeployConfig.from_dict(app_cfg)
        except (json.JSONDecodeError, KeyError):
            return None

    def set_config(self, project_slug: str, config: AppDeployConfig) -> None:
        """Save deploy config to DB."""
        row = db_utils.query_one(
            "SELECT id, deployment_config FROM projects WHERE slug = ?",
            (project_slug,)
        )
        if not row:
            from error_handler import ResourceNotFoundError
            raise ResourceNotFoundError(f"Project '{project_slug}' not found")

        existing = {}
        if row['deployment_config']:
            try:
                existing = json.loads(row['deployment_config'])
            except json.JSONDecodeError:
                pass
        existing['app_deploy'] = config.to_dict()
        db_utils.execute(
            "UPDATE projects SET deployment_config = ? WHERE slug = ?",
            (json.dumps(existing), project_slug)
        )

    def build_env(self, project_slug: str, config: AppDeployConfig,
                  target: str = 'default') -> Dict[str, str]:
        """
        Build environment dict from project vars + secrets + sibling projects.

        This replaces the bash _source_vars/_source_secrets pattern with
        direct DB queries — no subprocess, no dotenv parsing, no silent failures.
        """
        stored, defaults = self._load_env(project_slug, config, target)
        return {**defaults, **os.environ, **stored}

    def stored_env(self, project_slug: str, config: AppDeployConfig, target: str) -> Dict[str, str]:
        """Only what TempleDB holds, without this process's own environment."""
        stored, defaults = self._load_env(project_slug, config, target)
        return {**defaults, **stored}

    def _load_env(self, project_slug: str, config: AppDeployConfig, target: str) -> tuple:
        env: Dict[str, str] = {}
        defaults: Dict[str, str] = {}  # global vars: anything else outranks them

        # Helper: load vars for a project slug
        def _load_vars(slug: str):
            proj = db_utils.query_one(
                "SELECT id FROM projects WHERE slug = ?", (slug,)
            )
            if not proj:
                self.logger.warning(f"Project '{slug}' not found, skipping vars")
                return

            # Global vars (lowest priority)
            rows = db_utils.query_all("""
                SELECT var_name, var_value FROM environment_variables
                WHERE scope_type = 'global' AND scope_id IS NULL
            """)
            for row in rows:
                name = _strip_target(row['var_name'])
                if name and '.' not in name and ':' not in row['var_name']:
                    defaults.setdefault(name, row['var_value'] or '')

            # Project vars
            rows = db_utils.query_all("""
                SELECT var_name, var_value FROM environment_variables
                WHERE scope_type = 'project' AND scope_id = ?
            """, (proj['id'],))
            for row in rows:
                raw_name = row['var_name']
                if '.' in raw_name:
                    continue  # skip dotted names
                t, name = _parse_target(raw_name)
                if t == 'default' or t == target:
                    env[name] = row['var_value'] or ''

        # Helper: load secrets for a project slug
        def _load_secrets(slug: str):
            proj = db_utils.query_one(
                "SELECT id FROM projects WHERE slug = ?", (slug,)
            )
            if not proj:
                return
            rows = db_utils.query_all("""
                SELECT sb.secret_name, sb.secret_blob
                FROM project_secret_blobs psb
                JOIN secret_blobs sb ON psb.secret_blob_id = sb.id
                WHERE psb.project_id = ?
                  AND sb.content_type = 'application/text'
            """, (proj['id'],))
            for row in rows:
                try:
                    name = row['secret_name']
                    if '.' in name:
                        continue
                    plaintext = _age_decrypt(row['secret_blob']).decode('utf-8')
                    env[name] = plaintext  # secrets override vars
                except Exception:
                    self.logger.warning(f"Failed to decrypt {row['secret_name']}")

        # Load primary project
        _load_vars(project_slug)
        _load_secrets(project_slug)

        # Load sibling projects (for shared credentials)
        for sibling in config.env_projects:
            _load_vars(sibling)
            _load_secrets(sibling)

        # Static env overrides (from config)
        env.update(config.static_env)

        return env, defaults

    def _sync_from_checkout(self, project_slug: str, work_dir: str, strict: bool = False) -> None:
        """Sync source files from the materialized checkout to the deploy working dir.

        First materializes from DB to ensure the checkout is current, then
        rsyncs source files (excluding node_modules, build artifacts, etc.)
        into the FHS deploy working directory.

        strict raises where the default warns and builds what is there: a
        release is recorded as a commit, so it must be that commit.
        """
        def problem(message):
            if strict:
                from services.release_service import ReleaseError
                raise ReleaseError(message)
            self.logger.warning(message)

        real_home = Path(os.path.expanduser("~"))
        checkout_base = real_home / ".config" / "templedb" / "checkouts" / project_slug
        if not checkout_base.exists():
            if strict:
                problem(f"No checkout found at {checkout_base}. Publish first: templedb publish run {project_slug}")
            self.logger.info(f"No checkout found at {checkout_base}, skipping sync")
            return

        # Materialize from DB to ensure checkout has latest committed files
        try:
            from services.system_service import SystemService
            sys_svc = SystemService()
            sys_svc.materialize_from_db(project_slug, force=True)
        except Exception as e:
            problem(f"Materialize failed, syncing from existing checkout: {e}")

        # Determine source dir: if work_dir ends with a subdir (e.g. /frontend),
        # sync from the corresponding subdir of the checkout
        work_path = Path(work_dir)
        # The FHS deploy path pattern is:
        #   ~/.local/share/templedb/fhs-deployments/{slug}/{working or a target}[/subdir]
        fhs_base = _fhs_work_dir(project_slug).parent
        if work_path != fhs_base and work_path.is_relative_to(fhs_base):
            src_dir = checkout_base.joinpath(*work_path.relative_to(fhs_base).parts[1:])
        else:
            src_dir = checkout_base

        if not src_dir.exists():
            problem(f"Source dir {src_dir} not found, skipping sync")
            return

        # rsync source files, excluding build artifacts and deps
        cmd = [
            "rsync", "-a", "--delete",
            "--exclude", "node_modules",
            "--exclude", ".next",
            "--exclude", ".open-next",
            "--exclude", ".wrangler",
            f"{src_dir}/", f"{work_dir}/",
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            self.logger.info(f"Synced {src_dir} → {work_dir}")
        except subprocess.CalledProcessError as e:
            problem(f"rsync failed: {e.stderr}")

    def _acquire_work_dir_lock(self, project_slug: str, work_dir: str,
                               target: str) -> tuple:
        """Take the working-directory lock without waiting. See the note above
        _work_dir_lock_path for why this refuses instead of queueing.

        Returns (fd, holder). A non-empty `holder` means another deploy is in
        flight and describes it — refuse in that case. Otherwise the lock is
        held for as long as `fd` stays open, and `fd` is None in the one case
        where the lock file itself could not be used.

        That last case is deliberate: a lock we cannot take must not become a
        deploy we cannot run. An unwritable TMPDIR says nothing about whether
        this release is safe, and failing closed on it would wedge every deploy
        on the host for a reason nobody would think to look for. It restores
        the old unguarded behaviour and warns that it has.
        """
        path = _work_dir_lock_path(project_slug, work_dir)
        try:
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as e:
            self.logger.warning(
                f"Could not open deploy lock {path} ({e}); proceeding unguarded"
            )
            return None, ''

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Held. Read the holder's own description out of the file so the
            # refusal can name it; an empty read is survivable, since the lock
            # being held is the fact that matters.
            try:
                holder = os.pread(fd, 4096, 0).decode('utf-8', 'replace').strip()
            except OSError:
                holder = ''
            os.close(fd)
            return None, holder or f"holder did not describe itself in {path}"
        except OSError as e:
            self.logger.warning(
                f"Could not lock {path} ({e}); proceeding unguarded"
            )
            os.close(fd)
            return None, ''

        # Describe ourselves for whoever gets refused next. Truncate first, so
        # a short line cannot leave the tail of a longer previous holder behind
        # it and misreport a dead pid. argv is recorded because
        # deployment_history has nowhere to put it: every bza row reads
        # triggered_by=manual, deployed_by=zach, including rows from a detached
        # script nobody was watching, so the refusal message is currently the
        # only place a caller is named at all.
        info = (
            f"holder: pid {os.getpid()}, slug {project_slug}, target {target},"
            f" started {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
            f"work_dir: {work_dir}\n"
            f"cmd: {' '.join(sys.argv)}\n"
        )
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, info.encode('utf-8'), 0)
        except OSError:
            pass  # the lock is the point; the description is a courtesy

        return fd, ''

    def deploy(self, project_slug: str, target: str = 'production',
               dry_run: bool = False, skip_tests: bool = False) -> AppDeployResult:
        """
        Full deploy pipeline: load config → build env → test → build → deploy → record.

        This wrapper exists only to hold the working-directory lock across the
        whole pipeline; _deploy_locked is the pipeline. dry_run is inside the
        lock too, and that is not caution: a dry run still runs
        _sync_from_checkout before it decides to do nothing, so it rewrites a
        tree a live build may be reading.

        A refused deploy records nothing in deployment_history. It did no work,
        and a row for it would read as a deploy that failed — which is the one
        signal those rows exist to carry.
        """
        start = time.time()
        config = self.get_config(project_slug)
        if not config:
            return AppDeployResult(
                success=False,
                duration_seconds=time.time() - start,
                error=f"No app_deploy config found for '{project_slug}'. "
                      f"Set it with: templedb deploy project {project_slug} --init"
            )
        refusal = config.refuse_target(target)
        if refusal:
            return AppDeployResult(success=False, duration_seconds=time.time() - start,
                                   error=refusal)
        if config.activation(target):
            from services.release_service import ReleaseService
            return ReleaseService().deploy(project_slug, target, dry_run=dry_run, skip_tests=skip_tests)
        config = config.for_target(target)

        work_dir = _resolve_work_dir(project_slug, config.working_dir)
        if not os.path.isdir(work_dir):
            # A derived path is ours to create: it is the FHS working dir, it
            # does not exist until a first deploy puts it there, and
            # _sync_from_checkout is what fills it. Refusing here would make
            # the first deploy of every project fail on a directory TempleDB
            # itself owns. An absolute path the config named is a different
            # promise — if that tree is missing, the config is wrong, and
            # silently creating an empty one would build nothing and ship it.
            if os.path.isabs(os.path.expanduser(config.working_dir)):
                return AppDeployResult(
                    success=False,
                    duration_seconds=time.time() - start,
                    error=f"Working directory not found: {work_dir}"
                )
            try:
                os.makedirs(work_dir, exist_ok=True)
            except OSError as e:
                return AppDeployResult(
                    success=False,
                    duration_seconds=time.time() - start,
                    error=f"Could not create working directory {work_dir}: {e}"
                )

        fd, holder = self._acquire_work_dir_lock(project_slug, work_dir, target)
        if holder:
            return AppDeployResult(
                success=False,
                duration_seconds=time.time() - start,
                error=(
                    f"A deploy is already in flight on {work_dir} — refusing to "
                    f"start a second one. Deploying over it is what turns a good "
                    f"build into 'Build failed (exit 1)'. Wait for it, or watch "
                    f"its log.\n{holder}"
                ),
            )
        try:
            return self._deploy_locked(
                project_slug, config, target, dry_run, skip_tests, work_dir
            )
        finally:
            # Releases the lock. The kernel would do it at process exit anyway,
            # but this process may deploy again: flock conflicts with itself
            # across two open file descriptions, so a leaked fd would refuse
            # the next sequential deploy in the same process.
            if fd is not None:
                os.close(fd)

    def _deploy_locked(self, project_slug: str, config: AppDeployConfig,
                       target: str, dry_run: bool, skip_tests: bool,
                       work_dir: Optional[str] = None) -> AppDeployResult:
        """The deploy pipeline. Call it through deploy(), which holds the
        working-directory lock for the length of it.

        work_dir comes from the caller because deploy() resolved it to take
        the lock, and the lock is keyed on the resolved path: re-deriving it
        here would be a second chance to disagree about which tree is locked.
        """
        from services.deployment_tracking_service import DeploymentTrackingService

        start = time.time()
        if work_dir is None:
            work_dir = _resolve_work_dir(project_slug, config.working_dir)

        # Sync source files from materialized checkout to deploy working dir.
        # The checkout is the source of truth (materialized from DB); the FHS
        # working dir may be stale from a previous deploy.
        self._sync_from_checkout(project_slug, work_dir)

        # Get project ID for tracking
        proj = db_utils.query_one(
            "SELECT id FROM projects WHERE slug = ?", (project_slug,)
        )

        # Start tracking
        tracker = DeploymentTrackingService()
        deployment_id = tracker.start_deployment(
            project_id=proj['id'],
            target=target,
            work_dir=Path(work_dir),
            commit_hash=tracker.default_branch_head(proj['id']),
        )

        # Build environment
        self.logger.info("Loading env vars and secrets from DB...")
        print(f"  Loading env vars and secrets from DB...")
        env = self.build_env(project_slug, config, target)

        if dry_run:
            print(f"\n  [DRY RUN] Would deploy {project_slug} ({config.platform})")
            print(f"  Working dir: {work_dir}")
            print(f"  Build: {config.build_cmd}")
            print(f"  Deploy: {config.deploy_cmd}")
            print(f"  Env vars loaded: {len(env) - len(os.environ)} project-specific")
            tracker.complete_deployment(deployment_id, success=True, status='dry_run')
            return AppDeployResult(
                success=True,
                duration_seconds=time.time() - start,
                deployment_id=deployment_id,
            )

        # Pre-deploy tests
        if config.pre_deploy_test and not skip_tests:
            print(f"  Running pre-deploy tests...")
            test_result = subprocess.run(
                config.pre_deploy_test, shell=True, env=env, cwd=work_dir,
            )
            if test_result.returncode != 0:
                duration = time.time() - start
                tracker.complete_deployment(
                    deployment_id, success=False,
                    duration_seconds=duration,
                    notes="Pre-deploy tests failed",
                )
                return AppDeployResult(
                    success=False,
                    duration_seconds=duration,
                    deployment_id=deployment_id,
                    error="Pre-deploy tests failed",
                )
            print(f"  Tests passed.")

        # Build
        print(f"  Building ({config.build_cmd})...")
        build_result = subprocess.run(
            config.build_cmd, shell=True, env=env, cwd=work_dir,
        )
        if build_result.returncode != 0:
            duration = time.time() - start
            tracker.complete_deployment(
                deployment_id, success=False,
                duration_seconds=duration,
                notes=f"Build failed (exit {build_result.returncode})",
            )
            return AppDeployResult(
                success=False,
                duration_seconds=duration,
                deployment_id=deployment_id,
                error=f"Build failed (exit {build_result.returncode})",
            )

        # Deploy
        print(f"  Deploying ({config.deploy_cmd})...")
        deploy_result = subprocess.run(
            config.deploy_cmd, shell=True, env=env, cwd=work_dir,
        )
        if deploy_result.returncode != 0:
            duration = time.time() - start
            tracker.complete_deployment(
                deployment_id, success=False,
                duration_seconds=duration,
                notes=f"Deploy failed (exit {deploy_result.returncode})",
            )
            return AppDeployResult(
                success=False,
                duration_seconds=duration,
                deployment_id=deployment_id,
                error=f"Deploy failed (exit {deploy_result.returncode})",
            )

        # Post-deploy: push secrets to platform
        if config.post_deploy_secrets_cmd:
            print(f"  Pushing platform secrets...")
            subprocess.run(
                config.post_deploy_secrets_cmd, shell=True, env=env, cwd=work_dir,
            )
        elif config.platform == 'cloudflare-workers':
            # Resolve secret set:
            #   derived from `process.env.*` / `env.*` in the worker code,
            #     scoped to files that are status='active' in the project DB
            #     (so stale on-disk copies of deleted files don't
            #     contaminate the derive — see task #13)
            #   ∪ worker_secrets_extra (dynamic-lookup escape hatch)
            #   ∪ worker_secrets (legacy field, deprecated but honoured)
            #   ∩ env (things TempleDB actually has a value for)
            #
            # The working_dir root within the project is typically 'frontend'
            # (Next.js under bza). Infer it from the working_dir tail.
            wd_tail = Path(work_dir).name  # e.g. 'frontend'
            derived = _derive_worker_secrets(
                work_dir,
                project_slug=project_slug,
                work_dir_root_in_project=wd_tail,
            )
            extras = set(config.worker_secrets_extra) | set(config.worker_secrets)
            requested = derived | extras
            available = {n for n in requested if env.get(n)}
            missing = requested - available - set(config.static_env.keys())

            if not available:
                if missing:
                    print(f"  ⚠  No worker secrets pushed (none have values). Missing: {sorted(missing)}")
            else:
                print(f"  Pushing worker secrets to Cloudflare...")
                for secret_name in sorted(available):
                    val = env.get(secret_name, '')
                    cmd = ['npx', 'wrangler', 'secret', 'put', secret_name]
                    if config.worker_name:
                        cmd.extend(['--name', config.worker_name])
                    subprocess.run(
                        cmd, input=val.encode(), env=env, cwd=work_dir,
                        capture_output=True,
                    )

                # Transparency: show the diff vs the legacy manual list, so a
                # dead entry that used to be pushed but isn't referenced by the
                # code anymore is visible.
                summary = f"  Pushed {len(available)} secrets"
                if derived and not extras:
                    summary += f" (all derived from code scan)"
                elif derived and extras:
                    summary += f" ({len(derived & available)} derived, {len(extras & available)} from *_extra)"
                elif extras:
                    summary += f" (all from *_extra; code scan found none)"
                print(summary + ".")

                if missing:
                    print(f"  ⚠  Referenced but no value in TempleDB env: {sorted(missing)}")
                stale = set(config.worker_secrets) - derived - set(config.worker_secrets_extra)
                if stale:
                    print(f"  ℹ  Legacy worker_secrets entries no longer found in code (consider removing): {sorted(stale)}")

        duration = time.time() - start
        tracker.complete_deployment(
            deployment_id, success=True, duration_seconds=duration,
        )
        return AppDeployResult(
            success=True,
            duration_seconds=duration,
            deployment_id=deployment_id,
        )


def _strip_target(var_name: str) -> Optional[str]:
    """Strip target prefix from var name, returning just the name."""
    if ':' in var_name:
        return None  # scoped var, handle separately
    return var_name


def _parse_target(var_name: str) -> tuple:
    """Parse 'target:NAME' → (target, NAME) or plain 'NAME' → ('default', NAME)."""
    if ':' in var_name:
        parts = var_name.split(':', 1)
        return parts[0], parts[1]
    return 'default', var_name


def _age_decrypt(blob: bytes) -> bytes:
    """Decrypt an age-encrypted blob using any available key file."""
    import subprocess
    key_file_candidates = [
        os.environ.get("TEMPLEDB_AGE_KEY_FILE"),
        os.environ.get("SOPS_AGE_KEY_FILE"),
        os.path.expanduser("~/.config/sops/age/keys.txt"),
        os.path.expanduser("~/.age/key.txt"),
        os.path.expanduser("~/.config/age-plugin-yubikey/identities.txt"),
    ]
    available = [kf for kf in key_file_candidates if kf and os.path.exists(kf)]
    if not available:
        raise RuntimeError("No age key files found")

    cmd = ["age", "-d"]
    for kf in available:
        cmd.extend(["-i", kf])

    data = blob if isinstance(blob, bytes) else blob.encode()
    result = subprocess.run(cmd, input=data, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"age decrypt failed: {result.stderr.decode()}")
    return result.stdout
