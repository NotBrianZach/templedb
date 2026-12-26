#!/usr/bin/env python3
"""The scip adapter must not infer imports for non-module files.

`_scip_ingest` infers a File→imports→File edge from ANY cross-file
reference. For ES modules that is a sound proxy -- a cross-file
reference implies an import. For a file loaded by a plain `<script src>`
tag it is wrong: those share one global scope, so referencing a name
another file defined is not an import, imposes no load order, and mutual
reference between them is normal.

oeisgame found this. `game/{game,atlas,lens,journey,engine}.js` hold
zero module syntax and are loaded by twelve ordered `<script src>` tags
with game.js last, yet the inferred edges formed up to thirteen cycles
that `no_import_cycles` reported. "Fixing" them would have meant
restructuring working files to satisfy a mis-modelled check.

These tests pin the gate, not the regex: what must hold is that a file
with no module syntax is never treated as an importer, and that real
modules are unaffected.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture(scope="module")
def isolated_db(module_db):
    """A database of this module's own, with the full schema applied.

    NOT `bootstrap_schema`: that points every test at one shared schema
    DB, and these tests WRITE. The first `INSERT INTO projects` blocked
    on a write lock and the module hung past a 500s timeout -- the
    documented hazard for a writing fixture on the shared DB. `module_db`
    is the conftest fixture that exists for exactly this.
    """
    import sqlite3
    db_path = module_db
    schema_sql = (Path(__file__).parent.parent.parent.parent /
                  "migrations" / "schema.sql").read_text()
    file_tracking_sql = (Path(__file__).parent.parent.parent.parent /
                         "migrations" / "file_tracking_schema.sql").read_text()
    conn = sqlite3.connect(db_path)
    conn.executescript(schema_sql)
    # project_files.file_type_id is NOT NULL with an FK, so at least one
    # file_types row must exist for _seed_file to insert at all.
    if not conn.execute("SELECT 1 FROM file_types LIMIT 1").fetchone():
        try:
            conn.executescript(file_tracking_sql)
        except sqlite3.OperationalError:
            conn.execute("INSERT OR IGNORE INTO file_types "
                         "(type_name, category) VALUES ('javascript','test')")
    conn.commit()
    conn.close()
    yield db_path


@pytest.fixture
def ec(isolated_db):
    from cli.commands.entity import EntityCommands
    return EntityCommands.__new__(EntityCommands)


def _seed_file(slug_token, text):
    """A project_files row whose current content is `text`."""
    import hashlib
    import uuid
    from db_utils import execute, query_one

    token = f"{slug_token}-{uuid.uuid4().hex[:8]}"
    execute("INSERT INTO projects (slug, name) VALUES (?, ?)",
            (token, token))
    pid = query_one("SELECT id FROM projects WHERE slug = ?",
                    (token,))['id']
    ftype = query_one("SELECT id FROM file_types LIMIT 1")
    if not ftype:
        execute("INSERT INTO file_types (type_name, category) "
                "VALUES ('javascript', 'test')")
        ftype = query_one("SELECT id FROM file_types LIMIT 1")

    execute("INSERT INTO project_files (project_id, file_type_id, "
            "file_path, file_name, status) "
            "VALUES (?, ?, 'a.js', 'a.js', 'active')", (pid, ftype['id']))
    fid = query_one("SELECT id FROM project_files WHERE project_id = ?",
                    (pid,))['id']

    h = hashlib.sha256(text.encode()).hexdigest()
    execute("INSERT OR IGNORE INTO content_blobs "
            "(hash_sha256, content_text, content_type, file_size_bytes) "
            "VALUES (?, ?, 'text', ?)", (h, text, len(text)))
    execute("INSERT INTO file_contents (file_id, content_hash, is_current, "
            "file_size_bytes, line_count) VALUES (?, ?, 1, ?, ?)",
            (fid, h, len(text), text.count('\n')))
    return fid


# Shapes that really do import something.
MODULE_SOURCES = [
    "import { a } from './b'\n",
    "import a from './b'\n",
    "import * as a from './b'\n",
    "import './side-effect'\n",
    "const x = await import('./b')\n",
    "const a = require('./b')\n",
    "module.exports = {}\n",
    "export const a = 1\n",
    "export default function f() {}\n",
    "export { a }\n",
    "export type T = string\n",
]

# Script-scope JavaScript. Globals, no module system. The last two are
# the trap: the WORD import or export appears, but not as syntax.
NON_MODULE_SOURCES = [
    "const $=id=>document.getElementById(id)\nfunction save(){}\n",
    "let state=null\nif(!state) newGame()\n",
    "// imports are not used here\nconst a = 1\n",
    "const important = 1\nconst exported = 2\nconst reports = 3\n",
    "const s = 'import { x } from \"y\"'\n",
]


@pytest.mark.parametrize('src', MODULE_SOURCES)
def test_module_sources_are_modules(ec, src):
    fid = _seed_file('scipmod', src)
    assert ec._scip_file_is_module(fid) is True, (
        f"treated as a non-module, so its imports edges would be "
        f"dropped: {src!r}"
    )


@pytest.mark.parametrize('src', NON_MODULE_SOURCES)
def test_script_scope_sources_are_not_modules(ec, src):
    fid = _seed_file('scipscript', src)
    assert ec._scip_file_is_module(fid) is False, (
        f"treated as a module, so cross-file references in script scope "
        f"would still be inferred as imports: {src!r}"
    )


def test_a_bare_word_import_is_not_module_syntax(ec):
    """The regex must not fire on identifiers containing the word.

    `important`/`exported`/`reports` all contain 'import' or 'export'.
    A substring check would call every one of them a module and the gate
    would never fire where it is needed.
    """
    fid = _seed_file('scipword',
                     "const important=1, exported=2, reports=3\n"
                     "function transport(){ return important }\n")
    assert ec._scip_file_is_module(fid) is False


def test_missing_content_assumes_module(ec, isolated_db):
    """Absence of text must not silently delete edges.

    This gate exists to remove edges that are demonstrably wrong, not to
    require proof before keeping one. A binary file, or content the DB
    never stored, has nothing to judge -- so it keeps its edges.
    """
    import uuid
    from db_utils import execute, query_one
    token = f"scipnone-{uuid.uuid4().hex[:8]}"
    execute("INSERT INTO projects (slug, name) VALUES (?, ?)",
            (token, token))
    pid = query_one("SELECT id FROM projects WHERE slug = ?",
                    (token,))['id']
    ftype = query_one("SELECT id FROM file_types LIMIT 1")
    execute("INSERT INTO project_files (project_id, file_type_id, "
            "file_path, file_name, status) "
            "VALUES (?, ?, 'bin.dat', 'bin.dat', 'active')",
            (pid, ftype['id']))
    fid = query_one("SELECT id FROM project_files WHERE project_id = ?",
                    (pid,))['id']
    # No file_contents row at all.
    assert ec._scip_file_is_module(fid) is True


def test_result_is_cached_per_file(ec):
    """One document can hold thousands of occurrences.

    Without the cache this is a query per reference, which is why the
    call site checks once per document rather than once per target.
    """
    fid = _seed_file('scipcache', "import { a } from './b'\n")
    assert ec._scip_file_is_module(fid) is True
    assert fid in ec._module_syntax_cache
    # Second call must not re-query; poison the row and confirm the
    # cached answer still comes back.
    from db_utils import execute
    execute("DELETE FROM file_contents WHERE file_id = ?", (fid,))
    assert ec._scip_file_is_module(fid) is True


@pytest.mark.parametrize('src, expected', [
    ("function a(){ return b() }\n", 0),
    ("import { b } from './b'\nexport const a = () => b()\n", 1),
])
def test_the_gate_holds_through_a_real_ingest(
        ec, monkeypatch, tmp_path, src, expected):
    """Every test above calls the gate directly with a project_files id.

    The scan did not: it passed the File ENTITY's id, which matched no
    content, so every script-scope file was assumed to be a module and
    the gate never fired. Only going through `_ingest_scip` can see that.
    """
    import argparse
    import hashlib
    import json
    import subprocess
    from db_utils import execute, query_one

    fid = _seed_file('scipe2e', src)
    row = query_one("""SELECT p.id, p.slug, pf.file_type_id
                         FROM project_files pf
                         JOIN projects p ON p.id = pf.project_id
                        WHERE pf.id = ?""", (fid,))
    slug = row['slug']
    other = "function b(){ return 1 }\n"
    execute("INSERT INTO project_files (project_id, file_type_id, "
            "file_path, file_name, status) "
            "VALUES (?, ?, 'b.js', 'b.js', 'active')",
            (row['id'], row['file_type_id']))
    bid = query_one("SELECT id FROM project_files WHERE project_id = ? "
                    "AND file_path = 'b.js'", (row['id'],))['id']
    h = hashlib.sha256(other.encode()).hexdigest()
    execute("INSERT OR IGNORE INTO content_blobs (hash_sha256, content_text, "
            "content_type, file_size_bytes) VALUES (?, ?, 'text', ?)",
            (h, other, len(other)))
    execute("INSERT INTO file_contents (file_id, content_hash, is_current, "
            "file_size_bytes, line_count) VALUES (?, ?, 1, ?, 1)",
            (bid, h, len(other)))

    # Push entity ids past the project_files ids, as in any real graph.
    # Where the two happen to coincide the bug hides.
    for n in range(300):
        ec._upsert_entity('Symbol', f'{slug}:pad{n}', 'test')
    for path in ('a.js', 'b.js'):
        ec._upsert_entity('File', f'{slug}/{path}', 'git')
    a_ent = ec._entity_id('File', f'{slug}/a.js')
    b_ent = ec._entity_id('File', f'{slug}/b.js')
    assert not query_one("SELECT 1 FROM project_files WHERE id = ?",
                         (a_ent,)), 'ids coincide; this would prove nothing'

    index = {'documents': [
        {'relative_path': 'b.js',
         'symbols': [{'symbol': 'x b.js/b().', 'display_name': 'b'}],
         'occurrences': [{'symbol': 'x b.js/b().', 'symbol_roles': 1,
                          'range': [0, 9, 10]}]},
        {'relative_path': 'a.js', 'symbols': [],
         'occurrences': [{'symbol': 'x b.js/b().', 'range': [0, 22, 23]}]},
    ]}
    monkeypatch.setattr(
        subprocess, 'run',
        lambda *a, **k: argparse.Namespace(
            returncode=0, stdout=json.dumps(index), stderr=''))
    scip = tmp_path / 'index.scip'
    scip.write_bytes(b'')

    assert ec._ingest_scip(argparse.Namespace(
        project=slug, subdir=None, scip_index=str(scip))) in (0, None)
    n = query_one("""SELECT COUNT(*) AS n FROM relations
                      WHERE from_entity_id = ? AND kind = 'imports'
                        AND to_entity_id = ?""", (a_ent, b_ent))['n']
    assert n == expected
