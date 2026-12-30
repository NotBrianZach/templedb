#!/usr/bin/env python3
"""Staging, promote and rollback point a target at a release, or change nothing."""
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import services.release_service as mod
from services.app_deploy_service import AppDeployService
from services.release_service import CloudflareWorkers, ReleaseError, ReleaseService

PID = 7003
LIVE, STAGE = 'https://live.test', 'https://stage.test'


class Platform:
    """Cloudflare as far as a release can tell: uploads, one live version, two addresses."""

    def __init__(self):
        self.calls, self.versions, self.live, self.alias = [], {'v0': 'C1'}, 'v0', None
        self.split = self.fail_activate = self.stuck = self.fail_upload = False
        self.pages, self.env = {}, None

    def upload(self, commit, target, alias, secrets):
        self.calls.append(('upload', commit, target, alias, sorted(secrets)))
        if self.fail_upload:
            raise ReleaseError('upload failed')
        new = f'v{len(self.versions)}'
        self.versions[new] = commit
        self.alias = new if alias else self.alias
        return new

    def activate(self, platform_id, message):
        self.calls.append(('activate', platform_id))
        if self.fail_activate:
            raise ReleaseError('activate failed')
        self.live = platform_id

    def current(self):
        if self.split:
            raise ReleaseError('live traffic is split')
        return self.live

    def commit_of(self, platform_id):
        return self.versions[platform_id]

    def exists(self, platform_id):
        return platform_id in self.versions

    def get(self, url, timeout=0):
        host, _, path = url[8:].partition('/')
        at = self.live if host == 'live.test' else self.alias
        if at is None:
            return 0, b''
        if path == 'api/version':
            return 200, json.dumps({'sha': 'old' if self.stuck else self.versions[at]}).encode()
        return self.pages.get(f'/{path}', 200), b''

    def did(self, name):
        return [c for c in self.calls if c[0] == name]


@pytest.fixture
def world(bootstrap_schema, tmp_path, monkeypatch):
    import db_utils
    ex = db_utils.execute
    ex("INSERT INTO projects (id, slug, name, deployment_config) VALUES (?, 'rel', 'Rel', ?)", (PID, json.dumps(
        {'app_deploy': {'platform': 'cloudflare-workers', 'working_dir': str(tmp_path / 'rel/working/web'),
                        'build_cmd': 'echo "$BUILD_SHA $KEY $MODE" > built', 'deploy_cmd': 'touch legacy', 'worker_name': 'w',
                        'check_paths': ['/', '/a'], 'worker_secrets': ['KEY', 'NEXT_PUBLIC_X', 'HOME', 'MODE', 'BUILD_SHA'],
                        'static_env': {'MODE': 'on'},
                        'targets': {'staging': {'activate': 'preview', 'data': 'production'},
                                    'production': {'activate': 'live', 'promote_from': 'staging'}}}})))
    for name, url in (('staging', STAGE), ('production', LIVE)):
        ex("INSERT INTO deployment_targets (project_id, target_name, target_type, access_url) VALUES (?, ?, 'web_app', ?)",
           (PID, name, url))
    for name, value in (('production:KEY', 'k-prod'), ('staging:KEY', 'k-stage'), ('NEXT_PUBLIC_X', 'x'), ('BUILD_SHA', 'stale')):
        ex("INSERT INTO environment_variables (scope_type, scope_id, var_name, var_value) VALUES ('project', ?, ?, ?)",
           (PID, name, value))
    branch = ex("INSERT INTO vcs_branches (project_id, branch_name, is_default) VALUES (?, 'main', 1)", (PID,))

    def commit(name):
        c = ex("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, author, commit_message) "
               "VALUES (?, ?, ?, 't', 'm')", (PID, branch, name))
        ex("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?", (c, branch))

    commit('C1')
    platform = Platform()
    service = ReleaseService()
    service.PAUSE = 0
    monkeypatch.setattr(mod, '_fhs_work_dir', lambda slug: tmp_path / slug / 'working')
    monkeypatch.setattr(mod, '_get', platform.get)
    monkeypatch.setattr(ReleaseService, 'PAUSE', 0)
    monkeypatch.setattr(ReleaseService, '_backend', lambda *a, **k: platform)
    monkeypatch.setattr(AppDeployService, '_sync_from_checkout', lambda *a, **k: None)

    def rows():
        return db_utils.query_all("SELECT target_name t, deployment_type k, status s, release_id r, previous_release_id p, "
                                  "error_message e FROM deployment_history WHERE project_id = ? ORDER BY id", (PID,))
    yield SimpleNamespace(db=db_utils, commit=commit, platform=platform, service=service, rows=rows, dir=tmp_path)
    ex("DELETE FROM deployment_history WHERE project_id = ?", (PID,))
    ex("UPDATE vcs_branches SET head_commit_id = NULL WHERE project_id = ?", (PID,))
    for table in ('releases', 'deployment_targets', 'vcs_commits', 'vcs_branches'):
        ex(f"DELETE FROM {table} WHERE project_id = ?", (PID,))
    ex("DELETE FROM environment_variables WHERE scope_id = ?", (PID,))
    ex("DELETE FROM projects WHERE id = ?", (PID,))


