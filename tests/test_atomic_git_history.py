"""Exercise real Git and SQLite, including TempleDB's branch-head trigger."""
import sqlite3
import subprocess
from pathlib import Path

import pytest

import db_utils
from importer.git_history import GitHistoryImporter
from importer.scanner import GENERIC_BINARY_TYPE, GENERIC_TEXT_TYPE
from repositories import VCSRepository


@pytest.fixture
def history(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite"
    monkeypatch.setenv("TEMPLEDB_PATH", str(path))
    db_utils.close_connection()
    monkeypatch.setattr(db_utils, "DB_PATH", str(path))
    monkeypatch.setattr(VCSRepository, "_normalized_cache", None)
    db = db_utils.get_connection()
    try:
        db.executescript((Path(__file__).parents[1] / "migrations/schema.sql").read_text())
        db.execute("INSERT INTO projects(slug) VALUES ('demo')")
        db.executemany("INSERT OR IGNORE INTO file_types(type_name, category) VALUES (?, 'test')",
                       [(GENERIC_TEXT_TYPE,), (GENERIC_BINARY_TYPE,)])
        db.commit()
        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "example@example.org")
        (repo / "gone").write_text("original")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        importer = GitHistoryImporter("demo", str(repo))
        assert importer.import_full_history()["files_versioned"] == 1
        git("branch", "stable")
        (repo / "gone").unlink()
        (repo / "new").write_bytes(b"\xff\x00")
        git("add", "-A")
        git("commit", "-qm", "change | delete")
        tip = git("rev-parse", "HEAD")
        git("tag", "-a", "release", "-m", "annotated")
        yield importer, db, base, tip
    finally:
        db_utils.close_connection()


def snapshot(db):
    return {table: list(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY rowid")))
            for table in ("projects", "project_files", "file_contents", "content_blobs",
                          "vcs_file_states", "vcs_commit_parents", "vcs_commits",
                          "vcs_branches", "vcs_tags")}


@pytest.mark.parametrize("method", ["_import_file_version", "_import_commit",
                                    "_import_branch", "_import_tag"])
def test_failure_after_write_then_retry(history, monkeypatch, method):
    importer, db, base, tip = history
    before = snapshot(db)
    original = getattr(importer, method)

    def fail(*args):
        result = original(*args)
        if method != "_import_commit" or args[0].hash == tip:
            raise RuntimeError("injected after write")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(importer, method, fail)
        stats = importer.import_full_history()
    assert stats["files_failed"] or stats["errors"]
    assert snapshot(db) == before
    assert not db.in_transaction
    with sqlite3.connect(db_utils.DB_PATH) as reader:
        assert snapshot(reader) == before

    assert importer.import_full_history()["files_versioned"] == 2
    assert dict(db.execute("""SELECT branch_name, git_commit_hash FROM vcs_branches b
                             JOIN vcs_commits c ON b.head_commit_id=c.id""")) == {
        "main": tip, "stable": base}
    assert list(map(tuple, db.execute("""
        SELECT c.commit_hash, c.git_commit_hash, p.git_commit_hash
        FROM vcs_commits c LEFT JOIN vcs_commits p ON c.parent_commit_id=p.id
        ORDER BY c.id"""))) == [(base[:16].upper(), base, None), (tip[:16].upper(), tip, base)]
    assert list(map(tuple, db.execute("""
        SELECT file_path, change_type, content_text, content_blob FROM vcs_file_states
        LEFT JOIN content_blobs ON content_hash=hash_sha256 ORDER BY vcs_file_states.id"""))) == [
        ("gone", "added", "original", None), ("gone", "deleted", None, None),
        ("new", "added", None, b"\xff\x00")]
    assert db.execute("""SELECT git_commit_hash FROM vcs_tags t
                         JOIN vcs_commits c ON t.commit_id=c.id WHERE tag_name='release'
                      """).fetchone()[0] == tip
    after = snapshot(db)
    assert importer.import_full_history()["commits_imported"] == 0
    assert snapshot(db) == after


def test_git_read_error_is_not_a_deletion(history, monkeypatch):
    importer, db, _, _ = history
    original = subprocess.check_output

    def fail_show(cmd, **kwargs):
        if cmd[1] == "show" and cmd[2].endswith(":new"):
            raise subprocess.CalledProcessError(128, cmd)
        return original(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", fail_show)
    with db_utils.transaction():
        db.execute("UPDATE projects SET name='outer write'")
        before = snapshot(db)
        assert importer.import_full_history()["files_failed"] == 1
        assert db.in_transaction
    assert snapshot(db) == before


def test_selected_branch_does_not_move_main(history):
    importer, db, base, tip = history
    subprocess.run(["git", "branch", "feature", tip], cwd=importer.git_repo_path, check=True)
    assert importer.import_full_history("stable")["commits_imported"] == 0
    assert importer.import_full_history("feature")["commits_imported"] == 1
    assert dict(db.execute("""SELECT branch_name, git_commit_hash FROM vcs_branches b
                             JOIN vcs_commits c ON b.head_commit_id=c.id""")) == {
        "main": base, "stable": base, "feature": tip}
    assert not db.execute("SELECT 1 FROM vcs_tags").fetchone()
    assert not db.execute("SELECT 1 FROM project_files WHERE status='active'").fetchone()


def test_incomplete_legacy_commit_is_not_silently_reused(history):
    importer, db, _, _ = history
    db.execute("DELETE FROM vcs_file_states")
    db.commit()
    before = snapshot(db)
    assert importer.import_full_history()["files_failed"] == 1
    assert snapshot(db) == before


def test_cli_database_failure(history, capsys):
    from types import SimpleNamespace
    from cli.commands.vcs import VCSCommands

    importer, db, _, _ = history
    db.execute("""CREATE TRIGGER reject_tag BEFORE INSERT ON vcs_tags
                  BEGIN SELECT RAISE(ABORT, 'tag rejected'); END""")
    before = snapshot(db)
    commands = SimpleNamespace(get_project_or_exit=lambda slug: {
        "repo_url": str(importer.git_repo_path)})
    assert VCSCommands.import_history(commands, SimpleNamespace(
        project="demo", branch=None)) == 1
    output = capsys.readouterr()
    assert "rolled back" in output.err
    assert "import complete" not in output.out
    assert snapshot(db) == before


def test_submodules_are_skipped_not_fatal(history):
    importer, db, _, _ = history
    repo = importer.git_repo_path

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True)

    def gitlink(path):
        git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},{path}")

    gitlink("vendor/lib")
    git("commit", "-qm", "add submodule")
    git("rm", "-q", "--cached", "new")
    (repo / "new").unlink()
    gitlink("new")
    git("commit", "-qm", "file becomes submodule")
    git("rm", "-q", "--cached", "new", "vendor/lib")
    (repo / "new").write_text("back")
    git("add", "new")
    git("commit", "-qm", "submodule becomes file")

    stats = importer.import_full_history()
    assert not stats["files_failed"] and not stats["errors"]
    assert [tuple(r) for r in db.execute("""
        SELECT change_type FROM vcs_file_states WHERE file_path='new' ORDER BY id""")] == [
        ("added",), ("deleted",), ("added",)]
    assert not db.execute(
        "SELECT 1 FROM project_files WHERE file_path='vendor/lib'").fetchone()


