#!/usr/bin/env python3
"""
VCS Service - Business logic for version control operations

Handles staging, committing, branching, and diff operations for
database-native version control.
"""
import os
import socket
import sqlite3
import subprocess
from typing import List, Dict, Any, Optional

from services.base import BaseService
from error_handler import ResourceNotFoundError, ValidationError



def format_conflict_refusal(project_slug: str, paths: List[str]) -> List[str]:
    """The lines every commit path prints when it refuses on conflicts.

    Three paths reach a commit — `vcs commit -p`, the workspace diff
    `templedb commit <dir>`, and `publish run` — and each has its own
    renderer for everything else. Three near-identical conflict messages
    is how two of them drift, and a refusal whose wording depends on
    which command you reached it through is the kind of thing that gets
    read as three different problems.

    Returns lines rather than printing so each caller routes them
    through whatever it already uses (logger.error, print, the JSON
    emitter) without this function knowing about any of them.
    """
    lines = [
        f"Refusing to commit: {len(paths)} file(s) are in conflict and "
        f"nobody has settled them.",
    ]
    lines.extend(f"  CONFLICT  {p}" for p in paths[:10])
    if len(paths) > 10:
        lines.append(f"  ... and {len(paths) - 10} more")
    lines.extend([
        "  Their working-state content is conflict-marker text — "
        "'<<<<<<< ours' and the rest — which is neither side's content.",
        f"  Settle them:      templedb vcs reset {project_slug} --all",
        "                    (drops the markers, keeps the content the "
        "database already holds)",
        "  Or commit them:   --allow-conflicts",
    ])
    return lines