def stage(w, commit='C2'):
    w.commit(commit)
    result = AppDeployService().deploy('rel', target='staging')
    assert result.success, result.error


def test_staging_builds_what_production_would_get_and_leaves_it_alone(world):
    stage(world)
    assert world.platform.calls == [('upload', 'C2', 'staging', 'staging', ['KEY'])]
    assert world.platform.live == 'v0'
    assert (world.dir / 'rel/staging/web/built').read_text() == 'C2 k-prod on\n'
    assert not (world.dir / 'rel/working').exists() and not list(world.dir.rglob('legacy'))
    assert [(r['t'], r['s']) for r in world.rows()] == [('staging', 'success')]


def test_promote_ships_the_uploaded_id_and_rollback_returns(world):
    stage(world)
    world.service.promote('rel')
    assert world.platform.did('activate') == [('activate', 'v1')] and len(world.platform.did('upload')) == 1
    plan = world.service.rollback_plan('rel', 'production')
    assert (plan['current']['commit_hash'], plan['release']['commit_hash']) == ('C2', 'C1')
    world.service.rollback('rel', 'production', plan)
    assert world.platform.live == 'v0'
    assert [(r['k'], r['s']) for r in world.rows()[1:]] == [('promote', 'success'), ('rollback', 'success')]
    with pytest.raises(ReleaseError, match='did not record'):
        world.service.rollback_plan('rel', 'production')


def test_a_second_rollback_goes_further_back_and_not_forward(world):
    for c in ('C2', 'C3'):
        stage(world, c)
        world.service.promote('rel')
    for expected in ('v1', 'v0'):
        world.service.rollback('rel', 'production', world.service.rollback_plan('rel', 'production'))
        assert world.platform.live == expected


@pytest.mark.parametrize('spoil, says', [
    (lambda w: setattr(w.platform, 'split', True), 'split'),
    (lambda w: setattr(w.platform, 'alias', None), 'not answering'),
    (lambda w: w.platform.versions.update(v1='CX'), 'did not upload'),
    (lambda w: (w.commit('C3'), w.platform.versions.update(v0='C3')), 'take work away'),
    (lambda w: w.platform.versions.update(v0='unknown'), 'take work away'),
    (lambda w: setattr(w.platform, 'exists', lambda i: False), 'no longer on the platform'),
    (lambda w: setattr(w.platform, 'live', 'v1'), 'already has')])
def test_promote_refuses_and_changes_nothing(world, spoil, says):
    stage(world)
    spoil(world)
    with pytest.raises(ReleaseError, match=says):
        world.service.promote('rel')
    assert not world.platform.did('activate') and len(world.rows()) == 1


def test_force_promotes_an_older_release(world):
    stage(world)
    world.commit('C3')
    world.platform.versions['v0'] = 'C3'
    world.service.promote('rel', force=True)
    assert world.platform.live == 'v1'


def test_after_a_promote_that_arrived_broken_rollback_goes_to_what_was_live(world):
    stage(world)
    world.platform.pages['/a'] = 500
    # Staging was fine; production is not.
    with pytest.raises(ReleaseError, match=r'/a \(500\).*HAS changed'):
        world.service.promote('rel')
    assert world.rows()[-1]['s'] == 'failed'
    assert world.service.rollback_plan('rel', 'production')['release']['commit_hash'] == 'C1'


def test_after_a_promote_that_never_happened_rollback_does_not_go_past_what_is_live(world):
    stage(world)
    world.platform.fail_activate = True
    with pytest.raises(ReleaseError, match='production has not changed'):
        world.service.promote('rel')
    with pytest.raises(ReleaseError, match='failed before production changed'):
        world.service.rollback_plan('rel', 'production')


@pytest.mark.parametrize('spoil, says, uploads', [
    (lambda w: w.db.execute("UPDATE projects SET deployment_config = replace(deployment_config, 'echo ', 'false ') "
                            "WHERE id = ?", (PID,)), 'Build failed', 0),
    (lambda w: setattr(w.platform, 'fail_upload', True), 'upload failed', 1),
    (lambda w: w.platform.pages.update({'/a': 500}), r'/a \(500\)', 1),
    (lambda w: setattr(w.platform, 'stuck', True), 'not answering with', 1),
    (lambda w: w.db.execute("DELETE FROM deployment_targets WHERE project_id = ?", (PID,)), 'No address', 0)])
def test_a_failed_stage_says_production_is_untouched(world, spoil, says, uploads):
    world.commit('C2')
    spoil(world)
    result = AppDeployService().deploy('rel', target='staging')
    assert not result.success
    import re
    assert re.search(says, result.error) and 'No live traffic was moved' in result.error
    assert len(world.platform.did('upload')) == uploads and not world.platform.did('activate')
    assert all(r['s'] == 'failed' for r in world.rows())


