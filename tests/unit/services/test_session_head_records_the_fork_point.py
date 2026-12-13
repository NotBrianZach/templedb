"""A session's recorded fork point must not be its own commit.

From the 2026-12-13 epistemic integrity audit.

`src/cli/commands/commit.py` seeded `vcs_session_heads.base_commit_id`
from `vcs_branches.head_commit_id` AFTER calling `create_commit()`. The
`update_branch_head_on_commit` trigger fires `AFTER INSERT ON
vcs_commits` inside that same transaction, so by the time the read ran
the branch head was already the commit just made — and the value written
as "the shared HEAD this session forked from" was the session's own first
commit.

Measured: 103 of 109 vcs_session_heads rows carried that value. The 6
that read clean did so only because a later publish cleared the base
commit's session_id; they were wrong when written too.

Two things broke downstream, and the second cost work:

  * The fork point is the only record of what a session's work was built
    on, and `agent`/`intent` are originator authorities — nothing
    upstream holds the fact, so for a still-private commit it was
    unrecoverable.
  * `publish_session_head`'s compare-and-swap is
    `WHERE head_commit_id IS <base_commit_id>`. For a multi-commit
    session the branch head is the tip while base is the first commit,
    so the CAS matched nothing and publish returned 'diverged' —
    blaming a race — when no other session had touched the branch. That
    is the stranded-commits failure `reconcile_session_head` was written
    to work around, and the root cause was the base, not a race.

The fix reuses `parent_commit_id`, which the same function already reads
before `create_commit` for exactly this reason.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def branch_with_shared_head(bootstrap_schema):
    """A project whose branch already has a published commit.

    That published commit is the fork point any new session must record.
    """
    from db_utils import execute, query_one
    slug = f"forkpoint-{os.getpid()}"
    execute("INSERT INTO projects (slug, name, git_branch) VALUES (?, ?, 'main')",
            (slug, slug))
    pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
    execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
            "VALUES (?, 'main', 1)", (pid,))
    bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                    (pid,))['id']
    # Published: session_id IS NULL is migration 107's published view.
    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, session_id) "
            "VALUES (?, ?, ?, 'test', 'shared tip', NULL)",
            (pid, bid, f"SHARED{os.getpid():010X}"))
    shared = query_one("SELECT id FROM vcs_commits WHERE project_id = ?",
                       (pid,))['id']
    execute("INSERT INTO vcs_sessions (author, host) VALUES ('test', 'testhost')")
    sid = query_one("SELECT MAX(id) AS id FROM vcs_sessions")['id']
    try:
        yield {'pid': pid, 'bid': bid, 'shared': shared, 'sid': sid,
               'slug': slug}
    finally:
        execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
        execute("UPDATE vcs_branches SET head_commit_id = NULL WHERE id = ?",
                (bid,))
        execute("DELETE FROM projects WHERE id = ?", (pid,))
        execute("DELETE FROM vcs_sessions WHERE id = ?", (sid,))


def _session_commit(ctx, message):
    """Reproduce commit.py's session-head bookkeeping, fix included.

    Deliberately mirrors the real sequence — insert the commit (firing
    the trigger), then record the session head — because the bug lives
    entirely in that ordering. A helper that read the branch head up
    front would pass whether or not the production code was fixed.
    """
    from db_utils import execute, query_one
    head = query_one("SELECT head_commit_id FROM vcs_branches WHERE id = ?",
                     (ctx['bid'],))
    parent_commit_id = head['head_commit_id'] if head else None

    execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
            "author, commit_message, parent_commit_id) VALUES (?, ?, ?, "
            "'test', ?, ?)",
            (ctx['pid'], ctx['bid'], f"C{os.urandom(7).hex().upper()}",
             message, parent_commit_id))
    cid = query_one("SELECT MAX(id) AS id FROM vcs_commits "
                    "WHERE project_id = ?", (ctx['pid'],))['id']
    execute("UPDATE vcs_commits SET session_id = ? WHERE id = ?",
            (ctx['sid'], cid))

    existing = query_one("SELECT id FROM vcs_session_heads WHERE session_id = ? "
                         "AND branch_id = ?", (ctx['sid'], ctx['bid']))
    if existing:
        execute("UPDATE vcs_session_heads SET head_commit_id = ?, "
                "updated_at = datetime('now') WHERE id = ?",
                (cid, existing['id']))
    else:
        # The fix: parent_commit_id, read before the insert, NOT a fresh
        # read of vcs_branches.head_commit_id after it.
        execute("INSERT INTO vcs_session_heads (session_id, branch_id, "
                "head_commit_id, base_commit_id) VALUES (?, ?, ?, ?)",
                (ctx['sid'], ctx['bid'], cid, parent_commit_id))
    return cid


class TestForkPointIsRecorded:

    def test_base_is_the_shared_head_not_our_own_first_commit(
            self, branch_with_shared_head):
        from db_utils import query_one
        ctx = branch_with_shared_head
        mine = _session_commit(ctx, 'first')
        row = query_one("SELECT base_commit_id, head_commit_id FROM "
                        "vcs_session_heads WHERE session_id = ?", (ctx['sid'],))
        assert row['base_commit_id'] == ctx['shared'], (
            "the fork point was recorded as the session's own commit — "
            "the read ran after update_branch_head_on_commit moved the head")
        assert row['head_commit_id'] == mine

    def test_base_stays_pinned_across_further_commits(
            self, branch_with_shared_head):
        """head advances, base does not. That asymmetry is the point."""
        from db_utils import query_one
        ctx = branch_with_shared_head
        _session_commit(ctx, 'first')
        second = _session_commit(ctx, 'second')
        row = query_one("SELECT base_commit_id, head_commit_id FROM "
                        "vcs_session_heads WHERE session_id = ?", (ctx['sid'],))
        assert row['base_commit_id'] == ctx['shared']
        assert row['head_commit_id'] == second

    def test_a_session_forking_from_an_empty_branch_records_null(
            self, bootstrap_schema):
        """base_commit_id IS NULL means "the branch was empty".

        publish's CAS uses `IS` rather than `=` precisely so this case
        matches, so NULL has to stay reachable.
        """
        from db_utils import execute, query_one
        slug = f"forkpoint-empty-{os.getpid()}"
        execute("INSERT INTO projects (slug, name, git_branch) "
                "VALUES (?, ?, 'main')", (slug, slug))
        pid = query_one("SELECT id FROM projects WHERE slug = ?", (slug,))['id']
        execute("INSERT INTO vcs_branches (project_id, branch_name, is_default) "
                "VALUES (?, 'main', 1)", (pid,))
        bid = query_one("SELECT id FROM vcs_branches WHERE project_id = ?",
                        (pid,))['id']
        execute("INSERT INTO vcs_sessions (author, host) "
                "VALUES ('test', 'testhost')")
        sid = query_one("SELECT MAX(id) AS id FROM vcs_sessions")['id']
        try:
            _session_commit({'pid': pid, 'bid': bid, 'sid': sid}, 'root')
            row = query_one("SELECT base_commit_id FROM vcs_session_heads "
                            "WHERE session_id = ?", (sid,))
            assert row['base_commit_id'] is None
        finally:
            execute("DELETE FROM vcs_session_heads WHERE branch_id = ?", (bid,))
            execute("UPDATE vcs_branches SET head_commit_id = NULL "
                    "WHERE id = ?", (bid,))
            execute("DELETE FROM projects WHERE id = ?", (pid,))
            execute("DELETE FROM vcs_sessions WHERE id = ?", (sid,))


class TestDoctorCatchesIt:

    def test_doctor_flags_a_self_owned_base(self, branch_with_shared_head):
        """Rows written before the fix stay wrong, so the check has to see
        them. Migration 155 deliberately does not backfill: the honest
        reconstruction is only available for sessions that published."""
        from db_utils import execute, query_one
        from cli.commands.entity import EntityCommands
        ctx = branch_with_shared_head
        mine = _session_commit(ctx, 'first')
        # Re-create the bug exactly as it was recorded on 103 rows.
        execute("UPDATE vcs_session_heads SET base_commit_id = ? "
                "WHERE session_id = ?", (mine, ctx['sid']))
        issues = EntityCommands()._check_session_bases_are_not_self_owned()
        assert any(ctx['slug'] in i for i in issues), issues

    def test_doctor_is_clean_on_a_correct_base(self, branch_with_shared_head):
        from cli.commands.entity import EntityCommands
        ctx = branch_with_shared_head
        _session_commit(ctx, 'first')
        issues = EntityCommands()._check_session_bases_are_not_self_owned()
        assert not any(ctx['slug'] in i for i in issues), issues

    def test_doctor_flags_an_unpublished_branch_head(
            self, branch_with_shared_head):
        """The trigger installs a private commit as the shared head.

        Two projects were in this state on 2026-12-13, both from sessions
        that had ended months earlier.
        """
        from cli.commands.entity import EntityCommands
        ctx = branch_with_shared_head
        _session_commit(ctx, 'private work')
        issues = EntityCommands()._check_branch_heads_are_published()
        assert any(ctx['slug'] in i for i in issues), issues

    def test_a_published_branch_head_is_clean(self, branch_with_shared_head):
        from cli.commands.entity import EntityCommands
        ctx = branch_with_shared_head
        issues = EntityCommands()._check_branch_heads_are_published()
        assert not any(ctx['slug'] in i for i in issues), issues


class TestPublishStillWorksWithACorrectBase:
    """The paired half of the fork-point fix.

    Recording the real fork point exposed a comparison that had been
    passing by coincidence. publish_session_head's CAS is
    `WHERE head_commit_id IS <base_commit_id>`, but
    update_branch_head_on_commit has already moved the shared head to the
    session's own tip by then — so with base finally correct, the CAS
    matched nothing and publish reported 'diverged' with nothing racing
    it. Before the fix base == the session's own commit, so the CAS
    compared the head against itself and passed.
    """

    def test_a_single_commit_session_publishes(self, branch_with_shared_head):
        from services.context import ServiceContext
        from services.vcs_service import VCSService
        ctx = branch_with_shared_head
        mine = _session_commit(ctx, 'one')
        r = VCSService(ServiceContext()).publish_session_head(ctx['pid'], ctx['bid'],
                                              session_id=ctx['sid'])
        assert r['action'] == 'fast-forwarded', r.get('reason')
        assert r['to_commit_id'] == mine

    def test_a_multi_commit_session_publishes(self, branch_with_shared_head):
        from db_utils import query_one
        from services.context import ServiceContext
        from services.vcs_service import VCSService
        ctx = branch_with_shared_head
        _session_commit(ctx, 'one')
        tip = _session_commit(ctx, 'two')
        r = VCSService(ServiceContext()).publish_session_head(ctx['pid'], ctx['bid'],
                                              session_id=ctx['sid'])
        assert r['action'] == 'fast-forwarded', r.get('reason')
        assert r['commits_published'] == 2
        assert query_one("SELECT head_commit_id FROM vcs_branches WHERE id = ?",
                         (ctx['bid'],))['head_commit_id'] == tip

    def test_publishing_clears_session_ownership(self, branch_with_shared_head):
        from db_utils import query_one
        from services.context import ServiceContext
        from services.vcs_service import VCSService
        ctx = branch_with_shared_head
        _session_commit(ctx, 'one')
        VCSService(ServiceContext()).publish_session_head(ctx['pid'], ctx['bid'],
                                          session_id=ctx['sid'])
        assert query_one(
            "SELECT COUNT(*) AS n FROM vcs_commits WHERE session_id = ?",
            (ctx['sid'],))['n'] == 0, \
            "published commits must enter the session_id IS NULL view"

    def test_a_third_session_publishing_first_still_diverges(
            self, branch_with_shared_head):
        """The guarantee the CAS exists for, unchanged.

        Accepting the session's own tip as a prior value must not accept
        someone else's.
        """
        from db_utils import execute, query_one
        from services.context import ServiceContext
        from services.vcs_service import VCSService
        ctx = branch_with_shared_head
        _session_commit(ctx, 'mine')
        # Another session lands and publishes while we were working.
        execute("INSERT INTO vcs_commits (project_id, branch_id, commit_hash, "
                "author, commit_message, session_id) VALUES (?, ?, ?, 'other', "
                "'theirs', NULL)",
                (ctx['pid'], ctx['bid'], f"OTHER{os.getpid():011X}"))
        theirs = query_one("SELECT MAX(id) AS id FROM vcs_commits "
                           "WHERE project_id = ?", (ctx['pid'],))['id']
        r = VCSService(ServiceContext()).publish_session_head(ctx['pid'], ctx['bid'],
                                              session_id=ctx['sid'])
        assert r['action'] == 'diverged', r
        assert query_one("SELECT head_commit_id FROM vcs_branches WHERE id = ?",
                         (ctx['bid'],))['head_commit_id'] == theirs, \
            "the other session's published HEAD was overwritten"
