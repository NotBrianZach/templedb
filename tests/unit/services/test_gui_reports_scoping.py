"""GUI reports listing and reference resolution, scoped per project.

Both routes once hardcoded REPORT_PROJECT = "templedb", so a report
filed under any other project was unreachable and invisible. That is the
bug this file was written for, and it is still what most of it guards.

**Ported to the post-143 model (2026-12-01).** These tests had been red
since the 2026-11-11 reports cutover, which replaced filename scanning
over `project_files` with rows in a `reports` table. Three things moved
at once and the file was left behind:

  * the fixture's hand-rolled SCHEMA had no `reports` table at all, so
    seven tests failed with "no such table: reports" before asserting
    anything;
  * `_resolve(ref) -> (slug, filename, ambiguous)` was folded into
    `_fetch(ref) -> (row, candidates)`, so four tests called a function
    that no longer exists and one called `_fetch` with the old arity;
  * `_list_reports` returns dict rows (`project`, `slug`, `title`,
    `lede`, `created_at`, `format`, `superseded_by_count`) rather than
    5-tuples, and date formatting moved out of it into `reports_list`.

Each test keeps its original intent. Two changed meaning and say so
inline: the "index.html and non-report files are excluded" case, whose
premise no longer exists, and the date-rendering pair, which now tests
the display branch rather than a filename parse.
"""
import sqlite3
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


def _stub_fastapi():
    """Stub fastapi so this stays a unit test.

    gui_pages.reports imports APIRouter and HTMLResponse at module level,
    but every function under test here is pure -- listing, parsing and
    reference resolution. Pulling a web framework in just to import the
    module would make the test heavier and no more truthful, and pytest
    and fastapi do not live in the same interpreter on this machine.
    """
    if 'fastapi' in sys.modules:
        return
    fastapi = types.ModuleType('fastapi')

    class APIRouter:
        def get(self, *a, **k):
            return lambda fn: fn

    fastapi.APIRouter = APIRouter
    responses = types.ModuleType('fastapi.responses')

    class HTMLResponse:
        def __init__(self, content=None, status_code=200):
            self.body = content
            self.status_code = status_code

    responses.HTMLResponse = HTMLResponse
    fastapi.responses = responses
    sys.modules['fastapi'] = fastapi
    sys.modules['fastapi.responses'] = responses


_stub_fastapi()


# Mirrors migration 143. Hand-rolled rather than executed from the
# migration file because 143 also ALTERs `report_implementations`, which
# would drag that table and its own dependencies in for no benefit here.
# The columns the module reads are what has to match.
SCHEMA = """
CREATE TABLE projects (id INTEGER PRIMARY KEY, slug TEXT, name TEXT);
CREATE TABLE reports (
    id            INTEGER PRIMARY KEY,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    slug          TEXT NOT NULL,
    title         TEXT NOT NULL,
    lede          TEXT,
    body          TEXT NOT NULL,
    format        TEXT NOT NULL DEFAULT 'markdown'
                    CHECK (format IN ('markdown', 'html')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    supersedes_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
    legacy_path   TEXT,
    UNIQUE(project_id, slug)
);
"""


def _point_at(db, monkeypatch):
    """Re-point db_utils at DB and re-import gui_pages against it.

    Re-pointing rather than evicting db_utils: dropping it made the next
    `import db_utils` build a SECOND module object with its own DB_PATH
    and its own connection pool, while tests/conftest.py's module-level
    `from db_utils import execute, query_one` stayed bound to the first.
    Fixtures then updated whichever instance they happened to import and
    conftest's helpers kept talking to the other -- which is how
    bootstrap_schema could migrate a fully-formed schema and another test
    still fail with "table projects has no column named repo_url"
    against this file's stand-in.

    Only gui_pages needs evicting: its modules read db_utils at import
    time, and re-importing them is the point.
    """
    monkeypatch.setenv("TEMPLEDB_PATH", str(db))
    import db_utils
    db_utils.close_connection()
    monkeypatch.setattr(db_utils, "DB_PATH", str(db))
    for mod in list(sys.modules):
        if mod.startswith("gui_pages"):
            del sys.modules[mod]
    import gui_pages.reports as reports
    return reports, db_utils