def test_history_only_file_is_work_but_deleted_file_is_debris(history, tmp_path):
    """Matching the last commit means debris only if someone deleted the path."""
    from repositories.checkout_repository import CheckoutRepository

    importer, db, _, _ = history
    importer.import_full_history()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "new").write_bytes(b"\xff\x00")

    def debris():
        return CheckoutRepository().deletion_debris(
            importer.project_id, str(tree), ["new"])

    assert not debris()
    db.execute("UPDATE project_files SET status='deleted' WHERE file_path='new'")
    db.commit()
    assert list(debris()) == ["new"]


def test_scan_activates_history_only_file(history, monkeypatch):
    from importer import WorkingStateDetector

    importer, db, _, _ = history
    importer.import_full_history()
    WorkingStateDetector("demo", str(importer.git_repo_path)).detect_changes()
    assert tuple(db.execute("""
        SELECT pf.status, fc.content_hash IS NOT NULL FROM project_files pf
        LEFT JOIN file_contents fc ON fc.file_id=pf.id AND fc.is_current=1
        WHERE file_path='new'""").fetchone()) == ("active", 1)


def _scan(importer):
    from importer import WorkingStateDetector
    return WorkingStateDetector(
        "demo", str(importer.git_repo_path)).detect_changes()


def _status(db, path):
    return db.execute("SELECT status FROM project_files WHERE file_path=?",
                      (path,)).fetchone()[0]


def _debris(importer, root, path):
    from repositories.checkout_repository import CheckoutRepository
    return CheckoutRepository().deletion_debris(
        importer.project_id, str(root), [path])


def test_leftover_copy_of_git_deleted_file_stays_deleted(history):
    """Not marked 'deleted' either: materialize would unlink the path even
    where it is now a gitignored local file."""
    importer, db, _, _ = history
    importer.import_full_history()
    left = importer.git_repo_path / "gone"
    left.write_text("original")
    assert list(_debris(importer, importer.git_repo_path, "gone")) == ["gone"]
    assert _scan(importer)["debris"] == 1
    assert _status(db, "gone") == "archived"

    left.write_text("rewritten")
    assert not _debris(importer, importer.git_repo_path, "gone")
    assert _scan(importer)["debris"] == 0
    assert _status(db, "gone") == "active"


def test_file_readded_in_git_is_live(history):
    importer, db, _, _ = history
    importer.import_full_history()
    repo = importer.git_repo_path
    (repo / "gone").write_text("original")
    subprocess.run(["git", "add", "gone"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "restore"], cwd=repo, check=True)
    importer.import_full_history()
    assert not _debris(importer, repo, "gone")
    _scan(importer)
    assert _status(db, "gone") == "active"


def test_file_deleted_only_on_another_branch_is_live(history):
    importer, db, _, _ = history
    importer.import_full_history()
    repo = importer.git_repo_path
    subprocess.run(["git", "checkout", "-q", "stable"], cwd=repo, check=True)
    assert not _debris(importer, repo, "gone")
    _scan(importer)
    assert _status(db, "gone") == "active"