class VCSService(BaseService):
    """
    Service layer for version control operations.

    Provides business logic for staging, committing, and managing
    version control state independent of CLI presentation.
    """

    def __init__(self, context):
        super().__init__()
        self.ctx = context
        self.project_repo = context.project_repo

        # Import VCSRepository on demand
        from repositories import VCSRepository
        self.vcs_repo = VCSRepository()

    def get_project(self, slug: str) -> Dict[str, Any]:
        """Get project by slug or raise error"""
        project = self.project_repo.get_by_slug(slug)
        if not project:
            raise ResourceNotFoundError(
                f"Project '{slug}' not found",
                solution="Run 'templedb project list' to see available projects"
            )
        return project

    def get_default_branch(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Get default branch for a project"""
        branches = self.vcs_repo.get_branches(project_id)
        return next((b for b in branches if b.get('is_default')), None)

    def get_current_branch(self, project_id: int) -> Optional[Dict[str, Any]]:
        """Get active branch, falling back to default."""
        branch = self.vcs_repo.get_active_branch(project_id)
        if not branch:
            branch = self.get_default_branch(project_id)
        return branch

    # ------------------------------------------------------------------
    # Session-scoped staging (Phase 1)
    # See reports/2026-08-20-session-scoped-vcs-staging-design.html
    # ------------------------------------------------------------------

    def _resolve_author(self) -> str:
        """TEMPLEDB_AUTHOR env → git config user.name → 'unknown'."""
        author = os.environ.get("TEMPLEDB_AUTHOR", "").strip()
        if author:
            return author
        try:
            result = subprocess.run(
                ["git", "config", "user.name"],
                capture_output=True, text=True, timeout=5,
            )
            name = result.stdout.strip()
            if name:
                return name
        except Exception:
            pass
        return "unknown"

    # -- Session identity (agent-safe cross-invocation sharing) --

    def set_session_override(self, value: Optional[str]) -> None:
        """Pin session identity from an explicit `--session <id|name>`.

        Takes precedence over TEMPLEDB_SESSION_ID / TEMPLEDB_SESSION so a
        caller can name the session at the call site instead of threading
        an env var through a wrapper. An all-digits value is an exact id;
        anything else is a declared name, resolved and auto-created
        exactly like TEMPLEDB_SESSION.

        Deliberately *not* a stored pin. The override lives for the
        duration of this process only, so it carries none of the hidden
        global state that got the `session.pin` file removed — the whole
        point is that the identity is visible in the command you typed.
        """
        value = (value or "").strip()
        self._session_override = value or None
        if value:
            # Drop any identity resolved before the flag was applied, so
            # the override wins over the per-instance cache too.
            self._current_session = None

    def get_current_session(self) -> Dict[str, Any]:
        """Resolve the current VCS session, reusing or creating as needed.

        Resolution order:
          0. `--session <id|name>` flag, via set_session_override() — an
             explicit caller-side pin that outranks both env vars
          1. TEMPLEDB_SESSION_ID env var (must reference a live session row)
          2. Implicit session cached on this service instance
          3. TEMPLEDB_SESSION env var (declared name; migration 108
             renamed the underlying column from context to name)
          4. Existing active session for (author, host, sid=session-leader PID)
             started within the last 24 hours — so sequential shell
             invocations (`vcs add X; vcs commit`) share one session, AND
             so bash command substitution `$(templedb ...)` inside a loop
             doesn't fan out into one session per subshell fork
          5. Fallback: same lookup keyed on PPID (backwards compat with
             sessions created before the SID switch)
          6. New implicit session named '<host>-<sid>-<short-ts>'

        Why SID and not PPID: `os.getppid()` returns the immediate parent,
        which for `x=$(templedb ...)` is a bash-forked subshell with a
        fresh PID. Session leader (`os.getsid(0)`) is inherited from the
        controlling terminal's shell and stable across `$(...)` /
        pipeline / nested-subshell invocations within one terminal — the
        actual notion of "same interactive session" we want.

        Why TEMPLEDB_SESSION for agents: Claude Code and similar wrappers
        spawn each Bash tool call under its own SID and don't propagate
        env vars, so a per-turn shell would fan out into one session per
        call. Declaring TEMPLEDB_SESSION=<name> in the launcher env pins
        the identity across those shells.
        """
        cached = getattr(self, "_current_session", None)
        if cached:
            return cached

        # An explicit --session flag outranks the env vars; when it is
        # set the environment is not consulted at all, so a stray
        # TEMPLEDB_SESSION_ID in the wrapper cannot shadow what the
        # caller typed. Digits mean an exact id, anything else a name.
        override = getattr(self, "_session_override", None)
        if override:
            origin = "--session"
            requested_id = override if override.isdigit() else ""
            requested_name = "" if override.isdigit() else override
        else:
            origin = "TEMPLEDB_SESSION_ID"
            requested_id = os.environ.get("TEMPLEDB_SESSION_ID", "").strip()
            requested_name = os.environ.get("TEMPLEDB_SESSION", "").strip()

        if requested_id:
            try:
                sid = int(requested_id)
            except ValueError:
                raise ValidationError(
                    f"{origin} must be an integer, got {requested_id!r}"
                )
            # `ended_at IS NULL` is the point: this lookup used to accept
            # an ended session, contradicting both the error message
            # below and CheckoutRepository.current_session_id(), which
            # has always required liveness. The split let staging adopt a
            # dead session that checkout-role resolution then refused —
            # one way "ending a session strands the next publish" shows
            # up. Fixed 2026-10-07.
            row = self.vcs_repo.query_one(
                "SELECT * FROM vcs_sessions WHERE id = ? AND ended_at IS NULL",
                (sid,)
            )
            if not row:
                raise ResourceNotFoundError(
                    f"{origin}={sid} references no live session",
                    solution=(
                        "Pick a live id from 'templedb vcs session list --active', "
                        "or start one with 'templedb vcs session start --name <name>'"
                        if override else
                        "Run 'templedb vcs session start' to create one, or unset the env var"
                    ),
                )
            self._current_session = dict(row)
            return self._current_session

        author = self._resolve_author()
        host = socket.gethostname()

        # Step 2.5 (declared identity — migration 103 introduced this,
        # migration 108 renamed context->name): TEMPLEDB_SESSION.
        # Sessions sharing (author, host, name) share identity even
        # across fresh shells with different session-leader PIDs. This
        # is the agent-workflow answer: one env var in the wrapper's
        # settings, no pin file, no runtime detection. If two agents
        # want isolation on the same host, they pick different names.
        session_name = requested_name
        if session_name:
            existing = self.vcs_repo.query_one(
                """
                SELECT * FROM vcs_sessions
                 WHERE ended_at IS NULL
                   AND author = ? AND host = ? AND name = ?
                 ORDER BY id DESC LIMIT 1
                """,
                (author, host, session_name),
            )
            if existing:
                self._current_session = dict(existing)
                return self._current_session
            # No existing session for this name — auto-create one.
            try:
                key_pid = os.getsid(0)
            except (AttributeError, OSError):
                key_pid = os.getppid()
            self.vcs_repo.execute(
                """
                INSERT INTO vcs_sessions (name, author, host, pid)
                VALUES (?, ?, ?, ?)
                """,
                (session_name, author, host, key_pid),
            )
            row = self.vcs_repo.query_one(
                "SELECT * FROM vcs_sessions WHERE id = last_insert_rowid()"
            )
            self._current_session = dict(row)
            return self._current_session

        try:
            sid = os.getsid(0)  # session-leader PID (stable across subshells)
        except (AttributeError, OSError):
            sid = os.getppid()  # non-POSIX fallback (Windows, etc.)

        existing = self.vcs_repo.query_one(
            """
            SELECT * FROM vcs_sessions
            WHERE ended_at IS NULL
              AND author = ? AND host = ? AND pid = ?
              AND started_at > datetime('now', '-1 day')
            ORDER BY id DESC LIMIT 1
            """,
            (author, host, sid),
        )
        if existing:
            self._current_session = dict(existing)
            return self._current_session

        # Backwards-compat fallback: look for a session keyed on PPID
        # (from before the SID switch). Prevents duplicate session
        # creation for shells that already have an active PPID-keyed row.
        ppid = os.getppid()
        if ppid != sid:
            existing = self.vcs_repo.query_one(
                """
                SELECT * FROM vcs_sessions
                WHERE ended_at IS NULL
                  AND author = ? AND host = ? AND pid = ?
                  AND started_at > datetime('now', '-1 day')
                ORDER BY id DESC LIMIT 1
                """,
                (author, host, ppid),
            )
            if existing:
                self._current_session = dict(existing)
                return self._current_session

        session = self._create_session(name=self._implicit_session_name(sid))
        self._current_session = session
        return session

    def _implicit_session_name(self, key_pid: Optional[int] = None) -> str:
        host = socket.gethostname()
        if key_pid is None:
            try:
                key_pid = os.getsid(0)
            except (AttributeError, OSError):
                key_pid = os.getppid()
        ts = self.vcs_repo.query_one(
            "SELECT strftime('%Y%m%d-%H%M%S', 'now') AS ts"
        )["ts"]
        return f"{host}-{key_pid}-{ts}"

    def _create_session(
        self, name: Optional[str] = None, author: Optional[str] = None
    ) -> Dict[str, Any]:
        author = author or self._resolve_author()
        # pid column stores session-leader PID (os.getsid), which is
        # stable across bash subshell forks and command substitution.
        # See get_current_session for the reuse lookup.
        try:
            key_pid = os.getsid(0)
        except (AttributeError, OSError):
            key_pid = os.getppid()
        self.vcs_repo.execute(
            """
            INSERT INTO vcs_sessions (name, author, host, pid)
            VALUES (?, ?, ?, ?)
            """,
            (name, author, socket.gethostname(), key_pid),
        )
        row = self.vcs_repo.query_one(
            "SELECT * FROM vcs_sessions WHERE id = last_insert_rowid()"
        )
        return dict(row)

    def start_session(
        self, name: Optional[str] = None, author: Optional[str] = None
    ) -> Dict[str, Any]:
        """Explicitly start a session (for CLI 'vcs session start')."""
        session = self._create_session(name=name, author=author)
        self._current_session = session
        return session

    def end_session(
        self, session_id: int, reason: str = "explicit-end"
    ) -> Dict[str, Any]:
        """Mark a session ended. Does not unstage the session's rows.

        Also finalizes the session's in-flight deploy_stage_runs, which
        nothing else ever closes -- see below.

        If the session has reap_policy='discard' AND a non-empty name,
        also removes any Phase-D per-session workspace directories
        (edit-workspaces/<slug>/<sanitized-name>/) belonging to it.
        Policies 'orphan_stages' / 'preserve' / NULL leave the
        directories alone -- reap_policy is only meant to authorize
        deletion for known-transient sessions.
        """
        # Look up before ending so we still have name + reap_policy
        # (session could be raced-deleted otherwise).
        before = self.vcs_repo.query_one(
            "SELECT name, reap_policy FROM vcs_sessions WHERE id = ?",
            (session_id,),
        )
        self.vcs_repo.execute(
            """
            UPDATE vcs_sessions
            SET ended_at = datetime('now'), ended_reason = ?
            WHERE id = ? AND ended_at IS NULL
            """,
            (reason, session_id),
        )
        # A session's in-flight stage runs die with it, and nothing else
        # ever closes them. deploy_stage_runs rows are finalized by the
        # stage context manager on exit, so a wrapper process that died
        # mid-stage -- or a session reaped by `vcs session gc` -- leaves
        # the row ended_at IS NULL forever, and
        # deploy_stages_have_no_stale_runs counts it for the rest of
        # time. 13 such rows had accumulated by 2026-09-25, every one of
        # them belonging to a session that had already ended, the oldest
        # stuck open since 09-21.
        #
        # Guarded on the table's existence rather than assumed: the
        # canonical migrations/schema.sql is stale and does not define
        # deploy_stage_runs at all, so any DB built from it -- every
        # fixture in tests/vcs/ among them -- would otherwise take an
        # OperationalError here on a perfectly ordinary session end.
        # Only the missing-table case is tolerated; anything else is a
        # real fault and propagates.
        try:
            # Counted with a SELECT rather than taken from execute()'s
            # return: db_utils.execute returns cursor.lastrowid, which is
            # meaningless for an UPDATE. (repositories/base.py documents
            # it as "number of affected rows"; that docstring is wrong.)
            counted = self.vcs_repo.query_one(
                """
                SELECT COUNT(*) AS n FROM deploy_stage_runs
                WHERE session_id = ? AND ended_at IS NULL
                """,
                (session_id,),
            )
            orphaned_stages = int(counted['n']) if counted else 0
            if orphaned_stages:
                self.vcs_repo.execute(
                    """
                    UPDATE deploy_stage_runs
                    SET ended_at = datetime('now'), outcome = 'orphaned'
                    WHERE session_id = ? AND ended_at IS NULL
                    """,
                    (session_id,),
                )
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc):
                raise
            self.logger.debug(
                "deploy_stage_runs absent; skipping orphan close for "
                "session %s", session_id)
            orphaned_stages = 0
        if orphaned_stages:
            self.logger.info(
                "session %s ended with %d in-flight stage run(s); "
                "marked outcome='orphaned'", session_id, orphaned_stages)
        if before and before['name'] and before['reap_policy'] == 'discard':
            self._reap_session_workspaces(before['name'])
        self._retire_empty_edit_checkouts(session_id)
        row = self.vcs_repo.query_one(
            "SELECT * FROM vcs_sessions WHERE id = ?", (session_id,)
        )
        result = dict(row) if row else {}
        result['orphaned_stage_runs'] = orphaned_stages
        return result

    def _retire_empty_edit_checkouts(self, session_id: int) -> None:
        """Deactivate this session's edit rows if their trees hold no work.

        The leak phase 4 exists to close. _reap_session_workspaces only
        fires for reap_policy == 'discard', and that column is NULL on
        all 953 session rows, so in practice ending a session left its
        edit row is_active = 1 with a dead owner — which resolve() counts
        as adoptable. Every reap therefore added an ambiguous candidate:
        the eight sessions reaped on 2026-10-02 took templedb from 1 to 3
        and bza from 1 to 3, and `vcs status` has warned on every
        invocation since.

        Scoped to the ending session's own rows, so this costs one tree
        hashed per session end rather than a sweep of every project. The
        same classification backs `admin checkout-gc`, which is where a
        whole-table pass belongs.

        Never raises. A session must end even if the bookkeeping cannot
        — the same contract _reap_session_workspaces keeps, and for the
        same reason: a half-ended session is worse than an untidy table.
        """
        try:
            from repositories.checkout_repository import CheckoutRepository
            repo = CheckoutRepository()
            rows = [r for r in repo.find_retired_edit_checkouts()
                    if r['session_id'] == session_id]
            for row in rows:
                verdict = repo.classify_edit_tree(
                    row['project_id'], row['checkout_path'])
                if verdict.get('error'):
                    # The directory is already gone, so there is no
                    # content to judge and no tree to protect. Left to
                    # `admin checkout-gc`, which deletes rows pointing
                    # at nothing rather than deactivating them — saying
                    # "keeping, it holds work" about a vanished tree
                    # would be the kind of false message that costs an
                    # afternoon.
                    self.logger.debug(
                        "session %s ended; edit checkout %s has no "
                        "directory, leaving it to admin checkout-gc",
                        session_id, row['checkout_path'])
                    continue
                if verdict['verdict'] == repo.TREE_HAS_WORK:
                    # Left for a human, and the
                    # checkout_roles_are_unambiguous invariant keeps
                    # naming it. Deleting work nobody has looked at is
                    # the one outcome worse than an ambiguous resolve().
                    self.logger.info(
                        "session %s ended; keeping edit checkout %s — it "
                        "holds %d file(s) with content the DB has never "
                        "stored and %d untracked file(s)",
                        session_id, row['checkout_path'],
                        len(verdict['has_work']), len(verdict['untracked']))
                    continue
                repo.deactivate(row['id'])
                self.logger.info(
                    "session %s ended; retired edit checkout row for %s "
                    "(%s). The directory is untouched.",
                    session_id, row['checkout_path'], verdict['verdict'])
        except Exception as e:
            self.logger.warning(
                "Could not retire edit checkouts for session %s: %s",
                session_id, e)

    @staticmethod
    def _reap_session_workspaces(session_name: str) -> None:
        """Remove edit-workspaces/*/<sanitized-name>/ trees for this session.

        Mirrors the sanitizer in cli.commands.edit._session_workspace_component
        so it deletes exactly the directories `templedb edit` would have
        created for a session with this name.
        """
        import re
        import shutil
        from pathlib import Path
        sanitized = re.sub(r"[^a-zA-Z0-9._-]", "_", session_name)
        if not sanitized:
            return
        root = Path.home() / ".config" / "templedb" / "edit-workspaces"
        if not root.exists():
            return
        # Log with the service logger if the module has one; falls back
        # to the global logger otherwise.
        from logger import get_logger as _get_logger
        _log = _get_logger(__name__)
        for slug_dir in root.iterdir():
            if not slug_dir.is_dir():
                continue
            candidate = slug_dir / sanitized
            if candidate.is_dir():
                try:
                    shutil.rmtree(candidate)
                    _log.info(f"Reaped session workspace: {candidate}")
                except OSError as e:
                    _log.warning(f"Could not reap {candidate}: {e}")
                    continue
                # Deactivate the checkouts row alongside the directory.
                # Deleting the tree without this left an is_active=1 row
                # pointing at a path that no longer exists — the dominant
                # source of the 45 dead "active" checkouts counted on
                # 2026-09-24, and a way for get_active_for_project() to
                # hand callers a directory that isn't there.
                try:
                    from db_utils import execute as _execute
                    _execute(
                        "UPDATE checkouts SET is_active = 0 WHERE checkout_path = ?",
                        (str(candidate),))
                except Exception as e:  # never block reaping on bookkeeping
                    _log.warning(
                        f"Reaped {candidate} but could not deactivate its "
                        f"checkouts row: {e}")

    def list_sessions(self, active_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM vcs_sessions"
        if active_only:
            sql += " WHERE ended_at IS NULL"
        sql += " ORDER BY id DESC"
        return [dict(r) for r in self.vcs_repo.query_all(sql)]

    def prune_sessions(
        self, older_than_days: int = 30, dry_run: bool = False
    ) -> Dict[str, Any]:
        """Delete ended sessions older than a threshold, provided nothing
        references them anymore.

        A session is prunable when:
          - ended_at IS NOT NULL (session is ended)
          - ended_at is older than older_than_days ago
          - no vcs_working_state row still has staged_by_session_id = its id
            (all its staged rows have been committed or unstaged)

        Sessions with lingering staged rows are kept — those rows would
        become orphans if we dropped the session, and losing the audit
        trail there matters more than reclaiming the row.
        """
        candidates = self.vcs_repo.query_all(
            """
            SELECT vs.id, vs.name, vs.ended_at, vs.ended_reason,
                   (SELECT COUNT(*) FROM vcs_working_state ws
                    WHERE ws.staged_by_session_id = vs.id) AS lingering
            FROM vcs_sessions vs
            WHERE vs.ended_at IS NOT NULL
              AND vs.ended_at < datetime('now', ?)
            ORDER BY vs.id
            """,
            (f'-{int(older_than_days)} days',),
        )
        prunable = [dict(r) for r in candidates if r['lingering'] == 0]
        kept = [dict(r) for r in candidates if r['lingering'] > 0]

        if not dry_run and prunable:
            ids = [str(s['id']) for s in prunable]
            self.vcs_repo.execute(
                f"DELETE FROM vcs_sessions WHERE id IN ({','.join('?' for _ in ids)})",
                tuple(int(i) for i in ids),
            )

        return {
            'pruned': prunable,
            'kept_with_staged_rows': kept,
            'dry_run': dry_run,
        }

    def gc_stale_sessions(
        self, older_than_hours: int = 24, dry_run: bool = False
    ) -> Dict[str, Any]:
        """Auto-end sessions with no staged rows that haven't been
        touched in `older_than_hours` hours.

        Complements `prune_sessions` (which deletes ENDED sessions):
        this closes active-but-stale sessions so they don't
        accumulate. Agents that spawn short-lived shells create a
        new session per invocation (SID differs per subshell), so
        without this the vcs_sessions table grows unbounded.

        A session is stale when:
          - ended_at IS NULL (still active)
          - started_at < older_than_hours ago
          - no vcs_working_state row references it

        Sessions with pending staged work are LEFT ACTIVE — user
        might commit later. This function only reclaims sessions
        that never wrote anything.
        """
        candidates = self.vcs_repo.query_all(
            """
            SELECT vs.id, vs.name, vs.started_at
              FROM vcs_sessions vs
             WHERE vs.ended_at IS NULL
               AND vs.started_at < datetime('now', ?)
               AND NOT EXISTS (
                   SELECT 1 FROM vcs_working_state ws
                    WHERE ws.staged_by_session_id = vs.id
               )
            """,
            (f'-{int(older_than_hours)} hours',),
        )
        ended = [dict(r) for r in candidates]
        if not dry_run and ended:
            ids = [int(s['id']) for s in ended]
            self.vcs_repo.execute(
                f"""UPDATE vcs_sessions
                       SET ended_at = datetime('now'),
                           ended_reason = 'gc-stale'
                     WHERE id IN ({','.join('?' for _ in ids)})""",
                tuple(ids),
            )
        return {'ended': ended, 'dry_run': dry_run}

    def reap_stale_sessions(self, dry_run: bool = False) -> Dict[str, Any]:
        """Apply each session's declared reap_policy to its staged rows.

        Migration 105 introduced expected_lifetime_seconds + reap_policy
        but only end_session (#905) wired the 'discard' branch for
        workspace teardown. This is the vcs_working_state counterpart:
        a session that has outlived its declared lifetime is closed and
        its stages are actioned per its policy. Without it, the
        'N file(s) staged in other sessions' footer grows unbounded --
        which was Migration 105's original motivation.

        Selection: still-active sessions whose started_at is older than
        COALESCE(expected_lifetime_seconds, 86400) seconds ago. Handles
        sessions WITH staged rows (unlike gc_stale_sessions, which only
        reaps stage-free sessions).

        Policy actions on vcs_working_state rows staged by the session:
          'orphan_stages' (default when NULL) -> SET staged_by_session_id
                                                = NULL; rows re-surface
                                                as "modified" in status.
          'preserve'                          -> leave rows intact.
          'discard'                           -> DELETE the rows and
                                                (via end_session hook)
                                                remove edit-workspaces
                                                trees named after this
                                                session.

        All actions in one transaction per session to keep the
        state-transition atomic.
        """
        candidates = self.vcs_repo.query_all(
            """
            SELECT vs.id, vs.name, vs.author, vs.host, vs.started_at,
                   vs.expected_lifetime_seconds AS lifetime,
                   COALESCE(vs.reap_policy, 'orphan_stages') AS policy,
                   (SELECT COUNT(*) FROM vcs_working_state ws
                    WHERE ws.staged_by_session_id = vs.id) AS staged_rows
              FROM vcs_sessions vs
             WHERE vs.ended_at IS NULL
               AND (strftime('%s', 'now') - strftime('%s', vs.started_at))
                     > COALESCE(vs.expected_lifetime_seconds, 86400)
             ORDER BY vs.id
            """
        )
        results = []
        for r in candidates:
            action = {
                'id': r['id'],
                'name': r['name'],
                'author': r['author'],
                'host': r['host'],
                'started_at': r['started_at'],
                'policy': r['policy'],
                'staged_rows': r['staged_rows'],
                'orphaned': 0,
                'discarded': 0,
                'preserved': 0,
            }
            if not dry_run:
                sid = int(r['id'])
                policy = r['policy']
                staged = int(r['staged_rows'])
                if policy == 'discard':
                    self.vcs_repo.execute(
                        "DELETE FROM vcs_working_state WHERE staged_by_session_id = ?",
                        (sid,),
                    )
                    action['discarded'] = staged
                elif policy == 'preserve':
                    action['preserved'] = staged
                else:
                    # 'orphan_stages' or unrecognized -> orphan
                    self.vcs_repo.execute(
                        "UPDATE vcs_working_state SET staged_by_session_id = NULL "
                        "WHERE staged_by_session_id = ?",
                        (sid,),
                    )
                    action['orphaned'] = staged

                # end the session (end_session handles 'discard'
                # workspace-tree cleanup via _reap_session_workspaces).
                self.end_session(sid, reason='stale-timeout')
            results.append(action)

        return {
            'reaped': results,
            'dry_run': dry_run,
            'count': len(results),
        }

    def reconcile_session_head(
        self,
        branch_id: int,
        session_id: Optional[int] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Re-base a session's private HEAD onto the current shared HEAD.

        publish_session_head refuses when another session has advanced the
        shared HEAD past this session's fork point, and tells the caller to
        "rebase this session's commits onto the current shared HEAD". Until
        2026-10-11 there was no command that did that: `vcs` had no rebase
        or reconcile, publish's --force is a deprecated no-op, and
        --push-anyway ships content with no commit rows. So a session that
        lost the race had no way back and its commits stayed unpublishable
        — session #1060 sat with 6 stranded commits for that reason.

        What makes the obvious fix wrong: commit ids are global and
        interleave across sessions. With six sessions committing at once,
        session 1064 held base=1209 head=1227 while the shared HEAD was
        1228 (another session's commit). Simply moving base to 1228 would
        let publish's CAS set the shared HEAD to 1227 — backwards, dropping
        1228 from the branch. So the new head is max(shared, session tip):
        never behind what someone else already published, and still ahead
        when this session genuinely has the newest commit.

        That is sound because a templedb commit is a content snapshot
        rather than a diff, and materialize reads current file_contents
        rather than replaying commits. Interleaved commits from different
        sessions do not have to be ordered against each other to be
        correct; the branch head only has to name the latest one.

        Itself a compare-and-swap, for the same reason publish is: the
        shared HEAD is read and then written, and a third session
        publishing in between would otherwise be silently overwritten.
        """
        if session_id is None:
            session_id = self.get_current_session()['id']

        session_head = self.vcs_repo.query_one(
            "SELECT id, head_commit_id, base_commit_id FROM vcs_session_heads "
            "WHERE session_id = ? AND branch_id = ?",
            (session_id, branch_id),
        )
        if not session_head:
            return {'ok': True, 'action': 'no-op', 'reason':
                    'no vcs_session_heads row for (session, branch)'}

        shared = self.vcs_repo.query_one(
            "SELECT head_commit_id FROM vcs_branches WHERE id = ?",
            (branch_id,))
        shared_head = shared['head_commit_id'] if shared else None

        if shared_head == session_head['base_commit_id']:
            return {'ok': True, 'action': 'no-op',
                    'shared_head': shared_head,
                    'session_base': session_head['base_commit_id'],
                    'reason': 'already based on the shared HEAD; '
                              'publish will fast-forward as-is'}

        # The session's own commits, which are what publish will mark
        # published. Max rather than the recorded head_commit_id: the
        # recorded value is the tip as of the last commit, and this is the
        # value the CAS will write.
        own = self.vcs_repo.query_one(
            "SELECT MAX(id) AS tip, COUNT(*) AS n FROM vcs_commits "
            "WHERE session_id = ? AND branch_id = ?",
            (session_id, branch_id))
        own_tip = own['tip'] if own else None
        own_n = int(own['n']) if own and own['n'] else 0

        candidates = [c for c in (shared_head, own_tip) if c is not None]
        new_head = max(candidates) if candidates else None

        result = {
            'ok': True,
            'action': 'reconciled',
            'session_commits': own_n,
            'old_base': session_head['base_commit_id'],
            'new_base': shared_head,
            'old_head': session_head['head_commit_id'],
            'new_head': new_head,
            'shared_head': shared_head,
            'would_regress': bool(
                shared_head is not None and own_tip is not None
                and own_tip < shared_head),
        }
        if dry_run:
            result['action'] = 'dry-run'
            return result

        from db_utils import execute_rowcount
        # `IS` not `=` so a session that forked from an empty branch
        # (base_commit_id IS NULL) matches, the same reason publish uses it.
        changed = execute_rowcount(
            "UPDATE vcs_session_heads SET base_commit_id = ?, "
            "head_commit_id = ? WHERE id = ? AND base_commit_id IS ?",
            (shared_head, new_head, session_head['id'],
             session_head['base_commit_id']))
        if not changed:
            result['ok'] = False
            result['action'] = 'raced'
            result['reason'] = (
                'the session head row changed while reconciling; '
                'another publish or commit landed. Re-run.')
        return result

    def publish_session_head(
        self,
        project_id: int,
        branch_id: int,
        session_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fast-forward the session's private HEAD onto the shared branch HEAD.

        Phase B of the session-scoping work. Sessions accumulate commits
        under their own vcs_session_heads row; this method reconciles
        that private tip back into the shared branch, or refuses if the
        shared HEAD has moved past the session's fork point.

        Args:
            project_id: unused here (branch_id is unique across projects)
                but taken so callers can pass the shape they already have.
            branch_id: branch to reconcile
            session_id: session whose head is being published; defaults
                to the current session.

        Returns:
            {
                'ok': bool,
                'action': 'fast-forwarded' | 'no-op' | 'diverged',
                'from_commit_id': Optional[int],
                'to_commit_id': Optional[int],
                'commits_published': int,   # number of vcs_commits rows whose session_id was cleared
                'shared_head': Optional[int],
                'session_base': Optional[int],
                'reason': Optional[str],
            }

        Fast-forward is refused when shared HEAD != session_base — the
        caller must reconcile (rebase / merge / fetch-then-recommit)
        before publishing. This is the intentional "fail" side of
        fast-forward-or-fail.
        """
        if session_id is None:
            session_id = self.get_current_session()['id']

        session_head = self.vcs_repo.query_one(
            "SELECT id, head_commit_id, base_commit_id FROM vcs_session_heads "
            "WHERE session_id = ? AND branch_id = ?",
            (session_id, branch_id),
        )
        if not session_head:
            return {
                'ok': True,
                'action': 'no-op',
                'from_commit_id': None,
                'to_commit_id': None,
                'commits_published': 0,
                'shared_head': None,
                'session_base': None,
                'reason': 'no vcs_session_heads row for (session, branch)',
            }

        # Fast-forward is a compare-and-swap on vcs_branches.head_commit_id.
        # `IS` (not `=`) matches NULL correctly — a session that started on
        # an empty branch has base_commit_id IS NULL. Reading + updating
        # separately would race: two concurrent publishers could both pass
        # a pre-check and the second would silently overwrite the first.
        #
        # Two accepted prior values, not one, and the second is not a
        # weakening. `update_branch_head_on_commit` fires AFTER INSERT ON
        # vcs_commits unconditionally, so by the time a session publishes,
        # the shared head is already its OWN tip — the trigger installed
        # it at commit time. Comparing only against base_commit_id
        # therefore never matched, and publish returned 'diverged' with
        # nothing racing it.
        #
        # That went unnoticed because the bug this is paired with hid it:
        # commit.py seeded base_commit_id from the branch head AFTER
        # create_commit, so base == the session's own first commit, and
        # for a single-commit session the CAS compared the head against
        # itself and passed by coincidence. Fixing the fork point exposed
        # the real comparison. The two have to land together.
        #
        # Race protection is intact. The head is allowed to be either the
        # fork point (nothing moved) or this session's tip (the trigger
        # moved it and nobody else has published since). If a third
        # session published in between, the head is neither of those and
        # the CAS still refuses — which is the case the guarantee exists
        # for. The lasting fix is to make the trigger conditional on
        # session_id IS NULL so the head never moves for a private
        # commit; until then this is what makes publish honest.
        from db_utils import get_connection
        conn = get_connection()
        cursor = conn.execute(
            "UPDATE vcs_branches SET head_commit_id = ? "
            "WHERE id = ? AND (head_commit_id IS ? OR head_commit_id IS ?)",
            (session_head['head_commit_id'], branch_id,
             session_head['base_commit_id'],
             session_head['head_commit_id']),
        )
        if cursor.rowcount == 0:
            # Read the current shared HEAD so callers get a useful
            # diagnostic (what we expected vs what we got).
            shared_after = self.vcs_repo.query_one(
                "SELECT head_commit_id FROM vcs_branches WHERE id = ?",
                (branch_id,),
            )
            shared_now = shared_after['head_commit_id'] if shared_after else None
            return {
                'ok': False,
                'action': 'diverged',
                'from_commit_id': session_head['base_commit_id'],
                'to_commit_id': session_head['head_commit_id'],
                'commits_published': 0,
                'shared_head': shared_now,
                'session_base': session_head['base_commit_id'],
                'reason': (
                    f'shared HEAD moved from {session_head["base_commit_id"]} '
                    f'to {shared_now}; session must reconcile before publish'
                ),
            }
        # Count first so we can report it; then clear.
        published = self.vcs_repo.query_one(
            "SELECT COUNT(*) AS n FROM vcs_commits "
            "WHERE session_id = ? AND branch_id = ?",
            (session_id, branch_id),
        )
        n_published = int(published['n']) if published else 0
        self.vcs_repo.execute(
            "UPDATE vcs_commits SET session_id = NULL "
            "WHERE session_id = ? AND branch_id = ?",
            (session_id, branch_id),
            commit=False,
        )
        self.vcs_repo.execute(
            "DELETE FROM vcs_session_heads WHERE id = ?",
            (session_head['id'],),
        )
        return {
            'ok': True,
            'action': 'fast-forwarded',
            'from_commit_id': session_head['base_commit_id'],
            'to_commit_id': session_head['head_commit_id'],
            'commits_published': n_published,
            'shared_head': session_head['head_commit_id'],
            'session_base': session_head['base_commit_id'],
            'reason': None,
        }

    def _absence_is_trustworthy(self, project: dict, checkout) -> bool:
        """Whether a file missing from `checkout` is evidence of a deletion.

        Presence is evidence on its own: bytes on disk are bytes someone
        wrote. Absence is only evidence if the tree is supposed to be
        complete, and an ADOPTED edit workspace is not. resolve() hands
        back an ended session's tree deliberately -- it must stay
        reachable or the work in it is stranded -- but that tree can be
        months old and missing most of the project, and recording those
        absences as deletions manufactures them.

        Says True unless it can positively identify that case. Three
        things have to hold to decline: the resolved row is an `edit`
        tree, it is the tree we actually read, and this session does not
        own it. Anything else -- no checkout rows (the project's own
        directory, via the repo_url fallback), the canonical tree, a
        pre-migration database, an explicitly named directory, any error
        -- keeps the old behaviour. Defaulting the other way would stop
        recording real deletions for every project without checkout
        rows, which is a bigger bug than the one being fixed.
        """
        project_id = project.get('id')
        if project_id is None:
            # Callers that pass only a slug cannot be checked, and some
            # do. Not an error — just no evidence either way.
            return True
        try:
            from repositories.checkout_repository import CheckoutRepository
            repo = CheckoutRepository()
            # quiet: the caller resolved this tree a moment ago and any
            # adopted-a-stale-tree warning has already been printed.
            row = repo.resolve(
                project_id, CheckoutRepository.PURPOSE_EDIT, quiet=True)
            if not row:
                return True
            if row.get('kind') != 'edit':
                return True
            if str(row.get('checkout_path')) != str(checkout):
                return True
            session_id = repo.current_session_id()
            return session_id is not None and row.get('session_id') == session_id
        except Exception as e:
            self.logger.debug(
                "Could not establish ownership of %s (%s); treating the "
                "absence as real", checkout, e)
            return True

    def _refresh_ws_row_from_disk(
        self, ws_row_id: int, project: dict, file_path: str
    ) -> Optional[str]:
        """Re-hash one file from the operational checkout and update its
        vcs_working_state row before staging.

        Closes the "stale blob" bug: without this, `vcs add file` would
        stage whatever content_hash the last scanner pass recorded,
        which may be older than the workspace file (e.g. after an
        editor write, before any refresh). Result: commits that match
        their commit *message* but not their intended *diff*.

        Reads disk, but REFUSES to overwrite the row with content the
        database recorded earlier than what the row already holds — see
        the guard below. Without that, this function is also the way a
        verified write gets destroyed, which is what happened to
        system_config commit FA20845EE25BD208.

        Returns the current content_hash (or None if the file was
        deleted on disk / could not be read / is over the blob size
        threshold with no fallback path). When the guard declines, the
        row is left alone and its existing hash is returned — the value
        callers should stage.
        """
        from pathlib import Path
        from importer.content import ContentStore
        from sync.manager import SyncManager

        try:
            checkout = SyncManager(project['slug']).get_checkout_path()
        except (ValueError, KeyError):
            return None

        disk_path = checkout / file_path
        if not disk_path.exists():
            # File removed from disk since last scan. Mark deleted,
            # clear the stale hash — next commit records a proper
            # deletion.
            #
            # Unless we cannot trust the absence. The guard below this
            # one declines stale CONTENT by blob age, and the same
            # reasoning applies to a file that is simply not there: the
            # tree resolved here may be an edit workspace belonging to an
            # ended session, which resolve() adopts on purpose so the
            # work in it stays reachable. A months-old workspace is
            # missing most of the project, and every one of those
            # absences used to land here as a deletion -- then the
            # stage_all caller stages everything with state !=
            # 'unmodified' in the same breath, so `vcs add --all &&
            # commit` carried them. 63 of these were recorded against bza
            # on 2026-10-16, one of them a file live in production.
            #
            # PURPOSE_SCAN fixed this for detect_changes, which is the
            # other half of the same command; it never reached the
            # staging path, so `vcs status --refresh` and `vcs add` could
            # disagree about which tree was authoritative inside one
            # invocation.
            if not self._absence_is_trustworthy(project, checkout):
                prev = self.vcs_repo.query_one(
                    "SELECT content_hash FROM vcs_working_state WHERE id = ?",
                    (ws_row_id,))
                self.logger.warning(
                    "Not recording %s as deleted: it is absent from %s, but "
                    "that tree belongs to an ended or absent session and was "
                    "adopted rather than owned, so its absence is not "
                    "evidence the file was deleted. Leaving the row alone. "
                    "`templedb edit %s` makes a workspace this session owns; "
                    "if the deletion is real, make it there.",
                    file_path, checkout, project.get('slug', '<project>'))
                return prev['content_hash'] if prev else None
            self.vcs_repo.execute("""
                UPDATE vcs_working_state
                SET state = 'deleted', content_hash = NULL,
                    last_modified = datetime('now')
                WHERE id = ?
            """, (ws_row_id,))
            return None

        fc = ContentStore.read_file_content(disk_path)
        if fc is None:
            # Large or binary file — try store_content fallback.
            store = ContentStore()
            blob_meta = store.store_content(disk_path)
            if blob_meta is None:
                return None  # unreadable; leave row alone
            new_hash = blob_meta.content_hash
            # blob_meta path already inserted into content_blobs by store_content
        else:
            new_hash = fc.hash_sha256
            self.vcs_repo.execute("""
                INSERT OR IGNORE INTO content_blobs
                (hash_sha256, content_text, content_blob, content_type,
                 encoding, file_size_bytes)
                VALUES (?, ?, NULL, ?, ?, ?)
            """, (fc.hash_sha256, fc.content_text, fc.content_type,
                  fc.encoding, fc.file_size))

        prev = self.vcs_repo.query_one(
            "SELECT state, content_hash FROM vcs_working_state WHERE id = ?",
            (ws_row_id,),
        )

        # Refuse to go backwards.
        #
        # This function reads whatever directory resolves as the project's
        # "active checkout", and that resolution is recency-based: nothing
        # ever clears checkouts.is_active (61 rows set, 0 cleared as of
        # 2026-09-27), so the newest extant directory wins. Any command
        # that materialises a tree elsewhere — `project checkout`,
        # `publish`, `edit` — can therefore make a DIFFERENT tree
        # authoritative as a side effect, and the next `vcs add` will
        # re-hash from it. On 2026-09-26 that overwrote a
        # `file set --verify`-confirmed write with a copy from before the
        # correction, and system_config commit FA20845EE25BD208 recorded
        # the old bytes.
        #
        # The discriminator is blob AGE, not file mtime. content_blobs is
        # content-addressed and append-only, so the created_at of the row
        # matching the disk bytes is when this database FIRST saw that
        # content. Genuinely new work is either absent from content_blobs
        # or was inserted moments ago by the INSERT OR IGNORE above, so it
        # is newer and passes. A stale tree holds content the DB recorded
        # and has since moved past, so it is older and is declined.
        #
        # mtime would not work and is the obvious wrong answer: a
        # materialise writes stale CONTENT with a fresh mtime, so the
        # stale copy looks newer than the write it is about to destroy.
        # This is the same test used by the checkout_matches_db invariant,
        # so the check and the report agree by construction.
        if (prev and prev['content_hash']
                and prev['content_hash'] != new_hash):
            ages = self.vcs_repo.query_one("""
                SELECT (SELECT created_at FROM content_blobs
                         WHERE hash_sha256 = ?) AS disk_at,
                       (SELECT created_at FROM content_blobs
                         WHERE hash_sha256 = ?) AS row_at
            """, (new_hash, prev['content_hash']))
            disk_at = ages['disk_at'] if ages else None
            row_at = ages['row_at'] if ages else None
            # Unknown on either side means no evidence of staleness, and
            # a tie is not evidence either. Both proceed, preserving the
            # editor-write behaviour this function exists for.
            if disk_at and row_at and disk_at < row_at:
                self.logger.warning(
                    "Refusing to stage %s from %s: that copy's content was "
                    "recorded %s, older than the %s already in working state. "
                    "Treating the checkout as stale and keeping the newer "
                    "content. If the revert is intended, write it into the "
                    "checkout and re-run `vcs status --refresh`.",
                    file_path, checkout, disk_at, row_at,
                )
                return prev['content_hash']

        # Determine new state. If the row was 'added' (never committed)
        # keep 'added'; otherwise call it 'modified'. Full added/
        # modified detection against vcs_file_states is the scanner's
        # job — we just make sure the hash reflects reality.
        new_state = 'added' if (prev and prev['state'] == 'added') else 'modified'

        self.vcs_repo.execute("""
            UPDATE vcs_working_state
            SET content_hash = ?, state = ?,
                last_modified = datetime('now')
            WHERE id = ?
        """, (new_hash, new_state, ws_row_id))
        return new_hash

    def unresolved_conflicts(
        self, project_id: int, branch_id: int
    ) -> List[str]:
        """Paths holding conflict markers that nobody has settled.

        One query, three callers: the staging exclusion below and the
        refusal in each of the two commit paths. Shared rather than
        re-spelled because the two halves disagreeing about what counts
        as unresolved is the failure mode that makes a gate worse than
        no gate — `vcs add --all` reporting a staged count the commit
        then refuses.

        Ordered by path so the message a caller prints is stable across
        invocations; a conflict list that reshuffles reads as changing
        when it has not.
        """
        rows = self.vcs_repo.query_all("""
            SELECT pf.file_path
              FROM vcs_working_state ws
              JOIN project_files pf ON ws.file_id = pf.id
             WHERE ws.project_id = ? AND ws.branch_id = ?
               AND ws.state = 'conflict'
             ORDER BY pf.file_path
        """, (project_id, branch_id))
        return [r['file_path'] for r in rows]

    def _warn_conflicts_not_staged(
        self, project_slug: str, paths: List[str]
    ) -> None:
        """Say which files were held back, and how to get out of it."""
        self.logger.warning(
            "Not staging %d file(s) in conflict — their working-state "
            "content is conflict-marker text, not either side's content:",
            len(paths))
        for p in paths[:10]:
            self.logger.warning("  CONFLICT  %s", p)
        if len(paths) > 10:
            self.logger.warning("  ... and %d more", len(paths) - 10)
        self.logger.info(
            "  Settle them with `templedb vcs reset %s --all`, which drops "
            "the markers and keeps the content the database already holds. "
            "`vcs commit --allow-conflicts` is the way to commit the marker "
            "text itself; there is deliberately no way to stage it.",
            project_slug)

    def clear_conflicts(
        self,
        project_slug: str,
        file_patterns: Optional[List[str]] = None,
        clear_all: bool = False,
    ) -> List[str]:
        """Drop conflict markers back to an ordinary pending change.

        `vcs merge-abandon` has told people since 2026-10-16 that
        "conflict markers in the working state are NOT reverted —
        `templedb vcs reset` is the tool for that", and that was not
        true: unstage_files matches on staged_by_session_id, and a
        conflicted merge writes its row with staged_by_session_id NULL,
        so reset matched nothing and the markers stayed forever. Nothing
        else cleared them either — _settle_unchanged_rows only considers
        state='modified', and _refresh_ws_row_from_disk only ever writes
        'deleted'.

        That was survivable while a conflict row was inert. It stops
        being survivable the moment the commit path refuses while one
        exists: a gate with no in-band way out is a brick, and the way
        out has to be a command that already exists rather than one
        waiting on the per-file resolution surface.

        Degenerate `--take ours`. The marker text is nobody's content;
        file_contents still holds ours untouched, because a conflicted
        merge writes no merged content anywhere. So dropping the markers
        and pointing the row back at the current content is exactly
        "keep ours" — the only resolution expressible before
        vcs_merge_files.disposition gets a command to write it.

        Returns the paths cleared.
        """
        project = self.get_project(project_slug)
        branch = self.get_current_branch(project['id'])
        if not branch:
            raise ResourceNotFoundError("No branch found")

        params: List[Any] = [project['id'], branch['id']]
        path_filter = ""
        if not clear_all:
            if not file_patterns:
                return []
            placeholders = ",".join("?" for _ in file_patterns)
            path_filter = f" AND pf.file_path IN ({placeholders})"
            params.extend(file_patterns)

        rows = self.vcs_repo.query_all(f"""
            SELECT ws.id, pf.file_path
              FROM vcs_working_state ws
              JOIN project_files pf ON ws.file_id = pf.id
             WHERE ws.project_id = ? AND ws.branch_id = ?
               AND ws.state = 'conflict'{path_filter}
             ORDER BY pf.file_path
        """, tuple(params))
        if not rows:
            return []

        for row in rows:
            # content_blob as well as content_text: the merge only ever
            # writes text, but a row that was a blob before the merge
            # overwrote it would otherwise keep bytes that no longer
            # correspond to the hash this sets.
            self.vcs_repo.execute("""
                UPDATE vcs_working_state
                   SET state = 'modified',
                       content_text = NULL,
                       content_blob = NULL,
                       content_hash = (
                           SELECT fc.content_hash FROM file_contents fc
                            WHERE fc.file_id = vcs_working_state.file_id
                              AND fc.is_current = 1),
                       last_modified = datetime('now')
                 WHERE id = ?
            """, (row['id'],))

        # 'modified' is the honest intermediate: the row now holds the
        # current content, which may or may not equal HEAD. Settling
        # decides which, by the same predicate every other path uses.
        self._settle_unchanged_rows(project['id'], branch['id'])
        return [r['file_path'] for r in rows]

    def stage_files(
        self,
        project_slug: str,
        file_patterns: Optional[List[str]] = None,
        stage_all: bool = False
    ) -> int:
        """
        Stage files for commit.

        Args:
            project_slug: Project slug
            file_patterns: List of file patterns to stage (optional)
            stage_all: If True, stage all modified files

        Returns:
            Number of files staged

        Raises:
            ResourceNotFoundError: If project or branch not found
            ValidationError: If neither file_patterns nor stage_all provided
        """
        project = self.get_project(project_slug)
        branch = self.get_current_branch(project['id'])

        if not branch:
            raise ResourceNotFoundError(
                "No branch found",
                solution="Create a branch first"
            )

        session = self.get_current_session()
        sid = session['id']

        if stage_all:
            # Conflicts are excluded, deliberately. A 'conflict' row's
            # content_text is the conflict-marker rendering that
            # cli/commands/vcs.py writes after a conflicted merge — it
            # is neither side's content, and nobody ever wrote it. With
            # `state != 'unmodified'` as the only filter,
            # `vcs add --all && vcs commit` was the two-command way to
            # put `<<<<<<< ours` into history, and the sole thing in the
            # way was that the merge sets staged_by_session_id NULL on
            # that row, which this UPDATE then undid.
            #
            # Dolt's model is the other one: the merge lands, the
            # conflicting rows are set aside, and nothing enters a
            # commit until someone settles them. Excluding them here is
            # the first half; the refusal in the two commit paths
            # (cli/commands/vcs.py::commit, cli/commands/commit.py::
            # commit) is the second. Both are needed — this one alone
            # leaves the row unstaged but still committable by a path
            # that stages some other way, and the gate alone leaves
            # `vcs add --all` reporting a count that includes files it
            # cannot commit.
            unstageable = self.unresolved_conflicts(
                project['id'], branch['id'])

            # Refresh every non-unmodified row from disk first, so
            # staged content matches what's actually on disk right
            # now — not what the last scanner pass recorded.
            candidates = self.vcs_repo.query_all("""
                SELECT ws.id, pf.file_path
                  FROM vcs_working_state ws
                  JOIN project_files pf ON ws.file_id = pf.id
                 WHERE ws.project_id = ? AND ws.branch_id = ?
                   AND ws.state != 'unmodified'
                   AND ws.state != 'conflict'
            """, (project['id'], branch['id']))
            for c in candidates:
                self._refresh_ws_row_from_disk(
                    c['id'], project, c['file_path']
                )

            self.vcs_repo.execute("""
                UPDATE vcs_working_state
                SET staged_by_session_id = ?
                WHERE project_id = ? AND branch_id = ?
                  AND state != 'unmodified'
                  AND state != 'conflict'
            """, (sid, project['id'], branch['id']))

            if unstageable:
                self._warn_conflicts_not_staged(project_slug, unstageable)

            result = self.vcs_repo.query_one("""
                SELECT COUNT(*) as count FROM vcs_working_state
                WHERE project_id = ? AND branch_id = ? AND staged_by_session_id = ?
            """, (project['id'], branch['id'], sid))

            return result['count'] if result else 0

        elif file_patterns:
            # Callers (cli/commands/vcs.py::add, cli/commands/file.py::set)
            # pass exact file paths already resolved by fuzzy_match_file.
            # Match on equality, not LIKE %pattern% — the latter matches
            # any path that *contains* the pattern as a substring, so a
            # root-level README.md would sweep in every docs/README.md,
            # assets/README.md, etc.
            count = 0
            skipped = []
            for pattern in file_patterns:
                files = self.vcs_repo.query_all("""
                    SELECT ws.id, ws.state, pf.file_path
                    FROM vcs_working_state ws
                    JOIN project_files pf ON ws.file_id = pf.id
                    WHERE ws.project_id = ? AND ws.branch_id = ?
                    AND pf.file_path = ?
                """, (project['id'], branch['id'], pattern))

                for file in files:
                    # Named explicitly and still refused. Naming the
                    # path does not make marker text committable, and
                    # the alternative — honour the explicit request —
                    # would mean the gate in the commit path then
                    # refuses whatever this just staged, which is a
                    # worse interface than refusing here and saying so.
                    if file['state'] == 'conflict':
                        skipped.append(file['file_path'])
                        continue
                    self._refresh_ws_row_from_disk(
                        file['id'], project, file['file_path']
                    )
                    self.vcs_repo.execute("""
                        UPDATE vcs_working_state
                        SET staged_by_session_id = ?
                        WHERE id = ?
                    """, (sid, file['id']))
                    count += 1

            if skipped:
                self._warn_conflicts_not_staged(project_slug, skipped)

            return count

        else:
            raise ValidationError(
                "Must specify either file_patterns or stage_all",
                solution="Provide file patterns or use stage_all=True"
            )

    def add_untracked_file(self, project_slug: str, file_path: str) -> bool:
        """
        Add a new untracked file to the project and stage it.

        Creates project_files and vcs_working_state records for a file
        that exists on disk but isn't yet tracked in the database.

        Args:
            project_slug: Project slug
            file_path: Relative file path within the project

        Returns:
            True if file was added and staged successfully
        """
        import os
        from pathlib import Path

        # Normalize path (remove ./ prefix, resolve)
        file_path = str(Path(file_path))

        project = self.get_project(project_slug)
        branch = self.get_current_branch(project['id'])
        if not branch:
            raise ResourceNotFoundError("No branch found")

        # Determine the checkout directory
        checkout_dir = os.path.expanduser(
            f"~/.config/templedb/checkouts/{project_slug}"
        )
        full_path = Path(checkout_dir) / file_path

        if not full_path.exists():
            return False

        # Detect file type from extension
        ext_to_type = {
            '.sh': 'shell_script', '.bash': 'shell_script',
            '.py': 'python', '.js': 'javascript', '.mjs': 'javascript',
            '.ts': 'typescript', '.tsx': 'tsx_component',
            '.jsx': 'jsx_component', '.css': 'css', '.scss': 'scss',
            '.html': 'html', '.sql': 'sql_file',
            '.json': 'config_json', '.yaml': 'config_yaml', '.yml': 'config_yaml',
            '.md': 'markdown', '.nix': 'nix_file',
            '.el': 'emacs_lisp', '.env': 'env_file',
        }
        ext = full_path.suffix.lower()
        type_name = ext_to_type.get(ext, 'javascript')  # fallback

        # Get file_type_id
        file_type = self.vcs_repo.query_one(
            "SELECT id FROM file_types WHERE type_name = ?", (type_name,)
        )
        if not file_type:
            # Fallback to first type
            file_type = self.vcs_repo.query_one("SELECT id FROM file_types LIMIT 1")

        file_type_id = file_type['id']
        file_name = full_path.name

        # Read content
        try:
            content = full_path.read_text()
        except UnicodeDecodeError:
            content = None

        # Insert project_files record
        self.vcs_repo.execute("""
            INSERT OR IGNORE INTO project_files (project_id, file_type_id, file_path, file_name, status)
            VALUES (?, ?, ?, ?, 'active')
        """, (project['id'], file_type_id, file_path, file_name))

        # Get the file record
        file_record = self.vcs_repo.query_one("""
            SELECT id FROM project_files WHERE project_id = ? AND file_path = ?
        """, (project['id'], file_path))

        if not file_record:
            return False

        session = self.get_current_session()
        self.vcs_repo.execute("""
            INSERT OR REPLACE INTO vcs_working_state
                (project_id, branch_id, file_id, content_text, state,
                 staged_by_session_id)
            VALUES (?, ?, ?, ?, 'added', ?)
        """, (project['id'], branch['id'], file_record['id'], content, session['id']))

        return True

    def unstage_files(
        self,
        project_slug: str,
        file_patterns: Optional[List[str]] = None,
        unstage_all: bool = False
    ) -> int:
        """
        Unstage files.

        Args:
            project_slug: Project slug
            file_patterns: List of file patterns to unstage (optional)
            unstage_all: If True, unstage all files

        Returns:
            Number of files unstaged
        """
        project = self.get_project(project_slug)
        branch = self.get_current_branch(project['id'])

        if not branch:
            raise ResourceNotFoundError("No branch found")

        session = self.get_current_session()
        sid = session['id']

        if unstage_all:
            pre = self.vcs_repo.query_one("""
                SELECT COUNT(*) AS count FROM vcs_working_state
                WHERE project_id = ? AND branch_id = ?
                  AND staged_by_session_id = ?
            """, (project['id'], branch['id'], sid))
            count = pre['count'] if pre else 0

            self.vcs_repo.execute("""
                UPDATE vcs_working_state
                SET staged_by_session_id = NULL
                WHERE project_id = ? AND branch_id = ?
                  AND staged_by_session_id = ?
            """, (project['id'], branch['id'], sid))

            self._settle_unchanged_rows(project['id'], branch['id'])
            return count

        elif file_patterns:
            # Exact match — see comment in stage_files for why LIKE %..% is wrong.
            count = 0
            for pattern in file_patterns:
                files = self.vcs_repo.query_all("""
                    SELECT ws.id, pf.file_path
                    FROM vcs_working_state ws
                    JOIN project_files pf ON ws.file_id = pf.id
                    WHERE ws.project_id = ? AND ws.branch_id = ?
                      AND ws.staged_by_session_id = ?
                      AND pf.file_path = ?
                """, (project['id'], branch['id'], sid, pattern))

                for file in files:
                    self.vcs_repo.execute("""
                        UPDATE vcs_working_state
                        SET staged_by_session_id = NULL
                        WHERE id = ?
                    """, (file['id'],))
                    count += 1

            self._settle_unchanged_rows(project['id'], branch['id'])
            return count

        else:
            raise ValidationError("Must specify either file_patterns or unstage_all")

    def _settle_unchanged_rows(self, project_id: int, branch_id: int) -> int:
        """Mark rows 'unmodified' when they hold exactly the committed bytes.

        Unstaging only clears staged_by_session_id; it left state='modified'
        behind, so `vcs reset` on a file whose content matches HEAD made that
        file report as a pending change forever. Reproduced 2026-10-06 by
        resetting a file that was byte-identical to its commit and watching
        it immediately appear under "Changes not staged for commit".

        Sibling of CommitCommand._settle_working_state, which closes the
        same leak on the workspace-diff commit path. Three code paths
        produce these rows -- that commit path, this unstage path, and
        reap_stale_sessions' 'orphan_stages' branch (which says so in its
        own docstring) -- and the first two are now covered.

        The predicate is "equals the newest COMMITTED hash on this branch",
        which is the correct yardstick and deliberately not "equals
        file_contents.is_current". A row matching is_current may still be a
        real uncommitted change, because is_current moves on `file set`
        before anything is committed; treating those as settled would hide
        genuine pending work. Measured on 2026-10-06, that distinction is
        the difference between 0 and 110 rows on system_config, every one of
        which is a real uncommitted change.

        Rows with no commit on this branch yet (committed_hash NULL) are
        left alone: an added-but-never-committed file is genuinely pending.
        """
        return self.vcs_repo.execute("""
            UPDATE vcs_working_state
               SET state = 'unmodified'
             WHERE project_id = ?
               AND branch_id = ?
               AND state = 'modified'
               AND content_hash IS NOT NULL
               AND content_hash = (
                     SELECT fs.content_hash
                       FROM vcs_file_states fs
                       JOIN vcs_commits vc ON vc.id = fs.commit_id
                      WHERE fs.file_id = vcs_working_state.file_id
                        AND vc.branch_id = vcs_working_state.branch_id
                      ORDER BY vc.id DESC
                      LIMIT 1)
        """, (project_id, branch_id))

    def get_status(self, project_slug: str) -> Dict[str, Any]:
        """
        Get VCS status for a project.

        Returns:
            Dictionary with staged, modified, untracked files
        """
        project = self.get_project(project_slug)
        branch = self.get_current_branch(project['id'])

        if not branch:
            return {
                'has_branch': False,
                'staged': [],
                'modified': [],
                'untracked': []
            }

        session = self.get_current_session()
        sid = session['id']

        working_state = self.vcs_repo.query_all("""
            SELECT ws.state, ws.staged_by_session_id, pf.file_path
            FROM vcs_working_state ws
            JOIN project_files pf ON ws.file_id = pf.id
            WHERE ws.project_id = ? AND ws.branch_id = ?
            ORDER BY pf.file_path
        """, (project['id'], branch['id']))

        staged = [f['file_path'] for f in working_state
                  if f['staged_by_session_id'] == sid]
        staged_by_others = [f['file_path'] for f in working_state
                            if f['staged_by_session_id'] is not None
                            and f['staged_by_session_id'] != sid]
        modified = [f['file_path'] for f in working_state
                    if f['staged_by_session_id'] is None
                    and f['state'] == 'modified']
        untracked = [f['file_path'] for f in working_state if f['state'] == 'added']
        # Conflicts were in none of the three buckets above — `modified`
        # tests state == 'modified' and `untracked` tests 'added' — so a
        # conflicted file was simply absent from `vcs status`, and with
        # nothing else staged the command printed "No changes". That was
        # survivable while a conflict row was inert; now that the commit
        # paths refuse on one, a refusal naming a file that status does
        # not mention is undiagnosable.
        conflicts = [f['file_path'] for f in working_state
                     if f['state'] == 'conflict']

        # Count of this session's unpublished commits on the current
        # branch (rows in vcs_commits with session_id = sid, branch_id
        # = current). Surfaces the published-vs-session view distinction
        # so agents can see how much is waiting on `templedb publish`.
        pending_row = self.vcs_repo.query_one(
            "SELECT COUNT(*) AS n FROM vcs_commits "
            "WHERE project_id = ? AND branch_id = ? AND session_id = ?",
            (project['id'], branch['id'], sid),
        )
        pending_session_commits = int(pending_row['n']) if pending_row else 0

        return {
            'has_branch': True,
            'branch': branch['branch_name'],
            'session_id': sid,
            'session_name': session.get('name'),
            'staged': staged,
            'staged_by_others': staged_by_others,
            'modified': modified,
            'untracked': untracked,
            'conflicts': conflicts,
            'pending_session_commits': pending_session_commits,
        }
