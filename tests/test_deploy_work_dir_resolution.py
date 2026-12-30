#!/usr/bin/env python3
"""A deploy's working directory must not depend on the caller's cwd.

`AppDeployService.deploy` took `config.working_dir` as given and passed it
straight to `subprocess.run(cwd=...)`. For an absolute path that is what you
want. For a relative one it silently meant "wherever this process happens to
be", and woofs_projects was configured `working_dir: "."`.

So `templedb deploy project woofs_projects` built in whatever directory it was
invoked from — and the obvious directory to invoke it from is the project's
materialized checkout, which is the one place a build cannot run:
lock_checkout() chmods every file under a checkout to 0444, untracked ones
included, so `npm run build` there died exit 126 out of
node_modules/.bin/webpack ("Permission denied") with an unwritable dist/
behind it. Deployment 476 on 2026-12-01. The same config deployed fine for
months from a different cwd, which is the part that makes this worth a test:
nothing about the config changed, and nothing about it was wrong to read.

What matters here and is easy to regress:

  - a relative working_dir resolves under the project's FHS working dir, never
    under os.getcwd(). Two callers in different directories must not build two
    different trees from one config.
  - '.' means the FHS working dir itself, not a './' suffix on it. The lock is
    keyed on sha256(realpath(work_dir)), so a path that differs only
    cosmetically locks a different file and two deploys stop seeing each other.
  - an absolute working_dir is still honoured verbatim. bza names one
    ('…/fhs-deployments/bza/working/frontend') and a deploy that quietly
    retargeted it would build the wrong subtree.
  - deploy() creates a derived working dir but refuses a missing absolute one.
    The FHS dir does not exist until a first deploy, and _sync_from_checkout
    is what fills it; an absolute path that is missing means the config is
    wrong, and building an empty tree would ship nothing successfully.
  - _deploy_locked must build in the tree deploy() locked. It used to re-read
    config.working_dir, which is a second chance to disagree with the lock.
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))

from services.app_deploy_service import (  # noqa: E402
    _fhs_work_dir,
    _resolve_work_dir,
)

SLUG = 'resolvetest'


def _fhs(slug=SLUG):
    return str(_fhs_work_dir(slug))


def test_fhs_work_dir_is_under_the_real_home():
    """Not $HOME-at-import-time, and not relative to anything."""
    d = _fhs_work_dir(SLUG)
    assert d.is_absolute()
    assert d == (
        Path(os.path.expanduser("~")) / ".local" / "share" / "templedb"
        / "fhs-deployments" / SLUG / "working"
    )


def test_dot_resolves_to_the_fhs_working_dir(tmp_path, monkeypatch):
    """The woofs_projects case: '.' is the project's working dir, not cwd."""
    monkeypatch.chdir(tmp_path)
    assert _resolve_work_dir(SLUG, '.') == _fhs()


def test_dot_is_normalised_not_suffixed():
    """'.' must not survive into the path.

    The deploy lock is keyed on sha256(realpath(work_dir)), and realpath would
    paper over a trailing '/.' — but deployment_history, the refusal message
    and the progress line all print this string, and two spellings of one
    directory read as two directories.
    """
    resolved = _resolve_work_dir(SLUG, '.')
    assert not resolved.endswith('/.')
    assert not resolved.endswith('/')
    assert resolved == os.path.normpath(resolved)


def test_relative_subdir_resolves_under_the_fhs_working_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _resolve_work_dir(SLUG, 'frontend') == os.path.join(_fhs(), 'frontend')
    assert _resolve_work_dir(SLUG, './shopUI') == os.path.join(_fhs(), 'shopUI')
    assert _resolve_work_dir(SLUG, 'a/b') == os.path.join(_fhs(), 'a', 'b')


def test_resolution_ignores_cwd_entirely(tmp_path):
    """Same config, two cwds, one answer."""
    one = tmp_path / 'one'
    two = tmp_path / 'two'
    one.mkdir()
    two.mkdir()

    results = []
    for d in (one, two):
        cwd = os.getcwd()
        os.chdir(d)
        try:
            results.append(_resolve_work_dir(SLUG, '.'))
        finally:
            os.chdir(cwd)

    assert results[0] == results[1] == _fhs()
    assert str(tmp_path) not in results[0]


def test_absolute_working_dir_is_honoured_verbatim():
    """bza's config names one; retargeting it would build the wrong subtree."""
    abs_dir = '/home/zach/.local/share/templedb/fhs-deployments/bza/working/frontend'
    assert _resolve_work_dir('bza', abs_dir) == abs_dir


