#!/usr/bin/env python3
"""A deploy, a rollback or a trigger that cannot do what was asked says so first."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from services.app_deploy_service import AppDeployConfig, AppDeployService


@pytest.fixture
def db(bootstrap_schema):
    import db_utils
    db_utils.execute("INSERT INTO projects (id, slug, name) VALUES (7002, 'aim', 'Aim')")
    yield db_utils
    db_utils.execute("DELETE FROM deployment_history WHERE project_id = 7002")
    db_utils.execute("DELETE FROM projects WHERE id = 7002")


def configure(db, tmp_path, **extra):
    db.execute("UPDATE projects SET deployment_config = ? WHERE id = 7002", (json.dumps({'app_deploy': {
        'platform': 'custom', 'working_dir': str(tmp_path), 'deploy_cmd': f'touch {tmp_path}/deployed',
        'build_cmd': f'touch {tmp_path}/built', **extra}}),))


@pytest.mark.parametrize('extra, target, known', [
    ({}, 'staging', 'production'),
    ({'targets': {'staging': {}}}, 'production', 'staging'),
    ({'targets': {}}, 'production', 'none')])
def test_an_undeclared_target_runs_nothing_and_records_nothing(db, tmp_path, capsys, extra, target, known):
    from cli.commands.deploy_project import _deploy
    configure(db, tmp_path, **extra)
    with patch.object(AppDeployService, '_sync_from_checkout') as sync:
        result = AppDeployService().deploy('aim', target=target)
        assert _deploy(SimpleNamespace(slug='aim', target=target)) == 1
    sync.assert_not_called()
    assert not result.success and f'configured: {known}' in result.error
    assert 'Deploying' not in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []
    assert not db.query_all("SELECT 1 FROM deployment_history WHERE project_id = 7002")


@pytest.mark.parametrize('extra, target', [({}, 'production'), ({'targets': {'staging': {}}}, 'staging')])
def test_a_declared_target_goes_ahead(db, tmp_path, extra, target):
    configure(db, tmp_path, **extra)
    with patch.object(AppDeployService, '_deploy_locked', return_value='went') as locked:
        assert AppDeployService().deploy('aim', target=target) == 'went'
    assert locked.call_args.args[2] == target


def test_saving_a_config_keeps_its_targets(db, tmp_path):
    configure(db, tmp_path, targets={'staging': {'x': 1}})
    service = AppDeployService()
    service.set_config('aim', service.get_config('aim'))
    assert service.get_config('aim').targets == {'staging': {'x': 1}}
    assert 'targets' not in AppDeployConfig('custom', '.', 'b', 'd').to_dict()


def test_rollback_refuses_before_it_asks(db, tmp_path, capsys):
    from cli.commands.deploy_ops import DeployOpsMixin
    configure(db, tmp_path)
    for _ in range(2):
        db.execute("INSERT INTO deployment_history (project_id, target_name, deployment_type, status, commit_hash) "
                   "VALUES (7002, 'production', 'standard', 'success', 'AAAA1111')")
    with patch('builtins.input', side_effect=AssertionError('asked')):
        assert DeployOpsMixin().rollback(SimpleNamespace(slug='aim', target=None, to_id=None, reason=None, yes=False)) == 1
    out = capsys.readouterr().out
    assert 'deploy project' in out and 'Proceed' not in out


def test_blue_green_is_gone(bootstrap_schema):
    import db_utils
    assert not db_utils.query_all("SELECT 1 FROM sqlite_master WHERE name LIKE '%blue_green_state%'")