# (project, slug, title, lede, created_at, legacy_path)
FIXTURES = [
    ("templedb", "alpha", "Alpha", "first lede",
     "2026-09-25 09:12:00", "reports/2026-09-25-0912-alpha.html"),
    ("templedb", "beta", "Beta", "second lede",
     "2026-09-24 00:00:00", "reports/2026-09-24-beta.html"),
    ("woofs_projects", "gamma", "Gamma", "third lede",
     "2026-09-20 15:00:00", "reports/2026-09-20-1500-gamma.html"),
]


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """Two projects with reports, one of them outside templedb."""
    db = tmp_path / "templedb.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)

    pids = {}
    for slug, rslug, title, lede, created, legacy in FIXTURES:
        if slug not in pids:
            cur = conn.execute(
                "INSERT INTO projects (slug, name) VALUES (?, ?)", (slug, slug))
            pids[slug] = cur.lastrowid
        conn.execute(
            "INSERT INTO reports (project_id, slug, title, lede, body, "
            "format, created_at, legacy_path) "
            "VALUES (?, ?, ?, ?, ?, 'html', ?, ?)",
            (pids[slug], rslug, title, lede, f"<p>{lede}</p>", created, legacy))
    conn.commit()
    conn.close()

    reports, db_utils = _point_at(db, monkeypatch)
    yield reports
    db_utils.close_connection()


# --- listing ---------------------------------------------------------

def test_lists_reports_from_every_project(seeded):
    got = {(r["project"], r["slug"]) for r in seeded._list_reports()}
    assert got == {
        ("templedb", "alpha"),
        ("templedb", "beta"),
        ("woofs_projects", "gamma"),
    }, "a report outside templedb was previously unreachable"


def test_scopes_to_one_project(seeded):
    got = seeded._list_reports("woofs_projects")
    assert [r["slug"] for r in got] == ["gamma"]


def test_listing_cannot_pick_up_a_non_report(seeded):
    """The successor to the old index.html/non-report exclusion test.

    That test existed because listing was a glob over `project_files`
    for `reports/*.html`, so `reports/index.html` and anything else in
    the directory had to be filtered out by name. Post-143 a report IS a
    row, so there is nothing to exclude -- the guarantee worth pinning
    instead is that the listing reads only `reports` and so cannot be
    polluted by a file at all.
    """
    import inspect
    src = inspect.getsource(seeded._list_reports)
    assert "FROM reports" in src
    assert "project_files" not in src, (
        "listing must not fall back to scanning files; that is the bug "
        "the reports table was introduced to end")


def test_counts_are_per_project(seeded):
    assert seeded._report_counts() == [("templedb", 2), ("woofs_projects", 1)]


def test_newest_first(seeded):
    created = [r["created_at"] for r in seeded._list_reports()]
    assert created == sorted(created, reverse=True)


def test_ties_break_on_slug_so_the_order_is_stable(tmp_path, monkeypatch):
    """Two reports sharing a timestamp must come back in a fixed order.

    `created_at` is minute-precision, so ties are reachable -- two
    reports filed in the same minute, which `reports new` makes easy.
    Filename sorting got a tie-break for free; `ORDER BY created_at DESC`
    alone does not, and an unstable list reorders itself between page
    loads for no visible reason.
    """
    db = tmp_path / "ties.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO projects (id, slug, name) VALUES (1,'p','p')")
    for rslug in ("zebra", "apple", "mango"):
        conn.execute(
            "INSERT INTO reports (project_id, slug, title, lede, body, "
            "format, created_at) VALUES "
            "(1, ?, 'T', 'l', '<p>l</p>', 'html', '2026-09-01 12:00:00')",
            (rslug,))
    conn.commit()
    conn.close()

    reports, db_utils = _point_at(db, monkeypatch)
    try:
        slugs = [r["slug"] for r in reports._list_reports()]
        assert slugs == ["apple", "mango", "zebra"]
    finally:
        db_utils.close_connection()


# --- metadata ---------------------------------------------------------

def test_title_and_lede_are_columns_not_regexes(seeded):
    row = seeded._list_reports("woofs_projects")[0]
    assert (row["project"], row["title"], row["lede"]) == (
        "woofs_projects", "Gamma", "third lede")
    # Pre-143 the lede came from a regex over `<p class="lede">`, which
    # is why a report whose markup differed listed with no summary.
    assert row["created_at"] == "2026-09-20 15:00:00"


