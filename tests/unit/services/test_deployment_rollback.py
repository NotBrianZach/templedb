#!/usr/bin/env python3
"""Rollback deploys the old commit, whole, or changes nothing."""
import hashlib
from unittest.mock import Mock, patch

import pytest


@pytest.fixture
def db(bootstrap_schema):
    import db_utils
    db_utils.execute("INSERT INTO projects (id, slug, name) VALUES (7001, 'roll', 'Roll')")
    yield db_utils
    for table in ('deployment_history', 'environment_variables'):
        column = 'scope_id' if table == 'environment_variables' else 'project_id'
        db_utils.execute(f"DELETE FROM {table} WHERE {column} = 7001")
    db_utils.execute("DELETE FROM projects WHERE id = 7001")


@pytest.fixture
def history(db):
    """one: a.txt b.txt / two: a.txt changed / three: b.txt deleted, c.txt added."""
    def blob(text):
        digest = hashlib.sha256(text.encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO content_blobs (hash_sha256, content_text, content_type, "
                   "file_size_bytes) VALUES (?, ?, 'text', ?)", (digest, text, len(text)))
        return digest

    kind = db.query_one("SELECT id FROM file_types LIMIT 1")['id']
    files = {}
    for name in ('a.txt', 'b.txt', 'c.txt', 'old.txt'):
        files[name] = db.execute("INSERT INTO project_files (project_id, file_type_id, file_path, "
                                 "file_name) VALUES (7001, ?, ?, ?)", (kind, name, name))
    branch = db.execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
                        "VALUES (7001, 'main', 1)")
    parent = None
    for commit, states in (
            ('AAAA1111', [('a.txt', 'first', 'added'), ('b.txt', '', 'added')]),
            ('BBBB2222', [('a.txt', 'second', 'modified')]),
            ('CCCC3333', [('b.txt', None, 'deleted'), ('c.txt', 'new', 'added')])):
        parent = db.execute(
            "INSERT INTO vcs_commits (project_id, branch_id, commit_hash, author, commit_message, "
            "parent_commit_id) VALUES (7001, ?, ?, 't', 'm', ?)", (branch, commit, parent))
        for name, text, change in states:
            db.execute("INSERT INTO vcs_file_states (commit_id, file_id, file_path, content_hash, "
                       "change_type) VALUES (?, ?, ?, ?, ?)",
                       (parent, files[name], name, None if text is None else blob(text), change))
    db.execute("UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?", (parent, branch))
    for name, text in (('a.txt', 'second'), ('c.txt', 'new'), ('old.txt', 'always')):
        db.execute("INSERT INTO file_contents (file_id, content_hash, version, is_current, file_size_bytes) "
                   "VALUES (?, ?, 1, 1, ?)", (files[name], blob(text), len(text)))
    return files


def service():
    from services.deployment_service import DeploymentService
    return DeploymentService(Mock())


def deployed(db, status, commit=None, note=None):
    return db.execute("INSERT INTO deployment_history (project_id, target_name, deployment_type, status, "
                      "commit_hash, error_message) VALUES (7001, 'production', 'standard', ?, ?, ?)",
                      (status, commit, note))


def test_a_commit_is_the_whole_project_and_not_only_what_it_changed(history, tmp_path):
    (tmp_path / 'c.txt').write_text('new')
    (tmp_path / 'cache').write_text('kept')
    assert service()._reconstruct_from_commit(7001, 'BBBB', tmp_path) == 3
    found = {p.name: p.read_text() for p in tmp_path.iterdir()}
    assert found == {'a.txt': 'second', 'b.txt': '', 'old.txt': 'always', 'cache': 'kept'}
    service()._reconstruct_from_commit(7001, 'CCCC3333', tmp_path)
    assert not (tmp_path / 'b.txt').exists() and (tmp_path / 'c.txt').read_text() == 'new'


def test_a_file_whose_past_is_unknown_stops_it(history, db):
    db.execute("UPDATE vcs_file_states SET change_type = 'modified' WHERE file_id = ?", (history['c.txt'],))
    with pytest.raises(Exception, match='c.txt'):
        service().files_at_commit(7001, 'AAAA1111')


def rollback(deploy, **kw):
    from services.deployment_pipeline import DeploymentPipelineService
    real = service()
    real.deploy = deploy
    with patch('services.context.ServiceContext') as context, \
            patch('services.app_deploy_service.AppDeployService.get_config', return_value=kw.pop('app', None)):
        context.return_value.get_deployment_service.return_value = real
        return DeploymentPipelineService().rollback('roll', 'production', **kw)


def test_rollback_deploys_the_old_commit(history, db):
    good = deployed(db, 'success', 'AAAA1111')
    deployed(db, 'success', 'BBBB2222')
    deploy = Mock(side_effect=lambda **kw: (deployed(db, 'success', kw['commit_hash']), Mock(success=True))[1])
    result = rollback(deploy)
    assert result['success'] and result['rolled_back_to'] == good
    assert deploy.call_args.kwargs['commit_hash'] == 'AAAA1111'
    last = db.query_one("SELECT * FROM deployment_history WHERE project_id = 7001 ORDER BY id DESC LIMIT 1")
    assert (last['triggered_by'], last['commit_hash']) == ('rollback', 'AAAA1111')


def test_after_failures_it_goes_to_the_last_good_one(history, db):
    good = deployed(db, 'success', 'AAAA1111')
    deployed(db, 'success', 'BBBB2222', note='dry run')
    for _ in range(3):
        deployed(db, 'failed', 'BBBB2222')
    assert rollback(Mock(return_value=Mock(success=True)))['rolled_back_to'] == good


@pytest.mark.parametrize('commit, app, says', [
    (None, None, 'did not record'), ('DDDD4444', None, 'cannot be rebuilt'),
    ('AAAA1111', object(), 'deploy project')])
def test_it_refuses_before_changing_anything(history, db, commit, app, says):
    deployed(db, 'success', commit)
    db.execute("UPDATE deployment_history SET deployment_snapshot = ? WHERE project_id = 7001",
               ('{"environment_variables": {"KEY": "old"}}',))
    deployed(db, 'failed')
    deploy = Mock()
    result = rollback(deploy, app=app)
    assert not result['success'] and says in result['message']
    deploy.assert_not_called()
    assert not db.query_all("SELECT 1 FROM environment_variables WHERE scope_id = 7001")
