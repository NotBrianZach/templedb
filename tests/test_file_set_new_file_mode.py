"""A file `file set` creates in a canonical checkout must arrive locked.

`_write_content_to_db` mirrors into the active checkout by tmp + rename,
carrying the replaced file's mode across the swap. A new path has no mode
to carry, so it took the umask default and sat writable in a read-only
tree. Observed on templedb-rust search_parity.rs, 2026-12-27, reported by
the checkout_files_are_mode_locked invariant.
"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))
from repositories.base import BaseRepository


@pytest.fixture(scope="module", autouse=True)
def _schema(module_db):
    conn = sqlite3.connect(module_db)
    conn.executescript((Path(__file__).parent.parent / "migrations" /
                        "schema.sql").read_text())
    # _write_content_to_db falls back to the first file_types row.
    conn.execute("INSERT OR IGNORE INTO file_types (type_name, category) "
                 "VALUES ('python_script', 'code')")
    conn.commit()
    conn.close()


@pytest.fixture
def write(tmp_path, monkeypatch):
    """Write one file into a checkout registered as `kind`."""
    def _write(kind, path="src/new.py", content="x = 1\n"):
        from cli.commands.file import FileCommands
        base = BaseRepository()
        slug = f"mode-{tmp_path.name}-{kind}"
        root = tmp_path / kind
        root.mkdir(exist_ok=True)
        row = base.query_one("SELECT id FROM projects WHERE slug = ?", (slug,))
        if row:
            pid = row['id']
        else:
            pid = base.execute(
                "INSERT INTO projects (slug, name) VALUES (?, ?)",
                (slug, slug))
            base.execute(
                """INSERT INTO checkouts (project_id, checkout_path, kind)
                     VALUES (?, ?, ?)""", (pid, str(root), kind))
        monkeypatch.setattr('sync.manager.SyncManager.__init__',
                            lambda self, s: None)
        monkeypatch.setattr('sync.manager.SyncManager.get_checkout_path',
                            lambda self, purpose=None: root)
        FileCommands()._write_content_to_db(pid, slug, path, content)
        return root / path
    return _write


def _writable(path):
    return bool(os.stat(path).st_mode & 0o222)


def test_new_file_in_canonical_tree_is_locked(write):
    target = write('canonical')
    assert target.read_text() == "x = 1\n"
    assert not _writable(target)


def test_new_file_in_edit_tree_stays_writable(write):
    """Locking an edit workspace would break the session using it."""
    assert _writable(write('edit'))


def test_second_write_to_locked_file_lands_and_stays_locked(write):
    write('canonical')
    target = write('canonical', content="x = 2\n")
    assert target.read_text() == "x = 2\n"
    assert not _writable(target)
