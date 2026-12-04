#!/usr/bin/env python3
"""
System Service for TempleDB
Manages NixOS system configuration deployments
"""

import os
import re
import sys
import subprocess
import logging
import shutil
import socket
import tempfile
from pathlib import Path
from typing import Callable, Dict, Any, Optional, List
from datetime import datetime
import getpass

from contextlib import contextmanager

from db_utils import query_one, query_all, execute, get_connection


@contextmanager
def _lock_file_writable(flake_dir: Path):
    """Make `flake.lock` writable for the duration, then restore its mode.

    Every nix invocation in a materialised checkout needs this, and the
    reason is a sequence that defeats itself: `materialize_from_db`
    rewrites DB-tracked files and chmods them read-only (that is what
    `admin lock-checkouts` restores), and flake.lock IS DB-tracked. nix
    then evaluates the flake, decides the lock needs an entry it does not
    have, and tries to write it back into the tree the materialise just
    made 444. Both `update_flake_input` and `_rebuild_home_manager`
    failed this way with

        error: opening file ".../flake.lock": Permission denied

    which took `templedb reload` out entirely -- it fails on step 2 of 4
    and skips the rebuild and the migrate. Observed 2026-10-16 on
    system_config, whose checkout is additionally a git submodule whose
    working tree no longer matches its committed rev, so nix wants to
    regenerate the lock on every single call rather than occasionally.

    Doing this by hand does not work, which is the trap worth recording:
    a `chmod u+w` before the command is undone by the materialise that
    runs inside it. The unlock has to happen after materialising and
    before nix, which is exactly here.

    Restores the original mode rather than a hardcoded 444, so a
    writable checkout -- an edit workspace, say -- is left writable. A
    missing flake.lock is not an error: `nix flake update` creates one,
    and that is the first-run case.
    """
    lock = Path(flake_dir) / "flake.lock"
    previous = None
    try:
        if lock.exists():
            previous = lock.stat().st_mode
            os.chmod(lock, previous | 0o200)
        yield
    finally:
        if previous is not None and lock.exists():
            try:
                os.chmod(lock, previous)
            except OSError as e:
                # Not fatal: the file is readable either way and
                # `admin lock-checkouts` re-locks the tree. Worth a line
                # because a checkout left writable is how DB-vs-checkout
                # divergence starts.
                logger.warning(
                    "could not restore mode on %s: %s", lock, e)

logger = logging.getLogger(__name__)


def _ensure_writable(path: Path) -> None:
    """Add the owner-write bit to an existing file, best effort.

    lock_checkout() chmods checkout files to 0444 so people edit through
    `templedb edit` rather than the generated tree. That lock is aimed at
    humans and must not block TempleDB rewriting its own output —
    materialize owns the checkout.

    Deliberately narrow: it adds u+w to a file that is already there, or
    to the directory that is about to receive a file that is not there
    yet, and does nothing else. It does not unlock the tree wholesale,
    because a crash mid-materialize would then leave every file writable
    and silently retire the guard. It also swallows failures — a file we
    cannot chmod will fail at the write with a clearer error than
    anything raised from here.

    The directory case matters because creating a file needs the write
    bit on the *parent*, not on the file, and make_readonly() chmods
    directories to 0555. So publishing a newly added file into a locked
    checkout failed with EACCES on a path materialize owns, while an edit
    to an existing file in the same directory went through — publish then
    reported the checkout as diverging from the DB and advised publishing
    again, which failed identically. Observed adding
    tests/test_checkout_lock_spares_git.py 2026-11-08.

    The unlocked directory is left unlocked: DB-owned files there are
    still 0444, so the guard that stops a human editing generated content
    is intact, and the only new freedom is creating an untracked file —
    which templedb already reports rather than silently adopts.
    """
    try:
        if path.exists():
            mode = path.stat().st_mode & 0o777
            if not mode & 0o200:
                path.chmod(mode | 0o200)
            return
        parent = path.parent
        if parent.is_dir():
            mode = parent.stat().st_mode & 0o777
            if not mode & 0o200:
                parent.chmod(mode | 0o200)
    except OSError:
        pass


class SystemServiceError(Exception):
    """Raised when system operations fail"""
    pass