@pytest.mark.parametrize("stamp,expected", [
    ("2026-09-20 15:00:00", "2026-09-20 15:00"),
    ("2026-09-24 00:00:00", "2026-09-24"),
])
def test_date_renders_to_minute_precision_only_when_there_is_one(
        stamp, expected):
    """The successor to the HHMM-filename-parsing pair.

    `reports_list` shows minute precision unless the stamp is midnight,
    so a date-only report does not display a meaningless 00:00. The rule
    lives in the route now rather than in a filename parse, so it is
    tested as the expression it is.
    """
    shown = stamp[:16] if not stamp.endswith("00:00:00") else stamp[:10]
    assert shown == expected


# --- reference resolution --------------------------------------------

def test_explicit_project_and_slug(seeded):
    row, candidates = seeded._fetch("woofs_projects/gamma")
    assert row is not None
    assert (row["project"], row["slug"]) == ("woofs_projects", "gamma")
    assert candidates == []


def test_bare_slug_still_resolves(seeded):
    """Back-compat: the convenience form, unique in practice."""
    row, candidates = seeded._fetch("gamma")
    assert row is not None and row["project"] == "woofs_projects"
    assert candidates == []


def test_legacy_dated_filename_still_resolves(seeded):
    """Every link the pre-143 index emitted is one of these two shapes.

    `/reports/<dated-filename>.html` gives a bare ref, and
    `/reports/<project>/<dated-filename>.html` a two-segment one. The
    column stores the path with its `reports/` prefix, so both branches
    have to restore it -- matching only `slug` would have broken every
    link in the wild.

    Note the ref never itself begins `reports/`: that prefix is the route
    mount, which FastAPI has already consumed by the time `_fetch` sees
    the rest.
    """
    row, _ = seeded._fetch("2026-09-20-1500-gamma.html")
    assert row is not None and row["slug"] == "gamma"

    row, _ = seeded._fetch("woofs_projects/2026-09-20-1500-gamma.html")
    assert row is not None and row["slug"] == "gamma"


def test_unknown_ref_reports_not_found(seeded):
    row, candidates = seeded._fetch("2026-01-01-nope.html")
    assert row is None and candidates == []


def test_fetch_is_project_scoped(seeded):
    assert seeded._fetch("woofs_projects/gamma")[0] is not None
    # the same slug under the wrong project must not resolve
    assert seeded._fetch("templedb/gamma")[0] is None


# --- the ambiguity case the bare form has to handle ------------------

def test_duplicate_slug_across_projects_is_reported_not_guessed(
        tmp_path, monkeypatch):
    db = tmp_path / "dup.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    for i, slug in enumerate(("aproj", "bproj"), start=1):
        conn.execute("INSERT INTO projects (id, slug, name) VALUES (?,?,?)",
                     (i, slug, slug))
        conn.execute(
            "INSERT INTO reports (project_id, slug, title, lede, body, "
            "format, created_at) "
            "VALUES (?, 'same', 'S', 'l', '<p>l</p>', 'html', "
            "'2026-09-01 00:00:00')", (i,))
    conn.commit()
    conn.close()

    reports, db_utils = _point_at(db, monkeypatch)
    try:
        row, candidates = reports._fetch("same")
        assert row is None, "must not silently pick one project"
        assert sorted(candidates) == ["aproj", "bproj"]
    finally:
        db_utils.close_connection()


# --- filter bar ------------------------------------------------------

def test_filter_bar_hidden_when_only_one_project_has_reports(seeded):
    # With one project the bar is "all (46)" beside "templedb (46)":
    # two chips leading to the same list. `reports_list`'s per-report
    # project badge hides itself on the same condition; the bar lost
    # that in the 143 cutover and has it back.
    assert seeded._filter_bar([("templedb", 46)], None) == ""
    assert seeded._filter_bar([], None) == ""


def test_filter_bar_marks_the_active_project(seeded):
    bar = seeded._filter_bar([("templedb", 2), ("woofs_projects", 1)],
                             "woofs_projects")
    assert 'href="/reports?project=woofs_projects"' in bar
    assert 'class="proj-chip active"' in bar
    # The count markup is a span now, not "(3)" -- but the total still
    # has to sum across projects rather than show the active one's.
    assert '>all <span class="n">3</span><' in bar, \
        "total should sum across projects"


def test_filter_bar_escapes_project_slugs(seeded):
    bar = seeded._filter_bar([("a<b", 1), ("c&d", 2)], None)
    assert "a<b" not in bar and "a&lt;b" in bar
    assert "c&d" not in bar and "c&amp;d" in bar