def test_a_direct_deploy_says_what_it_skipped_and_can_be_undone(world, capsys):
    world.commit('C2')
    assert AppDeployService().deploy('rel', target='production').success
    assert 'staging was skipped' in capsys.readouterr().out
    assert world.platform.live == 'v1' and world.platform.did('upload')[0][3] is None
    assert world.service.rollback_plan('rel', 'production')['release']['commit_hash'] == 'C1'


def test_the_deploy_banner_names_the_tree_that_is_built(world, capsys):
    from cli.commands.deploy_project import _deploy
    assert _deploy(SimpleNamespace(slug='rel', target='staging', dry_run=True)) == 0
    assert f"Working dir: {world.dir / 'rel/staging/web'}" in capsys.readouterr().out


def test_a_dry_run_uploads_nothing_and_is_not_recorded_as_a_success(world):
    assert AppDeployService().deploy('rel', target='staging', dry_run=True).success
    assert world.platform.calls == [] and world.rows()[0]['s'] == 'dry_run'


def test_releases_reports_the_platform_over_our_own_table(world):
    stage(world)
    world.service.promote('rel')
    on = {r['commit_hash']: r['on'] for r in world.service.releases('rel')['releases']}
    assert on == {'C2': ['staging', 'production'], 'C1': []}
    world.platform.live = 'v0'
    found = world.service.releases('rel')
    assert {r['commit_hash']: r['on'] for r in found['releases']}['C1'] == ['production']
    assert any('something else changed it' in n for n in found['notes'])


def test_two_changes_to_what_is_live_do_not_overlap(world):
    stage(world)
    with world.service._turn('rel', 'production'), pytest.raises(ReleaseError, match='in flight'):
        world.service.promote('rel')
    world.service.promote('rel')


def test_the_rollback_command_asks_with_both_ends_named(world, capsys):
    from cli.commands.deploy_ops import DeployOpsMixin
    stage(world)
    world.service.promote('rel')
    args = SimpleNamespace(slug='rel', target='production', to_id=None, to_release=None, reason=None, yes=False)
    with patch('builtins.input', return_value='n'):
        assert DeployOpsMixin().rollback(args) == 0
    out = capsys.readouterr().out
    assert '(C2)' in out and '(C1)' in out and world.platform.live == 'v1'
    with patch('builtins.input', side_effect=EOFError):
        assert DeployOpsMixin().rollback(args) == 1
    assert '--yes' in capsys.readouterr().out and world.platform.live == 'v1'
    args.yes = True
    assert DeployOpsMixin().rollback(args) == 0 and world.platform.live == 'v0'


# -- the real backend against a stand-in wrangler ---------------------------

@pytest.fixture
def wrangler(tmp_path):
    tool = tmp_path / 'node_modules/.bin/wrangler'
    tool.parent.mkdir(parents=True)

    def script(body):
        tool.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/args\n{body}\n')
        tool.chmod(0o755)
        return CloudflareWorkers('w', str(tmp_path), dict(os.environ))
    script.dir = tmp_path
    return script


@pytest.mark.parametrize('ok', [True, False])
def test_upload_reads_the_id_and_the_secrets_are_private_then_gone(wrangler, ok):
    d = wrangler.dir
    backend = wrangler(f'''while [ "$1" != --secrets-file ]; do shift; done
echo "$2" > {d}/where; cp -p "$2" {d}/copy
echo '{{"type":"version-upload","version_id":"abc"}}' >> "$WRANGLER_OUTPUT_FILE_PATH"
exit {0 if ok else 1}''')
    if ok:
        assert backend.upload('C2', 'staging', 'staging', {'KEY': 's3cret'}) == 'abc'
    else:
        with pytest.raises(ReleaseError):
            backend.upload('C2', 'staging', 'staging', {'KEY': 's3cret'})
    assert json.loads((d / 'copy').read_text()) == {'KEY': 's3cret'}
    assert stat.S_IMODE((d / 'copy').stat().st_mode) == 0o600
    assert not os.path.exists((d / 'where').read_text().strip())
    assert 's3cret' not in (d / 'args').read_text() and '--preview-alias staging' in (d / 'args').read_text()


def test_current_reads_past_the_banner_and_refuses_a_split(wrangler):
    one = '{"versions": [{"version_id": "abc", "percentage": 100}]}'
    assert wrangler(f"echo 'wrangler 4'; echo '{one}'").current() == 'abc'
    two = '{"versions": [{"version_id": "a", "percentage": 90}, {"version_id": "b", "percentage": 10}]}'
    with pytest.raises(ReleaseError, match='a 90%, b 10%'):
        wrangler(f"echo '{two}'").current()
    assert wrangler('exit 1').exists('abc') is False


def test_stored_values_leave_out_this_processs_environment(world, monkeypatch):
    monkeypatch.setenv('KEY', 'from-the-shell')
    apps = AppDeployService()
    config = apps.get_config('rel')
    assert apps.stored_env('rel', config, 'staging')['KEY'] == 'k-stage'
    assert 'PATH' not in apps.stored_env('rel', config, 'staging')
    assert apps.build_env('rel', config, 'staging')['PATH'] == os.environ['PATH']