class SystemService:
    """Service for managing NixOS system configurations"""

    def __init__(self):
        self.db_conn = get_connection()

    def get_nixos_config_projects(self) -> List[Dict[str, Any]]:
        """Get all projects marked as nixos-config type"""
        return query_all("""
            SELECT id, slug, name, repo_url, project_type, created_at
            FROM projects
            WHERE project_type = 'nixos-config'
            ORDER BY slug
        """)

    def _checkout_dir_for(self, project_slug: str) -> Path:
        """Return the standard checkout directory for a project."""
        sudo_user = os.environ.get('SUDO_USER')
        real_home = Path(f'/home/{sudo_user}') if sudo_user else Path.home()
        return real_home / ".config" / "templedb" / "checkouts" / project_slug

    def check_checkout_conflicts(self, project_slug: str) -> List[str]:
        """Check if checkout has local changes that would be overwritten by materialize.

        Returns list of conflicting file paths (empty = no conflicts).
        """
        checkout_dir = self._checkout_dir_for(project_slug)
        if not checkout_dir.exists():
            return []

        try:
            conn = get_connection()
            proj = conn.execute(
                "SELECT id FROM projects WHERE slug = ?", (project_slug,)
            ).fetchone()
            if not proj:
                return []

            db_files = conn.execute("""
                SELECT pf.file_path, cb.content_text, cb.content_blob
                FROM project_files pf
                JOIN file_contents fc ON fc.file_id = pf.id AND fc.is_current = 1
                JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
                WHERE pf.project_id = ? AND pf.status = 'active'
            """, (proj["id"],)).fetchall()

            conflicts = []
            for f in db_files:
                fpath = checkout_dir / f["file_path"]
                if not fpath.exists():
                    continue
                # Compare local content to DB content
                if f["content_text"] is not None:
                    try:
                        local = fpath.read_text(encoding="utf-8")
                        if local != f["content_text"]:
                            conflicts.append(f["file_path"])
                    except Exception:
                        conflicts.append(f["file_path"])
                elif f["content_blob"] is not None:
                    try:
                        local = fpath.read_bytes()
                        if local != bytes(f["content_blob"]):
                            conflicts.append(f["file_path"])
                    except Exception:
                        conflicts.append(f["file_path"])

            return conflicts
        except Exception as e:
            logger.warning(f"Conflict check failed: {e}")
            return []

    def check_sudo_access(self) -> bool:
        """Check if passwordless sudo is available.

        Returns True if sudo works without a password prompt.
        """
        try:
            result = subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True, timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _apply_git_file_modes(checkout_dir: Path, files) -> int:
        """Set the executable bit from git's index. Returns files changed.

        The decision recorded on 2026-09-25: git is the authority for
        POSIX mode, not the database. TempleDB has no mode column in
        `project_files` or `file_contents` and is not getting one --
        that would commit to the DB-authoritative endpoint, while git
        already stores the bit for free.

        So materialize defers to `git ls-files -s`: 100755 means set the
        bit, 100644 means clear it. A file git has never seen has no
        recorded opinion, and falls back to the shebang -- otherwise a
        newly added script would be born 0644 and have to be fixed by
        hand before git could record anything better.

        Best-effort: a checkout that is not a git repo yet (first
        materialize into a fresh directory) just gets the shebang rule.
        """
        git_modes = {}
        try:
            result = subprocess.run(
                ["git", "ls-files", "-s", "-z"],
                cwd=str(checkout_dir), capture_output=True,
                text=True, check=False,
            )
            if result.returncode == 0:
                for entry in result.stdout.split('\0'):
                    if not entry:
                        continue
                    meta, _, path = entry.partition('\t')
                    parts = meta.split()
                    if path and parts:
                        git_modes[path] = parts[0]
        except Exception as e:
            # Warning, not debug. Git owns the POSIX exec bit (decided
            # 2026-09-25), so failing to read it means every exec bit
            # this materialise should have set is silently not set --
            # and the symptom is a script that is not executable, a
            # long way from here.
            logger.warning(
                f"Could not read git file modes ({e}); exec bits will NOT "
                f"be applied for this materialise")

        changed = 0
        for f in files:
            rel = f["file_path"]
            fpath = checkout_dir / rel
            recorded = git_modes.get(rel)
            if recorded is not None:
                want_exec = recorded == '100755'
            else:
                # Unknown to git: infer from the shebang, the same signal
                # a human would use before running `git add`.
                want_exec = False
                try:
                    with open(fpath, 'rb') as fh:
                        want_exec = fh.read(2) == b'#!'
                except OSError:
                    continue
            try:
                current = fpath.stat().st_mode
                # Mirror the read bits: a file readable by group/other
                # should be executable by them too, which is what
                # `chmod +x` does and what git's 100755 means.
                exec_bits = (current & 0o444) >> 2
                desired = ((current | exec_bits) if want_exec
                           else (current & ~0o111))
                if desired != current:
                    os.chmod(fpath, desired)
                    changed += 1
            except OSError as e:
                logger.debug(f"Could not set mode on {rel}: {e}")

        if changed:
            logger.info(
                f"Applied git's executable bit to {changed} file(s)")
        return changed

    # Trailer key that makes the mirror's own history the watermark.
    #
    # Written into every materialize commit, read back off the previous one.
    # The alternative was a column recording "last materialized commit id" per
    # project, and this is better for one reason: the watermark and the thing it
    # describes cannot disagree. A column can say 1917 while the git commit it
    # refers to was never pushed, or was pushed and then the branch was reset;
    # a trailer that travels inside the commit is correct or absent.
    _MIRROR_HEAD_TRAILER = "TempleDB-Head"

    def _materialize_manifest(self, conn, project_id: int,
                              checkout_dir: Path) -> tuple[str, Optional[int]]:
        """The commit message body naming which TempleDB commits this snapshot carries.

        Returns (body, new_watermark). `body` is '' when there is nothing to
        name, which is the ordinary case for a materialize that is not a publish
        — `nixos system-switch` and auto-materialize both land here.

        WHY THIS EXISTS. A materialize commit used to say only "TempleDB
        materialize (N files)", so the mirror was a snapshot stream with no
        record of what any snapshot contained. bza has 228 such commits, all
        identically named, and the seven TempleDB commits in the most recent one
        — two concept promotions, an atlas change, three authoring runs and a
        deploy fix — were indistinguishable from a no-op. Searching the mirror
        for a change was impossible; `git log` answered "a snapshot happened".

        WHAT THIS IS NOT. It does not give the mirror real per-change history:
        the tree still moves in one jump and `git blame` still attributes every
        line to the snapshot. Replaying each TempleDB commit as its own git
        commit is the change that would, and it is bounded by data rather than
        effort — 145 of bza's 559 commits have no `vcs_file_states` rows at all,
        so what they changed is unrecoverable and no replay can include them.
        They are all pre-October; every commit since 2026-10-01 has its delta.
        So a replay has to be a CUTOVER with the existing snapshots left alone,
        which is a decision about a public mirror's history and not an
        implementation detail. This is the part that needs no such decision.
        """
        prev = subprocess.run(
            ["git", "log", "-1", "--format=%B"],
            cwd=str(checkout_dir), capture_output=True, text=True, check=False
        )
        since_id = None
        if prev.returncode == 0:
            for line in (prev.stdout or "").splitlines():
                if line.startswith(f"{self._MIRROR_HEAD_TRAILER}:"):
                    try:
                        since_id = int(line.split(":", 1)[1].strip())
                    except ValueError:
                        since_id = None

        # No watermark means either the first materialize after this change
        # shipped, or a checkout whose history predates it. Naming every commit
        # the project has ever had would be a useless wall of text, so the first
        # run names nothing and only plants the watermark. One snapshot is
        # unlabelled; every one after it is labelled.
        rows = conn.execute(
            """
            SELECT id, commit_hash, commit_message
              FROM vcs_commits
             WHERE project_id = ? AND (? IS NULL OR id > ?)
             ORDER BY id
            """,
            (project_id, since_id, since_id),
        ).fetchall()
        if not rows:
            return "", None

        head = rows[-1]["id"]
        if since_id is None:
            return f"{self._MIRROR_HEAD_TRAILER}: {head}\n", head

        lines = [f"Contains {len(rows)} TempleDB commit(s):", ""]
        for r in rows:
            # First line only. A commit message here can be a hundred lines of
            # reasoning -- the atlas commit that prompted this was 100 -- and
            # the subject is what makes it findable.
            subject = (r["commit_message"] or "").strip().splitlines()
            subject = subject[0] if subject else "(no message)"
            lines.append(f"  {r['commit_hash'][:16]}  {subject}")
        lines.append("")
        lines.append(f"{self._MIRROR_HEAD_TRAILER}: {head}")
        return "\n".join(lines) + "\n", head

    def materialize_from_db(self, project_slug: str, force: bool = False) -> Optional[Path]:
        """Write project files from DB to checkout dir for nix evaluation.

        The DB is the source of truth, but nix needs real files in a git
        repo. This method materializes the DB content to disk and ensures
        git tracks it.

        Args:
            project_slug: Project to materialize
            force: If False, abort when local files differ from DB.
                   If True, overwrite without warning.

        Returns:
            Path to materialized checkout, or None on failure.
        """
        checkout_dir = self._checkout_dir_for(project_slug)

        try:
            # Check for local conflicts before overwriting
            if not force and checkout_dir.exists():
                conflicts = self.check_checkout_conflicts(project_slug)
                if conflicts:
                    logger.warning(
                        f"Local changes in {project_slug} checkout would be overwritten by materialize:"
                    )
                    for cf in conflicts[:10]:
                        logger.warning(f"  {cf}")
                    if len(conflicts) > 10:
                        logger.warning(f"  ... and {len(conflicts) - 10} more")
                    logger.warning(
                        "Commit local changes to DB first (templedb vcs add/commit), "
                        "or use --force to overwrite."
                    )
                    # Print to stderr too so CLI users see it
                    import sys
                    print(f"\nConflict: {len(conflicts)} file(s) in checkout differ from DB:", file=sys.stderr)
                    for cf in conflicts[:5]:
                        print(f"  {cf}", file=sys.stderr)
                    if len(conflicts) > 5:
                        print(f"  ... and {len(conflicts) - 5} more", file=sys.stderr)
                    print("Commit changes first, or re-run with --force to overwrite.", file=sys.stderr)
                    return None

            conn = get_connection()
            proj = conn.execute(
                "SELECT id FROM projects WHERE slug = ?", (project_slug,)
            ).fetchone()
            if not proj:
                return None

            # Get all current files with content
            files = conn.execute("""
                SELECT pf.file_path, cb.content_text, cb.content_blob, cb.content_type
                FROM project_files pf
                JOIN file_contents fc ON fc.file_id = pf.id AND fc.is_current = 1
                JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
                WHERE pf.project_id = ? AND pf.status = 'active'
            """, (proj["id"],)).fetchall()

            if not files:
                logger.warning(f"No files to materialize for {project_slug}")
                return None

            # Paths templedb has explicitly deleted. These must be removed from
            # the checkout even when .gitignore matches them, which the sweep
            # below would otherwise preserve.
            #
            # The gitignore rule ("not templedb's business") is right for files
            # templedb has no opinion about, and --no-index deliberately keeps
            # tracked-but-ignored files like .authinfo.gpg. But a status='deleted'
            # row IS an opinion, and deleting a file in the same commit that adds
            # an ignore pattern for it then left it on disk AND in the git index,
            # so it survived publish and stayed at the mirror tip. That is how
            # woofs_projects shipped TEST_ADMIN_PASSWORD in
            # shopUI/test-results/.../error-context.md and a live CLAUDE_API_KEY
            # in .env.yaml after both were supposedly removed (2026-10-10).
            deleted_rows = conn.execute("""
                SELECT file_path FROM project_files
                WHERE project_id = ? AND status = 'deleted'
            """, (proj["id"],)).fetchall()
            db_deleted_paths = {
                (checkout_dir / r["file_path"]).resolve() for r in deleted_rows
            }

            checkout_dir.mkdir(parents=True, exist_ok=True)

            written = 0
            # Track authoritative paths so we can delete stragglers below
            db_paths = {(checkout_dir / f["file_path"]).resolve() for f in files}
            for f in files:
                fpath = checkout_dir / f["file_path"]
                fpath.parent.mkdir(parents=True, exist_ok=True)

                # lock_checkout() chmods every file to 0444 so that humans
                # edit through `templedb edit`, not the checkout. That lock
                # is aimed at people; it must not stop TempleDB rewriting
                # its own output. Without this, materialize dies with
                # EACCES on the first locked file — and because the caller
                # reads a failed materialize as "the checkout diverges from
                # the DB", `nixos home-rebuild` then refused to build and
                # advised `publish run`, which would have pushed a project
                # to its git mirror to fix a file mode. Observed on
                # system_config 2026-09-28 with 56 locked files.
                _ensure_writable(fpath)

                if f["content_text"] is not None:
                    fpath.write_text(f["content_text"], encoding="utf-8")
                elif f["content_blob"] is not None:
                    fpath.write_bytes(bytes(f["content_blob"]))
                else:
                    fpath.write_bytes(b"")
                written += 1

            # Git owns the executable bit. TempleDB stores no POSIX mode
            # anywhere -- see the exec_targets_are_executable invariant --
            # so without this every script it materializes is 0644, and
            # the published mirror records 100644 for install.sh and all
            # 771 tracked files. Two 203/EXEC outages came from that.
            self._apply_git_file_modes(checkout_dir, files)

            # Re-lock what _ensure_writable just unlocked. Without this,
            # materialize silently retires the read-only guard: it adds
            # u+w to every file it writes and nothing ever puts it back,
            # so one publish leaves the whole checkout writable forever.
            # lock_checkout() is reachable from exactly one caller
            # (nixos generate-all), which is why 8 of 11 canonical
            # checkouts measured 100% writable on 2026-10-06 while the
            # three never materialized since creation stayed locked.
            #
            # Clears the write bits only, rather than chmod 0444: the
            # exec bit was just restored from `git ls-files -s` directly
            # above, and git owns it. Ordering matters -- re-locking
            # before _apply_git_file_modes would make its chmod fail.
            for f in files:
                try:
                    fpath = checkout_dir / f["file_path"]
                    mode = fpath.stat().st_mode
                    if mode & 0o222:
                        fpath.chmod(mode & ~0o222)
                except OSError:
                    # Same contract as _ensure_writable: best effort. A
                    # file we cannot chmod is not worth failing a
                    # materialize over.
                    pass

            # Delete files that exist on disk but are no longer in the DB
            # active set — closes the drift class where materialize copied
            # additively and never cleaned up (task #13). Sample impact
            # observed 2026-08-31: bza had Spotify files lingering in
            # checkout for two weeks post-delete because materialize left
            # them; that in turn contaminated worker_secrets code-scan.
            #
            # Skip .git (nix-git-daemon state) and standard build-artifact /
            # dep dirs that are node-managed, not DB-managed.
            _SKIP_DIRS = {
                '.git', 'node_modules', '.next', '.open-next', '.wrangler',
                '.turbo', '.direnv', 'dist', 'build', 'target',
                '__pycache__', '.venv', 'venv',
            }

            # Compute gitignored-paths set once so we can preserve local
            # secrets and other .gitignore'd files. Fixes the .authinfo.gpg
            # sweep (2026-09-01): system_config's home.nix references
            # ./.authinfo.gpg, which is a real on-disk secret the DB
            # doesn't track. Prior materialize deleted it; nix build then
            # failed because git-daemon serves committed content only, so
            # the flake source stopped containing the file after the
            # auto-commit picked up the deletion.
            #
            # Rule: if a file matches .gitignore, it is "not templedb's
            # business" and we leave it alone. Requires the checkout to
            # already be a git repo (git-daemon needs commits anyway, so
            # this is almost always true; on first materialize into a
            # fresh directory, ignored_paths is empty and behavior matches
            # the pre-fix path).
            ignored_paths = set()
            if git_dir_check := (checkout_dir / ".git"):
                if git_dir_check.exists():
                    candidates = []
                    for p in checkout_dir.rglob('*'):
                        if not p.is_file():
                            continue
                        rel = p.relative_to(checkout_dir)
                        if any(part in _SKIP_DIRS for part in rel.parts):
                            continue
                        candidates.append(str(rel))
                    if candidates:
                        try:
                            # --no-index makes check-ignore evaluate .gitignore
                            # rules even for files that are currently tracked.
                            # Without it, files added via `git add -f` (e.g.
                            # .authinfo.gpg, historically) are treated as
                            # tracked-and-therefore-not-ignored, and the sweep
                            # below deletes them — regressing the very fix
                            # this block was written for. See recap 11.
                            result = subprocess.run(
                                ["git", "check-ignore", "--stdin", "--no-index"],
                                cwd=str(checkout_dir),
                                input="\n".join(candidates),
                                capture_output=True, text=True, check=False,
                            )
                            # Exit code 0: at least one path is ignored (matches printed).
                            # Exit code 1: no paths ignored (empty output).
                            # Anything else: real error — log and proceed as if empty.
                            if result.returncode in (0, 1):
                                for line in result.stdout.splitlines():
                                    line = line.strip()
                                    if line:
                                        ignored_paths.add(
                                            (checkout_dir / line).resolve()
                                        )
                            else:
                                logger.debug(
                                    f"git check-ignore returned {result.returncode}: "
                                    f"{result.stderr.strip()[:200]}"
                                )
                        except Exception as e:
                            logger.debug(
                                f"Could not compute gitignored paths for "
                                f"{project_slug}: {e}"
                            )

            deleted = 0
            preserved_ignored = 0
            for path in checkout_dir.rglob('*'):
                if not path.is_file():
                    continue
                if any(part in _SKIP_DIRS for part in path.relative_to(checkout_dir).parts):
                    continue
                if path.resolve() in db_paths:
                    continue
                # Checked before ignored_paths on purpose: an explicit
                # status='deleted' row outranks a .gitignore match.
                if path.resolve() in db_deleted_paths:
                    try:
                        _ensure_writable(path)
                        path.unlink()
                        deleted += 1
                    except OSError as e:
                        logger.warning(f"Could not unlink DB-deleted {path}: {e}")
                    continue
                if path.resolve() in ignored_paths:
                    preserved_ignored += 1
                    continue
                try:
                    _ensure_writable(path)
                    path.unlink()
                    deleted += 1
                except OSError as e:
                    logger.warning(f"Could not unlink stale {path}: {e}")

            if preserved_ignored:
                logger.debug(
                    f"Preserved {preserved_ignored} gitignored file(s) "
                    f"in {project_slug} checkout (not templedb's business)"
                )

            # Sweep empty directories bottom-up so parents can drop after children
            for dirpath in sorted(
                (p for p in checkout_dir.rglob('*') if p.is_dir()),
                key=lambda p: len(p.parts), reverse=True,
            ):
                if any(part in _SKIP_DIRS for part in dirpath.relative_to(checkout_dir).parts):
                    continue
                try:
                    dirpath.rmdir()  # only removes if empty
                except OSError:
                    pass  # not empty — fine

            if deleted:
                logger.info(f"Removed {deleted} stale files no longer in DB active set")

            # Ensure git repo with committed files (git daemon needs commits to serve)
            git_dir = checkout_dir / ".git"
            if not git_dir.exists():
                subprocess.run(["git", "init"], cwd=str(checkout_dir),
                               capture_output=True, check=False)
                # Enable git daemon export
                (git_dir / "git-daemon-export-ok").touch()

            # A failed stage or commit here is NOT cosmetic, which is why
            # neither is check=False any more. The caller's next step is
            # pushing to a mirror, and git -- not the DB, and not this
            # directory -- is what a push and a flake pin read. So a git
            # step that fails while materialize reports success produces a
            # push of the PREVIOUS head, announced as "Published", and a
            # flake rev that builds stale source. That is exactly what a
            # read-only .git did on 2026-11-08 (see `_SKIP_DIRS` in
            # sync/permissions.py). Returning None instead makes publish
            # refuse to push, which is its documented policy for a failed
            # earlier step.
            add = subprocess.run(["git", "add", "-A"], cwd=str(checkout_dir),
                                 capture_output=True, text=True, check=False)
            if add.returncode != 0:
                logger.error(
                    f"Materialize wrote {written} files to {checkout_dir} but "
                    f"`git add -A` failed: {(add.stderr or '').strip()}. The "
                    f"files on disk are correct and git has not recorded "
                    f"them, so nothing downstream (mirror push, flake pin, "
                    f"git daemon) would see them. If .git is read-only: "
                    f"chmod -R u+w {checkout_dir}/.git and re-run."
                )
                return None

            # Only commit if there are actual changes (avoid noisy empty commits)
            diff_result = subprocess.run(
                ["git", "diff", "--cached", "--quiet"],
                cwd=str(checkout_dir), capture_output=True, check=False
            )
            if diff_result.returncode != 0:
                # Read the previous commit's watermark BEFORE committing, or the
                # manifest would describe itself. Failure here must not fail the
                # materialize: the manifest is a label on work that is already
                # correct on disk and staged in git, so a broken label is worth
                # strictly less than the push it would block. Hence the bare
                # except and the generic message as the fallback.
                try:
                    body, _head = self._materialize_manifest(
                        conn, proj["id"], checkout_dir)
                except Exception as exc:  # noqa: BLE001 - see above
                    logger.warning(
                        f"Could not build the materialize manifest for "
                        f"{project_slug} ({exc}); committing with the plain "
                        f"message. The snapshot itself is unaffected."
                    )
                    body = ""

                message = f"TempleDB materialize ({written} files)"
                if body:
                    message = f"{message}\n\n{body}"

                # There are staged changes — commit them
                commit = subprocess.run(
                    ["git", "commit", "-m", message],
                    cwd=str(checkout_dir), capture_output=True, text=True,
                    check=False,
                    env={**os.environ, "GIT_AUTHOR_NAME": "TempleDB",
                         "GIT_AUTHOR_EMAIL": "templedb@localhost",
                         "GIT_COMMITTER_NAME": "TempleDB",
                         "GIT_COMMITTER_EMAIL": "templedb@localhost"}
                )
                if commit.returncode != 0:
                    logger.error(
                        f"Materialize staged {written} files in "
                        f"{checkout_dir} but `git commit` failed: "
                        f"{(commit.stderr or commit.stdout or '').strip()}. "
                        f"Nothing downstream would ship them."
                    )
                    return None

            suffix = f" ({deleted} stale removed)" if deleted else ""
            logger.info(f"Materialized {written} files to {checkout_dir}{suffix}")
            return checkout_dir

        except PermissionError as e:
            # Distinct from the generic failure below on purpose. The
            # caller turns a failed materialize into "the checkout
            # diverges from the database" and suggests `publish run` or
            # `vcs commit` — neither of which fixes a file mode, and the
            # first pushes to a git mirror. Say what actually happened.
            logger.error(
                f"Materialize failed: cannot write to the {project_slug} "
                f"checkout ({e}). This is a permission problem, NOT a "
                f"content difference — the checkout is chmod'd read-only "
                f"and something outside materialize locked it. Nothing was "
                f"published or committed. Fix with "
                f"`chmod -R u+w {checkout_dir}` and re-run."
            )
            return None
        except Exception as e:
            logger.error(f"Materialize failed: {e}")
            return None

    def update_flake_input(self, project_slug: str, input_name: str) -> Dict[str, Any]:
        """Run `nix flake update <input>` in the project's checkout and mirror
        the updated flake.lock back to the DB.

        Returns {success, stdout, stderr, db_synced} where db_synced is True
        iff the updated lock file was successfully written back to the DB via
        `templedb file set --verify`. If nix succeeded but the DB writeback
        failed, success is still True but db_synced is False and stderr has
        the writeback error.
        """
        checkout = self.materialize_from_db(project_slug, force=False)
        if checkout is None:
            return {"success": False, "stdout": "", "stderr":
                    f"Failed to materialize {project_slug} — commit local "
                    f"changes first, or use --force via a caller that "
                    f"supports it.", "db_synced": False}
        if not (checkout / "flake.nix").exists():
            return {"success": False, "stdout": "", "stderr":
                    f"No flake.nix in {checkout}", "db_synced": False}

        try:
            # Writable for the nix call only. This command's whole purpose
            # is an updated flake.lock to mirror back to the DB, so
            # suppressing the write with --no-write-lock-file would remove
            # the output rather than fix the error.
            with _lock_file_writable(checkout):
                result = subprocess.run(
                    ["nix", "flake", "update", input_name],
                    cwd=str(checkout),
                    capture_output=True, text=True, timeout=180,
                )
        except subprocess.TimeoutExpired:
            return {"success": False, "stdout": "",
                    "stderr": "nix flake update timed out after 180s",
                    "db_synced": False}
        except FileNotFoundError:
            return {"success": False, "stdout": "",
                    "stderr": "nix not found in PATH",
                    "db_synced": False}

        out = {"success": result.returncode == 0,
               "stdout": result.stdout,
               "stderr": result.stderr,
               "db_synced": False}

        if not out["success"]:
            return out

        # Mirror flake.lock back to the DB via `file set --verify` so the
        # source of truth doesn't drift.
        lock_path = checkout / "flake.lock"
        if not lock_path.exists():
            out["stderr"] += "\n(warning: no flake.lock produced)"
            return out

        try:
            with open(lock_path, "rb") as f:
                writeback = subprocess.run(
                    ["templedb", "file", "set", project_slug, "flake.lock",
                     "--verify"],
                    stdin=f, capture_output=True, text=True, timeout=30,
                )
            if writeback.returncode == 0:
                out["db_synced"] = True
            else:
                out["stderr"] += (
                    f"\n(warning: DB writeback of flake.lock failed: "
                    f"{writeback.stderr.strip()})"
                )
        except Exception as e:
            out["stderr"] += f"\n(warning: DB writeback error: {e})"

        return out

    def lock_checkout(self, project_slug: str):
        """Make checkout files read-only after generate-all.

        DB is the source of truth — edits should go through
        `templedb edit <slug>` or the GUI, not the checkout directory.
        """
        checkout_dir = self._checkout_dir_for(project_slug)

        if not checkout_dir.exists():
            return 0

        locked = 0
        for fpath in checkout_dir.rglob("*"):
            if fpath.is_file() and '.git' not in fpath.parts:
                fpath.chmod(0o444)
                locked += 1

        # Final git commit (only if changes exist). Logged on failure for
        # the same reason as in `materialize_from_db`: a lost commit here
        # is invisible until a later push ships the wrong head.
        add = subprocess.run(["git", "add", "-A"], cwd=str(checkout_dir),
                             capture_output=True, text=True, check=False)
        if add.returncode != 0:
            logger.error(
                f"lock_checkout: `git add -A` failed in {checkout_dir}: "
                f"{(add.stderr or '').strip()}. {locked} file(s) were "
                f"locked but git recorded nothing."
            )
            return locked
        diff_result = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=str(checkout_dir), capture_output=True, check=False
        )
        if diff_result.returncode != 0:
            commit = subprocess.run(
                ["git", "commit", "-m",
                 f"TempleDB locked ({locked} files read-only)"],
                cwd=str(checkout_dir), capture_output=True, text=True,
                check=False,
                env={**os.environ, "GIT_AUTHOR_NAME": "TempleDB",
                     "GIT_AUTHOR_EMAIL": "templedb@localhost",
                     "GIT_COMMITTER_NAME": "TempleDB",
                     "GIT_COMMITTER_EMAIL": "templedb@localhost"}
            )
            if commit.returncode != 0:
                logger.error(
                    f"lock_checkout: `git commit` failed in {checkout_dir}: "
                    f"{(commit.stderr or commit.stdout or '').strip()}"
                )
        return locked

    def unlock_checkout(self, project_slug: str):
        """Make checkout files writable for generate-all to modify."""
        checkout_dir = self._checkout_dir_for(project_slug)

        if not checkout_dir.exists():
            return
        for fpath in checkout_dir.rglob("*"):
            if fpath.is_file() and '.git' not in fpath.parts:
                fpath.chmod(0o644)

    def get_project_checkout_path(self, project_slug: str) -> Optional[Path]:
        """Get the checkout path for a project.

        If no checkout exists, auto-materializes from DB.
        """
        sudo_user = os.environ.get('SUDO_USER')
        real_home = Path(f'/home/{sudo_user}') if sudo_user else Path.home()

        # Check standard locations
        checkout_paths = [
            real_home / ".config" / "templedb" / "checkouts" / project_slug,
            real_home / "projects" / project_slug,
            Path("/tmp") / f"templedb_checkout_{project_slug}",
        ]

        for path in checkout_paths:
            if path.exists() and (path / "flake.nix").exists():
                return path
            elif path.exists() and (path / "configuration.nix").exists():
                return path

        # No checkout found — auto-materialize from DB
        logger.info(f"No checkout found for {project_slug}, materializing from DB...")
        return self.materialize_from_db(project_slug)

    def get_config_file_path(self, checkout_path: Path) -> Optional[Path]:
        """Find the main config file (flake.nix or configuration.nix)"""
        flake_path = checkout_path / "flake.nix"
        if flake_path.exists():
            return flake_path

        config_path = checkout_path / "configuration.nix"
        if config_path.exists():
            return config_path

        return None

    def update_system_symlink(self, config_path: Path, dry_run: bool = False) -> bool:
        """Update /etc/nixos symlinks to point to checkout config files.

        Always symlinks flake.nix/configuration.nix. Also symlinks home.nix
        and any other .nix files that /etc/nixos currently tracks (i.e. already
        has a symlink for), so the checkout stays the single source of truth.

        Args:
            config_path: Path to flake.nix or configuration.nix in the checkout
            dry_run: If True, only show what would be done

        Returns:
            True if all symlinks were created successfully
        """
        checkout_dir = config_path.parent
        etc_nixos = Path("/etc/nixos")

        # Build the list of (source, target) pairs to symlink.
        # Always include the primary config file.
        if config_path.name == "flake.nix":
            pairs = [(config_path, etc_nixos / "flake.nix")]
        else:
            pairs = [(config_path, etc_nixos / "configuration.nix")]

        # Add every .nix file in the checkout that either:
        #   a) already has a symlink in /etc/nixos (repair/update it), or
        #   b) is home.nix (always managed by templedb)
        for src in sorted(checkout_dir.glob("*.nix")):
            if src == config_path:
                continue  # already added above
            target = etc_nixos / src.name
            if src.name == "home.nix" or (target.exists() or target.is_symlink()):
                pairs.append((src, target))

        if dry_run:
            print("Would update /etc/nixos symlinks:")
            for src, target in pairs:
                print(f"  {target} -> {src}")
            return True

        # Pre-check sudo before attempting symlink operations
        if not self.check_sudo_access():
            raise SystemServiceError(
                "Cannot update /etc/nixos symlinks: sudo requires a password.\n"
                "Run in an interactive terminal, or configure passwordless sudo."
            )

        try:
            for src, target in pairs:
                cmd = ["sudo", "ln", "-sf", str(src), str(target)]
                subprocess.run(cmd, check=True)
                logger.info(f"Updated symlink: {target} -> {src}")
            return True
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to update symlink: {e}")
            raise SystemServiceError(f"Failed to update symlink (exit code {e.returncode})")

    def run_nixos_rebuild(
        self,
        command: str,
        flake_path: Optional[Path] = None,
        dry_run: bool = False,
        verbose: bool = False,
        show_trace: bool = False,
        no_update_lock_file: bool = False,
        quiet: bool = False,
    ) -> Dict[str, Any]:
        """Run nixos-rebuild command

        Args:
            command: One of 'test', 'switch', 'boot', 'build', 'dry-build', 'dry-activate'
            flake_path: Path to flake directory (for flake-based configs)
            dry_run: If True, use 'dry-activate' command instead
            verbose: If True, pass --print-build-logs to nixos-rebuild
            show_trace: If True, pass --show-trace for full Nix eval stack traces
            quiet: If True, filter out nix store paths and copying lines from display

        Returns:
            Dict with exit_code, stdout, stderr, and nixos_generation (if applicable)
        """
        # If dry_run is True, use dry-activate command
        if dry_run and command in ['test', 'switch']:
            command = 'dry-activate'
        elif dry_run and command in ['build', 'boot']:
            command = 'dry-build'

        cmd = ["sudo", "nixos-rebuild", command]

        if flake_path:
            cmd.extend(["--flake", str(flake_path)])
        if verbose:
            cmd.append("--print-build-logs")
        if show_trace:
            cmd.append("--show-trace")
        if no_update_lock_file:
            cmd.append("--no-update-lock-file")

        logger.info(f"Running: {' '.join(cmd)}")
        print(f"Running: {' '.join(cmd)}")

        def _should_display(line: str) -> bool:
            """Filter noisy nix output when in quiet mode."""
            if not quiet:
                return True
            if '/nix/store/' in line:
                return False
            stripped = line.strip()
            if stripped.startswith('copying path'):
                return False
            if stripped.startswith('these ') and (
                'will be built' in line or 'will be fetched' in line
            ):
                return False
            return True

        # Read before the rebuild so _generation_after can tell "the
        # profile moved" from "the profile already pointed there".
        # Exit code alone cannot answer that -- see _generation_after.
        generation_before = (
            self._system_profile_generation()
            if command in ("switch", "boot") else None
        )

        try:
            result = self._run_streaming(cmd, timeout=1800, should_display=_should_display)
        except Exception as e:
            raise SystemServiceError(f"Failed to run nixos-rebuild: {e}")

        if result['timed_out']:
            # Still the one path that can activate a generation and
            # record nothing: switch-to-configuration runs as a detached
            # systemd unit, so killing nixos-rebuild does not stop it.
            # `templedb nix scan-generations` backfills from the profile
            # links if this fires.
            raise SystemServiceError("nixos-rebuild command timed out after 30 minutes")

        out = result['stdout']
        err = result['stderr']
        return {
            'exit_code': result['exit_code'],
            'stdout': out,
            'stderr': err,
            'nixos_generation': self._generation_after(command,
                                                       result['exit_code'],
                                                       generation_before),
            'success': result['exit_code'] == 0,
        }

    SYSTEM_PROFILE = "/nix/var/nix/profiles/system"

    def _generation_after(self, command: str, exit_code: int,
                          generation_before: Optional[int] = None) -> Optional[int]:
        """The NixOS generation this rebuild produced, or None.

        Only `switch` and `boot` move the system profile. `test` activates
        without creating a generation and `build`/`dry-*` do not activate at
        all, so for those the profile still names the PREVIOUS generation and
        returning it would attribute someone else's number to this row. Note
        dry_run has already rewritten command to dry-activate/dry-build by
        the time we get here, so those fall out of the check naturally.

        **A nonzero exit does NOT mean the profile did not move**, which is
        what this used to assume. `switch-to-configuration` exits 101 when
        activation succeeded but some units failed to restart: the
        generation is built, linked and live, and only the restart of
        something incidental failed. nixos-rebuild propagates that 101, so
        the old `exit_code != 0 -> None` turned a real generation into a
        None, and `switch_system`'s `if result['success']` then skipped
        recording entirely -- no nix_generations row and no
        system_deployments row either, which is why the gap did not look
        like a `record_generation` failure. zMothership2 lost generations
        402 (2026-12-02, exit 101) and 403 (2026-12-03, exit 101, and the
        LIVE system) that way before `generation_log_covers_profile_links`
        reported the hole.

        So the question asked is whether the profile actually moved, with
        the exit code only used to pick a floor: on success the live number
        is this rebuild's whatever it was before, and on failure it counts
        only if it is higher than where we started.
        """
        if command not in ("switch", "boot"):
            return None
        live = self._system_profile_generation()
        if exit_code == 0:
            return live
        if live is None or generation_before is None:
            # Nothing to compare against -- stay with the old
            # conservative answer rather than guess.
            return None
        return live if live > generation_before else None

    def _system_profile_generation(self) -> Optional[int]:
        """Read the live generation number from the system profile symlink.

        /nix/var/nix/profiles/system -> system-<N>-link is what `nix-env
        --list-generations -p` reads and what the bootloader entries are
        built from, so it is the authority on which generation exists.

        This replaces scraping the number out of nixos-rebuild's output,
        which never worked: modern nixos-rebuild does not print a generation
        number at all (it ends at "Done. The new configuration is
        /nix/store/..."), so every successful switch recorded NULL and
        `nixos system status` reported "unknown". The old patterns were also
        a mis-attribution hazard — a bare `generation (\\d+)` would happily
        match home-manager's own generation counter when a home-manager
        derivation appeared in the system build log, writing an unrelated
        number into a column named nixos_generation. record_deployment
        already warns against exactly that conflation.
        """
        try:
            target = os.readlink(self.SYSTEM_PROFILE)
        except OSError as e:
            logger.debug(f"Could not read {self.SYSTEM_PROFILE}: {e}")
            return None

        match = re.search(r"system-(\d+)-link", os.path.basename(target))
        if not match:
            logger.debug(
                f"{self.SYSTEM_PROFILE} points at {target!r}, which does not "
                "look like system-<N>-link"
            )
            return None
        return int(match.group(1))

    def record_deployment(
        self,
        project_slug: str,
        checkout_path: Path,
        config_path: Path,
        command: str,
        result: Dict[str, Any]
    ) -> int:
        """Record system deployment in database

        Args:
            project_slug: Project slug
            checkout_path: Path to project checkout
            config_path: Path to config file used
            command: nixos-rebuild command used
            result: Result dict from run_nixos_rebuild

        Returns:
            Deployment ID
        """
        project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
        if not project:
            raise SystemServiceError(f"Project not found: {project_slug}")

        deployment_id = execute("""
            INSERT INTO system_deployments (
                project_id,
                checkout_path,
                config_path,
                is_active,
                nixos_generation,
                command,
                exit_code,
                output,
                created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            project['id'],
            str(checkout_path),
            str(config_path),
            # Active means "this is the live system", which is a question
            # about the profile and not about the exit code: an exit-101
            # switch (activation fine, a unit failed to restart) produced
            # the generation now booted. result['nixos_generation'] is
            # already non-None only when the profile moved -- see
            # _generation_after -- so it is the right witness here.
            1 if (result['success'] or result.get('nixos_generation')) else 0,
            # Deliberately NOT falling back to result['generation'] here:
            # that's the home-manager generation, a separate numbering from
            # NixOS generations, and conflating them in a column named
            # nixos_generation would make system-history lie. If home-switch
            # rows need a queryable generation, they need their own column.
            result.get('nixos_generation'),
            command,
            result['exit_code'],
            result['stdout'] + "\n\n" + result['stderr'],
            getpass.getuser()
        ))

        logger.info(f"Recorded deployment {deployment_id} for {project_slug}")

        # Record NixOS generation with VCS linkage. Gated on a generation
        # having actually appeared rather than on success, so a partially
        # failed switch that nonetheless went live still gets a
        # nix_generations row -- the alternative is a hole in the log that
        # only generation_log_covers_profile_links ever notices.
        if result['success'] or result.get('nixos_generation'):
            try:
                self._record_nix_generation(
                    project_slug=project_slug,
                    project_id=project['id'],
                    switch_action=command,
                    system_deployment_id=deployment_id,
                    toplevel_path=os.readlink("/run/current-system"),
                )
            except Exception as e:
                logger.warning(f"Failed to record nix generation: {e}")

        return deployment_id

    def _record_nix_generation(self, project_slug: str, project_id: int,
                               switch_action: str, system_deployment_id: int,
                               toplevel_path: str):
        """Record a NixOS generation with full VCS and closure linkage."""
        from services.nix_store_service import NixStoreService

        # Find the latest VCS commit for this project
        commit = query_one("""
            SELECT c.id, c.commit_hash FROM vcs_commits c
            JOIN vcs_branches b ON c.id = b.head_commit_id
            WHERE b.project_id = ? AND b.is_default = 1
        """, (project_id,))

        svc = NixStoreService()
        svc.record_generation(
            toplevel_path=toplevel_path,
            switch_action=switch_action,
            commit_id=commit["id"] if commit else None,
            commit_hash=commit["commit_hash"] if commit else None,
            project_id=project_id,
            system_deployment_id=system_deployment_id,
        )
        logger.info(f"Recorded nix generation for {project_slug} → {toplevel_path[:60]}")

    def get_active_deployment(self) -> Optional[Dict[str, Any]]:
        """Get currently active system deployment"""
        return query_one("""
            SELECT
                sd.id,
                sd.deployed_at,
                sd.checkout_path,
                sd.config_path,
                sd.nixos_generation,
                sd.command,
                p.slug as project_slug,
                p.name as project_name
            FROM system_deployments sd
            JOIN projects p ON sd.project_id = p.id
            WHERE sd.is_active = 1
            ORDER BY sd.deployed_at DESC
            LIMIT 1
        """)

    def get_system_status(self) -> Dict[str, Any]:
        """Summarise the live system for `nixos system status`.

        last_switch comes from the active system_deployments row — what
        TempleDB believes it deployed. nixos_version and the generation are
        read from the running system, so a mismatch between the two is
        visible rather than papered over by reporting DB state as truth.

        The generation prefers the recorded value but falls back to the live
        system profile, because every row written before the extraction fix
        has nixos_generation NULL (nixos-rebuild never printed the number
        the old parser looked for). Without the fallback this command would
        keep answering "unknown" for the running system until the next
        switch happened to record one. generation_source says which it was,
        so a caller can tell a recorded number from an observed one.
        """
        active = self.get_active_deployment() or {}
        recorded_generation = active.get('nixos_generation')
        live_generation = self._system_profile_generation()

        nixos_version = 'unknown'
        try:
            result = subprocess.run(
                ['nixos-version'],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                nixos_version = result.stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug(f"Could not read nixos-version: {e}")

        generation = recorded_generation or live_generation
        return {
            'current_generation': generation if generation is not None else 'unknown',
            'generation_source': (
                'recorded' if recorded_generation is not None
                else 'live system profile' if live_generation is not None
                else 'unavailable'
            ),
            'last_switch': active.get('deployed_at') or 'unknown',
            'nixos_version': nixos_version,
            'project_slug': active.get('project_slug'),
            'config_path': active.get('config_path'),
        }

    def get_deployment_history(
        self,
        project_slug: Optional[str] = None,
        limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Get deployment history

        Args:
            project_slug: Filter by project (optional)
            limit: Maximum number of records to return
        """
        if project_slug:
            return query_all("""
                SELECT
                    sd.id,
                    sd.deployed_at,
                    sd.checkout_path,
                    sd.config_path,
                    sd.is_active,
                    sd.nixos_generation,
                    sd.command,
                    sd.exit_code,
                    sd.created_by,
                    p.slug as project_slug,
                    p.name as project_name
                FROM system_deployments sd
                JOIN projects p ON sd.project_id = p.id
                WHERE p.slug = ?
                ORDER BY sd.deployed_at DESC
                LIMIT ?
            """, (project_slug, limit))
        else:
            return query_all("""
                SELECT
                    sd.id,
                    sd.deployed_at,
                    sd.checkout_path,
                    sd.config_path,
                    sd.is_active,
                    sd.nixos_generation,
                    sd.command,
                    sd.exit_code,
                    sd.created_by,
                    p.slug as project_slug,
                    p.name as project_name
                FROM system_deployments sd
                JOIN projects p ON sd.project_id = p.id
                ORDER BY sd.deployed_at DESC
                LIMIT ?
            """, (limit,))

    def rollback_to_deployment(self, deployment_id: int) -> Dict[str, Any]:
        """Rollback to a previous deployment

        This updates the symlink to point to the previous deployment's config
        and runs nixos-rebuild switch.
        """
        deployment = query_one("""
            SELECT
                sd.checkout_path,
                sd.config_path,
                sd.nixos_generation,
                p.slug as project_slug
            FROM system_deployments sd
            JOIN projects p ON sd.project_id = p.id
            WHERE sd.id = ?
        """, (deployment_id,))

        if not deployment:
            raise SystemServiceError(f"Deployment {deployment_id} not found")

        config_path = Path(deployment['config_path'])
        if not config_path.exists():
            raise SystemServiceError(f"Config file no longer exists: {config_path}")

        # Update symlink
        self.update_system_symlink(config_path)

        # Rebuild system
        flake_path = config_path.parent if config_path.name == "flake.nix" else None
        result = self.run_nixos_rebuild("switch", flake_path=flake_path)

        if result['success']:
            # Record as new deployment
            self.record_deployment(
                deployment['project_slug'],
                Path(deployment['checkout_path']),
                config_path,
                'switch (rollback)',
                result
            )

        return result

    def _render_templates(self, project_slug: str) -> int:
        """Render all configuration templates for a project

        Args:
            project_slug: Project slug

        Returns:
            Number of templates rendered
        """
        from template_renderer import TemplateRenderer

        checkout_path = self.get_project_checkout_path(project_slug)
        if not checkout_path:
            logger.warning(f"No checkout found for {project_slug}, skipping template rendering")
            return 0

        renderer = TemplateRenderer()
        count = renderer.render_project_templates(project_slug, checkout_path)

        if count > 0:
            logger.info(f"Rendered {count} template(s) for {project_slug}")
            print(f"📝 Rendered {count} configuration template(s)")

            # Auto-commit generated files for Nix flakes
            # Nix flakes only see files tracked in git
            try:
                # Add only generated config files in modules/*/config.nix
                subprocess.run(
                    ["git", "add", "modules/*/config.nix"],
                    cwd=checkout_path,
                    check=False,
                    capture_output=True
                )
                # Commit if there are changes
                result = subprocess.run(
                    ["git", "commit", "-m", "Auto-update generated config from TempleDB templates"],
                    cwd=checkout_path,
                    capture_output=True,
                    text=True
                )
                if result.returncode == 0:
                    logger.info("Auto-committed generated config files")
            except Exception as e:
                logger.warning(f"Could not auto-commit generated files: {e}")

        return count

    def test_system(self, project_slug: str, dry_run: bool = False) -> Dict[str, Any]:
        """Test system configuration without activating

        This is the safe way to test changes before committing to them.
        Uses 'nixos-rebuild test' which applies but doesn't add to boot.
        """
        # Render templates before testing
        self._render_templates(project_slug)

        checkout_path = self.get_project_checkout_path(project_slug)
        if not checkout_path:
            raise SystemServiceError(
                f"Could not find checkout for {project_slug}. "
                f"Expected at ~/.config/templedb/checkouts/{project_slug}"
            )

        config_path = self.get_config_file_path(checkout_path)
        if not config_path:
            raise SystemServiceError(
                f"No flake.nix or configuration.nix found in {checkout_path}"
            )

        # Configure git safe directory when running with sudo
        if os.environ.get('SUDO_USER'):
            try:
                subprocess.run(
                    ["git", "config", "--global", "--add", "safe.directory", str(checkout_path)],
                    check=False,  # Don't fail if already configured
                    capture_output=True
                )
            except Exception:
                pass  # Ignore errors, not critical

        # Update symlink
        self.update_system_symlink(config_path, dry_run=dry_run)

        # Run test
        flake_path = checkout_path if config_path.name == "flake.nix" else None
        result = self.run_nixos_rebuild("test", flake_path=flake_path, dry_run=dry_run)

        if not dry_run and result['success']:
            self.record_deployment(project_slug, checkout_path, config_path, 'test', result)

        return result

    def switch_system(self, project_slug: str, dry_run: bool = False, with_home_manager: bool = False, verbose: bool = False, show_trace: bool = False, no_update_lock_file: bool = False, quiet: bool = False, checkout_path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
        """Switch to system configuration (permanent)

        This activates the configuration and adds it to boot menu.
        Use test_system() first to verify changes.

        Args:
            project_slug: Project slug
            dry_run: If True, only show what would be done
            with_home_manager: If True, also rebuild home-manager after NixOS
            checkout_path: Pre-materialized checkout path. If provided, skips
                          redundant materialize_from_db() call.
            force: If True, materialize overwrites local changes in the
                   checkout. If False (default) and the checkout diverges
                   from DB, abort with a clear diff so the caller can
                   commit the local changes to DB before proceeding --
                   otherwise the switch would silently build against
                   whatever mix of on-disk edits and stale DB content
                   exists in the checkout tree.

        Returns:
            Dict with rebuild results including home-manager if applicable
        """
        # Pre-check sudo access before doing expensive work
        if not dry_run and not self.check_sudo_access():
            raise SystemServiceError(
                "sudo requires a password. Run in an interactive terminal, "
                "or configure passwordless sudo for this user."
            )

        # Use pre-materialized path if provided, otherwise materialize.
        # force=True lets materialize overwrite local edits; without it,
        # a conflict aborts the switch entirely rather than falling back
        # to the possibly-inconsistent existing checkout (the old
        # behavior was silent and confusing: user runs sudo sed on
        # /etc/nixos/flake.nix; switch materializes DB over it silently
        # if there was no other divergence; user's build uses stale
        # inputs and they don't know why).
        if checkout_path is None:
            checkout_path = self.materialize_from_db(project_slug, force=force)
            if not checkout_path:
                # materialize refused because of a conflict AND force=False.
                # Bail with a pointer to the two escapes rather than
                # papering over with a stale checkout.
                raise SystemServiceError(
                    f"Refusing to switch: {project_slug} checkout has local "
                    f"changes that differ from DB (see warnings above).\n"
                    f"Fix one of:\n"
                    f"  A. Persist those edits to DB:\n"
                    f"     templedb file set {project_slug} <path> --content \"...\"\n"
                    f"     Then re-run the switch.\n"
                    f"  B. Discard the local edits and use the DB copy:\n"
                    f"     Re-run with --force."
                )

        if not checkout_path:
            raise SystemServiceError(
                f"Could not find or materialize checkout for {project_slug}. "
                f"Import files first: templedb project import /path/to/config"
            )

        # Render templates after materialize
        self._render_templates(project_slug)

        config_path = self.get_config_file_path(checkout_path)
        if not config_path:
            raise SystemServiceError(
                f"No flake.nix or configuration.nix found in {checkout_path}"
            )

        # Configure git safe directory when running with sudo
        if os.environ.get('SUDO_USER'):
            try:
                subprocess.run(
                    ["git", "config", "--global", "--add", "safe.directory", str(checkout_path)],
                    check=False,  # Don't fail if already configured
                    capture_output=True
                )
            except Exception:
                pass  # Ignore errors, not critical

        # Update symlink
        self.update_system_symlink(config_path, dry_run=dry_run)

        # Run switch
        flake_path = checkout_path if config_path.name == "flake.nix" else None
        result = self.run_nixos_rebuild("switch", flake_path=flake_path, dry_run=dry_run, verbose=verbose, show_trace=show_trace, no_update_lock_file=no_update_lock_file, quiet=quiet)

        # If home-manager rebuild requested and nixos-rebuild succeeded
        if with_home_manager and result['success'] and not dry_run:
            logger.info("Rebuilding home-manager configuration...")
            hm_result = self._rebuild_home_manager(checkout_path)
            result['home_manager'] = hm_result

        # Record a switch that moved the system profile even if
        # nixos-rebuild exited nonzero. Exit 101 from
        # switch-to-configuration means "activated, but a unit failed to
        # restart" -- the generation is live, and skipping the record
        # because of it is what silently stopped the generation log on
        # zMothership2 at 401 while 403 was running.
        if not dry_run and (result['success'] or result.get('nixos_generation')):
            self.record_deployment(project_slug, checkout_path, config_path, 'switch', result)

        return result

    def _run_streaming(
        self,
        cmd: List[str],
        timeout: int,
        should_display: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, Any]:
        """Run CMD with stdout/stderr tee'd live to the terminal and captured.

        All output is captured to the returned buffers; `should_display`
        (line -> bool) is only consulted when deciding whether to also
        echo that line to the user's terminal. Default: echo everything.

        Returns a dict with exit_code (int, -1 on timeout), stdout (str),
        stderr (str), and timed_out (bool).
        """
        import io, threading

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def _tee(src, buf, dest):
            for line in src:
                buf.write(line)
                if should_display is None or should_display(line):
                    dest.write(line)
                    dest.flush()

        t_out = threading.Thread(target=_tee, args=(proc.stdout, stdout_buf, sys.stdout))
        t_err = threading.Thread(target=_tee, args=(proc.stderr, stderr_buf, sys.stderr))
        t_out.start(); t_err.start()

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            timed_out = True
        finally:
            t_out.join(); t_err.join()

        return {
            'exit_code': proc.returncode if not timed_out else -1,
            'stdout': stdout_buf.getvalue(),
            'stderr': stderr_buf.getvalue(),
            'timed_out': timed_out,
        }

    _HM_ATTR_MISSING_MARKERS = (
        'does not provide attribute',
        'has no attribute',
        'attribute \'homeConfigurations\' missing',
        'attribute \'home-manager\' missing',
    )

    def _rebuild_home_manager(
        self,
        flake_path: Path,
        build_timeout: int = 1800,
        activate_timeout: int = 600,
    ) -> Dict[str, Any]:
        """Rebuild home-manager configuration from a flake.

        Tries the module-embedded attribute first (home-manager as a NixOS
        module, the common topology on this system), then falls back to the
        standalone `homeConfigurations` attribute. An explicit override can
        be set via system_config key `nixos.home_manager_attr` (either a full
        attr like `path/to/flake#foo.bar` or a suffix starting with `#`).

        Output streams live; a per-invocation temp dir holds the --out-link
        so concurrent rebuilds don't race on a shared /tmp path.

        Args:
            flake_path: Path to the flake directory.
            build_timeout: Seconds to wait for `nix build` (default 1800).
            activate_timeout: Seconds to wait for the activation script
                (default 600).

        Returns:
            Dict with success (bool), exit_code (int), stdout (str),
            stderr (str), generation (Optional[int]).
        """
        before = self._hm_profile_state()
        try:
            flake_output = self.get_system_config('nixos.flake_output')
            if not flake_output:
                flake_output = socket.gethostname()
                logger.info(f"Auto-detected flake output from hostname: {flake_output}")

            username = self.get_system_config('nixos.username')
            if not username:
                username = getpass.getuser()
                logger.info(f"Auto-detected username: {username}")

            override = self.get_system_config('nixos.home_manager_attr')
            candidates: List[str] = []
            if override:
                if override.startswith('#'):
                    candidates.append(f"{flake_path}{override}")
                else:
                    candidates.append(override)
            else:
                candidates.extend([
                    f"{flake_path}#nixosConfigurations.{flake_output}"
                    f".config.home-manager.users.{username}.home.activationPackage",
                    f"{flake_path}#homeConfigurations.{username}.activationPackage",
                    f"{flake_path}#homeConfigurations.{flake_output}.activationPackage",
                ])

            outdir = tempfile.mkdtemp(prefix='templedb-hm-')
            out_link = os.path.join(outdir, 'result')

            try:
                build_result = None
                attempted: List[str] = []
                for build_path in candidates:
                    attempted.append(build_path)
                    print(f"  Building home-manager: {build_path}")
                    # A build does not want an updated lock, but nix still
                    # writes one when it finds the committed lock short an
                    # entry, and fails on a read-only tree instead of
                    # building. See `_lock_file_writable`.
                    with _lock_file_writable(flake_path):
                        build_result = self._run_streaming(
                            ["nix", "build", build_path, "--out-link", out_link],
                            timeout=build_timeout,
                        )
                    if build_result['timed_out']:
                        return {
                            'success': False,
                            'exit_code': -1,
                            'stdout': build_result['stdout'],
                            'stderr': build_result['stderr'],
                            'error': f'home-manager build timed out after {build_timeout}s',
                            'generation': None,
                        }
                    if build_result['exit_code'] == 0:
                        break
                    stderr = build_result['stderr']
                    if not any(marker in stderr for marker in self._HM_ATTR_MISSING_MARKERS):
                        # Real build failure, not just wrong attribute path.
                        break
                    logger.info(f"attribute miss on {build_path}, trying next candidate")

                if not build_result or build_result['exit_code'] != 0:
                    logger.warning(
                        "home-manager build failed. Attempted candidates:\n  "
                        + "\n  ".join(attempted)
                    )
                    return {
                        'success': False,
                        'exit_code': build_result['exit_code'] if build_result else -1,
                        'stdout': build_result['stdout'] if build_result else '',
                        'stderr': build_result['stderr'] if build_result else '',
                        'generation': None,
                    }

                print(f"  Activating home-manager generation...")
                activate_result = self._run_streaming(
                    [os.path.join(out_link, 'activate')],
                    timeout=activate_timeout,
                )
                if activate_result['timed_out']:
                    return {
                        'success': False,
                        'exit_code': -1,
                        'stdout': build_result['stdout'] + activate_result['stdout'],
                        'stderr': build_result['stderr'] + activate_result['stderr'],
                        'error': f'home-manager activation timed out after {activate_timeout}s',
                        'generation': None,
                    }

                after = self._hm_profile_state()
                generation = after['generation'] or (
                    self._extract_hm_generation(activate_result['stdout'])
                    or self._extract_hm_generation(activate_result['stderr'])
                )
                success = activate_result['exit_code'] == 0

                # Did anything actually change? Compare the resolved
                # home-path store path, not the generation counter: the
                # counter only falsifies (not advancing proves nothing
                # changed), while a differing store path positively
                # identifies a new closure.
                #
                # Reporting this matters because `home-rebuild` builds
                # from the CHECKOUT, not the DB. A change committed to
                # the DB but not yet published produces a completely
                # successful-looking rebuild of the old config. That
                # happened on 2026-09-24 and cost a debugging cycle: the
                # run printed "✅ activated (generation 49)" while
                # rebuilding the generation that was already live.
                changed = (before.get('home_path') != after.get('home_path')
                           or before.get('generation') != after.get('generation'))

                if success and changed:
                    if before.get('generation') != after.get('generation'):
                        print(f"  ✅ home-manager activated "
                              f"(generation {before.get('generation')} → {generation})")
                    else:
                        print(f"  ✅ home-manager activated (generation {generation}, "
                              f"new closure)")
                elif success:
                    print(f"  ✅ home-manager activated — NO CHANGE "
                          f"(generation {generation} rebuilt identically)")
                    print(f"     If you expected a change, the checkout may be "
                          f"stale: run `templedb publish run <slug>` first.")
                else:
                    print(f"  ❌ home-manager activation failed")

                return {
                    'success': success,
                    'exit_code': activate_result['exit_code'],
                    'stdout': build_result['stdout'] + '\n---activate---\n' + activate_result['stdout'],
                    'stderr': build_result['stderr'] + '\n---activate---\n' + activate_result['stderr'],
                    'generation': generation,
                    'changed': changed,
                    'home_path_before': before.get('home_path'),
                    'home_path_after': after.get('home_path'),
                }
            finally:
                # Remove the per-invocation gcroot; the built path is either
                # already active (nix retains it via the profile symlink) or
                # eligible for eventual GC.
                shutil.rmtree(outdir, ignore_errors=True)

        except Exception as e:
            logger.error(f"home-manager rebuild failed: {e}", exc_info=True)
            return {
                'success': False,
                'error': str(e),
                'generation': None,
            }


    HM_PROFILE = "~/.local/state/nix/profiles/home-manager"

    def _hm_profile_state(self) -> Dict[str, Any]:
        """Read the live home-manager profile: (generation, store path).

        Authoritative, unlike scraping the activation log. The activation
        script only prints "Creating new profile generation N" when
        something actually changed, so a no-op rebuild leaves the regex
        with nothing to match and _extract_hm_generation() falls back to
        reading the symlink — returning the OLD generation as if it were
        the new one. Comparing this before/after is what distinguishes
        "applied your change" from "rebuilt the identical closure".

        Returns {'generation': int|None, 'home_path': str|None}.
        """
        import re
        state: Dict[str, Any] = {'generation': None, 'home_path': None}
        profile = os.path.expanduser(self.HM_PROFILE)
        try:
            target = os.readlink(profile)
            m = re.search(r'home-manager-(\d+)-link', target)
            if m:
                state['generation'] = int(m.group(1))
        except OSError:
            return state
        # The home-path symlink is the real discriminator: two generations
        # can exist with identical contents, but a changed closure always
        # means a different store path.
        try:
            state['home_path'] = os.path.realpath(
                os.path.join(profile, "home-path"))
        except OSError:
            pass
        return state

    def _extract_hm_generation(self, output: str) -> Optional[int]:
        """Extract home-manager generation number from output"""
        import re
        # Look for "Creating new profile generation X" or "generation X"
        patterns = [
            r'profile generation (\d+)',
            r'generation (\d+)',
        ]

        for pattern in patterns:
            match = re.search(pattern, output, re.IGNORECASE)
            if match:
                return int(match.group(1))

        # Fallback: read current generation from profile symlink
        try:
            import os
            profile = os.path.expanduser("~/.local/state/nix/profiles/home-manager")
            target = os.readlink(profile)
            match = re.search(r'home-manager-(\d+)-link', target)
            if match:
                return int(match.group(1))
        except Exception:
            pass

        return None

    def set_project_type(self, project_slug: str, project_type: str) -> None:
        """Set project type for a project

        Args:
            project_slug: Project slug
            project_type: One of 'regular', 'nixos-config', 'service', 'library'
        """
        valid_types = ['regular', 'nixos-config', 'service', 'library']
        if project_type not in valid_types:
            raise SystemServiceError(
                f"Invalid project type: {project_type}. Must be one of {valid_types}"
            )

        execute("""
            UPDATE projects
            SET project_type = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE slug = ?
        """, (project_type, project_slug))

        logger.info(f"Set project {project_slug} type to {project_type}")

    def get_system_config(self, key: str) -> Optional[str]:
        """Get system configuration value from database

        Args:
            key: Configuration key (e.g., 'nixos.flake_output')

        Returns:
            Configuration value or None if not set/empty
        """
        result = query_one("SELECT value FROM system_config WHERE key = ?", (key,))
        if result and result['value']:
            return result['value']
        return None

    def set_system_config(self, key: str, value: str) -> None:
        """Set system configuration value in database

        Args:
            key: Configuration key
            value: Configuration value
        """
        execute("""
            INSERT OR REPLACE INTO system_config (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """, (key, value))
        logger.info(f"Set system config {key} = {value}")

    def list_system_config(self) -> List[Dict[str, Any]]:
        """List all system configuration values"""
        return query_all("""
            SELECT key, value, description, updated_at
            FROM system_config
            ORDER BY key
        """)