def test_tilde_working_dir_is_absolute_after_expansion():
    """'~/x' is absolute to a human, so it must not land under the FHS dir."""
    resolved = _resolve_work_dir(SLUG, '~/somewhere')
    assert resolved == os.path.join(os.path.expanduser('~'), 'somewhere')
    assert 'fhs-deployments' not in resolved


def test_project_slug_scopes_the_derived_path():
    assert _resolve_work_dir('a', '.') != _resolve_work_dir('b', '.')


class _Tracker:
    """Stand-in for DeploymentTrackingService; records nothing useful."""

    def default_branch_head(self, project_id):
        return "ABCD1234"

    def start_deployment(self, **kw):
        return 1

    def complete_deployment(self, *a, **kw):
        return None


def test_missing_absolute_working_dir_is_refused(tmp_path):
    """An absolute path that does not exist means the config is wrong."""
    from services.app_deploy_service import AppDeployConfig, AppDeployService

    missing = tmp_path / 'nope'
    svc = AppDeployService()
    svc.get_config = lambda slug: AppDeployConfig(
        platform='custom', working_dir=str(missing),
        build_cmd='true', deploy_cmd='true', targets={'staging': {}},
    )

    result = svc.deploy(SLUG, target='staging')
    assert not result.success
    assert 'Working directory not found' in result.error
    assert not missing.exists()
    # Refused before any work: no deployment_history row, same contract as the
    # lock refusal in test_deploy_work_dir_lock.py.
    assert result.deployment_id is None


def test_derived_working_dir_is_created(tmp_path, monkeypatch):
    """The first deploy of a project must not fail on TempleDB's own directory."""
    import services.app_deploy_service as mod
    from services.app_deploy_service import AppDeployConfig, AppDeployService

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.chdir(tmp_path)

    slug = 'freshproject'
    expected = _fhs_work_dir(slug)
    assert not expected.exists()

    svc = AppDeployService()
    svc.get_config = lambda s: AppDeployConfig(
        platform='custom', working_dir='.',
        build_cmd='true', deploy_cmd='true', targets={'staging': {}},
    )
    # Everything past the directory check is out of scope here.
    monkeypatch.setattr(svc, '_deploy_locked',
                        lambda *a, **kw: mod.AppDeployResult(
                            success=True, duration_seconds=0.0))

    result = svc.deploy(slug, target='staging')
    assert result.success
    assert expected.is_dir()


def test_deploy_locked_builds_in_the_tree_deploy_locked_on(tmp_path, monkeypatch):
    """The path deploy() resolved and locked is the path the build runs in."""
    import services.app_deploy_service as mod
    from services.app_deploy_service import AppDeployConfig, AppDeployService

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.chdir(tmp_path)

    slug = 'lockedtree'
    svc = AppDeployService()
    svc.get_config = lambda s: AppDeployConfig(
        platform='custom', working_dir='.',
        build_cmd='true', deploy_cmd='true', targets={'staging': {}},
    )

    locked = []
    real_lock = svc._acquire_work_dir_lock

    def recording_lock(project_slug, work_dir, target):
        locked.append(work_dir)
        return real_lock(project_slug, work_dir, target)

    monkeypatch.setattr(svc, '_acquire_work_dir_lock', recording_lock)

    built = []
    monkeypatch.setattr(
        svc, '_deploy_locked',
        lambda project_slug, config, target, dry_run, skip_tests, work_dir=None:
            (built.append(work_dir),
             mod.AppDeployResult(success=True, duration_seconds=0.0))[1],
    )

    svc.deploy(slug, target='staging')

    assert built == locked == [str(_fhs_work_dir(slug))]

    # And the lock file for that path, so a second deploy would contend with
    # the first rather than silently picking another tree.
    try:
        mod._work_dir_lock_path(slug, built[0]).unlink()
    except OSError:
        pass


def test_deploy_locked_still_resolves_when_called_directly(tmp_path, monkeypatch):
    """The work_dir argument defaults rather than being required.

    _deploy_locked is private, but a caller that reaches it without going
    through deploy() must not build in cwd either.
    """
    monkeypatch.chdir(tmp_path)
    from services.app_deploy_service import AppDeployConfig, AppDeployService

    svc = AppDeployService()
    config = AppDeployConfig(
        platform='custom', working_dir='.', build_cmd='true', deploy_cmd='true',
    )

    seen = {}

    def fake_sync(project_slug, work_dir):
        seen['work_dir'] = work_dir
        raise RuntimeError('stop here')

    monkeypatch.setattr(svc, '_sync_from_checkout', fake_sync)

    with pytest.raises(RuntimeError):
        svc._deploy_locked(SLUG, config, 'staging', False, True)

    assert seen['work_dir'] == _fhs()
    assert str(tmp_path) != seen['work_dir']
