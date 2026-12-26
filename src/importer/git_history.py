#!/usr/bin/env python3
"""
Git History Importer

Imports complete git history into TempleDB database, including:
- All commits with metadata
- All branches and tags
- File versions at each commit
- Commit relationships (parents, merges)
"""

import subprocess
import hashlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass

from db_utils import transaction
from logger import get_logger
from repositories import VCSRepository, FileRepository, ProjectRepository
from importer.scanner import (
    classify_path, GENERIC_TEXT_TYPE, GENERIC_BINARY_TYPE)

logger = get_logger(__name__)

GITLINK_MODE = '160000'  # tree entry for a submodule
ABSENT_MODE = '000000'   # the missing side of an add or delete


@dataclass
class GitCommit:
    """Represents a git commit"""
    hash: str
    author: str
    author_email: str
    committer: str
    committer_email: str
    timestamp: str
    message: str
    parent_hashes: List[str]
    files_changed: List[Tuple[str, str]]


@dataclass
class GitRef:
    """Represents a git ref (branch or tag)"""
    name: str
    ref_type: str  # 'branch' or 'tag'
    commit_hash: str


class FileImportError(RuntimeError):
    """A named path could not be recorded at its Git commit."""


class GitHistoryImporter:
    """Imports complete git history into database"""

    def __init__(self, project_slug: str, git_repo_path: str):
        """
        Initialize git history importer

        Args:
            project_slug: Project slug in database
            git_repo_path: Path to git repository
        """
        self.project_slug = project_slug
        self.git_repo_path = Path(git_repo_path).resolve()

        self.project_repo = ProjectRepository()
        self.vcs_repo = VCSRepository()
        self.file_repo = FileRepository()

        # Verify git repo
        if not (self.git_repo_path / '.git').exists():
            raise ValueError(f"Not a git repository: {self.git_repo_path}")

        # Get project
        self.project = self.project_repo.get_by_slug(project_slug)
        if not self.project:
            raise ValueError(f"Project not found: {project_slug}")

        self.project_id = self.project['id']

    def import_full_history(self, branch: Optional[str] = None) -> Dict:
        """
        Import complete git history

        Args:
            branch: Specific branch to import, or None for all branches

        Returns:
            Dictionary with import statistics
        """
        logger.info(f"Importing git history for {self.project_slug}")

        stats = {
            'commits_imported': 0,
            'branches_imported': 0,
            'tags_imported': 0,
            'files_versioned': 0,
            'files_failed': 0,
            'errors': 0
        }

        refs = self._get_all_refs()
        if branch:
            refs = [r for r in refs if r.ref_type == 'branch'
                    and r.name in (branch, f'refs/heads/{branch}')]
            if not refs:
                raise ValueError(f"Branch not found: {branch}")

        # Peel only selected tags, after applying the branch filter.
        for ref in refs:
            if ref.ref_type == 'tag':
                ref.commit_hash = subprocess.check_output(
                    ['git', 'rev-parse', '--verify', ref.commit_hash + '^{commit}'],
                    cwd=self.git_repo_path, text=True).strip()

        commits = self._get_all_commits(refs)
        # Inserting a commit advances its branch via a trigger. Never use
        # main as scratch space when importing a different branch alone.
        branch_names = [r.name.removeprefix('refs/heads/') for r in refs
                        if r.ref_type == 'branch']
        self._branch_name = ('main' if 'main' in branch_names or not branch_names
                             else branch_names[0])
        self._files_versioned = 0
        operation = "starting import"
        try:
            with transaction() as db:
                # db_utils defers BEGIN until the first write and only rolls
                # back at depth zero. Keep an inner failure local even when
                # our caller owns a transaction and receives failure stats.
                started = not db.in_transaction
                if started:
                    db.execute("BEGIN")
                db.execute("SAVEPOINT git_history")
                try:
                    for commit in commits:
                        operation = f"commit {commit.hash}"
                        if self._import_commit(commit):
                            stats['commits_imported'] += 1
                    for ref in refs:
                        operation = f"ref {ref.name}"
                        if ref.ref_type == 'branch':
                            self._import_branch(ref)
                            stats['branches_imported'] += 1
                        else:
                            self._import_tag(ref)
                            stats['tags_imported'] += 1
                except BaseException:
                    if started:
                        db.rollback()
                    elif db.in_transaction:
                        db.execute("ROLLBACK TO git_history")
                    raise
                finally:
                    if db.in_transaction:
                        db.execute("RELEASE git_history")
                operation = "committing import"
        except Exception as exc:
            logger.error(f"Git history import rolled back during {operation}: {exc}",
                         exc_info=True)
            stats = dict.fromkeys(stats, 0)
            stats['files_failed' if isinstance(exc, FileImportError) else 'errors'] = 1
            return stats

        stats['files_versioned'] = self._files_versioned
        logger.info(f"Git history import complete: {stats}")
        return stats

    def _get_all_refs(self) -> List[GitRef]:
        """Get all branches and tags from git repository"""
        output = subprocess.check_output(
            ['git', 'for-each-ref', '--format=%(refname) %(objectname)',
             'refs/heads/', 'refs/tags/'], cwd=self.git_repo_path, text=True)
        refs = []
        for line in output.splitlines():
            name, sha = line.split()
            kind = 'branch' if name.startswith('refs/heads/') else 'tag'
            refs.append(GitRef(name, kind, sha))
        return refs

    def _get_all_commits(self, refs: List[GitRef]) -> List[GitCommit]:
        """Read only the captured tips, parents first. Git errors must propagate."""
        if not refs:
            return []
        output = subprocess.check_output(
            ['git', 'log', '--reverse', '--topo-order',
             '--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%ai%x00%P',
             *[ref.commit_hash for ref in refs], '--'],
            cwd=self.git_repo_path, text=True)
        commits = []
        for line in output.splitlines():
            sha, author, email, committer, c_email, timestamp, parents = line.split('\0')
            parent_hashes = parents.split()
            commits.append(GitCommit(
                sha, author, email, committer, c_email, timestamp,
                self._get_commit_message(sha), parent_hashes,
                self._get_commit_files(sha, parent_hashes)))
        return commits

    def _get_commit_message(self, commit_hash: str) -> str:
        return subprocess.check_output(
            ['git', 'log', '-1', '--format=%B', commit_hash],
            cwd=self.git_repo_path, text=True).strip()

    def _get_commit_files(self, commit_hash: str, parents: List[str]) -> List[Tuple[str, str]]:
        """Use explicit deletions, including the old side of a rename."""
        revisions = [parents[0], commit_hash] if parents else ['--root', commit_hash]
        output = subprocess.check_output(
            ['git', 'diff-tree', '--no-commit-id', '--raw', '-z',
             '--no-renames', '-r', *revisions, '--'], cwd=self.git_repo_path)
        fields = output.decode('utf-8').removesuffix('\0').split('\0') if output else []
        changes = []
        for meta, path in zip(fields[::2], fields[1::2], strict=True):
            old_mode, new_mode, _, _, status = meta.removeprefix(':').split()
            # A submodule entry names a commit in another repository, so
            # there is no blob here to read and `git show` exits 128.
            # Skip it rather than failing the whole import, but keep the
            # file half of a change between a file and a submodule.
            if GITLINK_MODE in (old_mode, new_mode):
                logger.warning(f"Skipping submodule {path} at {commit_hash[:8]}: "
                               "its content lives in another repository")
                if old_mode not in (GITLINK_MODE, ABSENT_MODE):
                    status = 'D'
                elif new_mode not in (GITLINK_MODE, ABSENT_MODE):
                    status = 'A'
                else:
                    continue
            changes.append((status, path))
        return changes

    def _verify_existing_commit(self, commit_id: int, commit: GitCommit):
        """Refuse to silently reuse incomplete imports or rewrite prior history."""
        rows = self.vcs_repo.query_all("""
            SELECT s.file_path, s.change_type, b.hash_sha256
            FROM vcs_file_states s
            LEFT JOIN content_blobs b ON b.hash_sha256 = s.content_hash
            WHERE s.commit_id = ?
        """, (commit_id,))
        states = {row['file_path']: row for row in rows}
        for status, path in commit.files_changed:
            row = states.get(path)
            if (not row or (row['change_type'] == 'deleted') != (status == 'D')
                    or (status != 'D' and not row['hash_sha256'])):
                raise FileImportError(
                    f"Incomplete existing history for {path} at {commit.hash}. "
                    "Inspect the earlier import before retrying.")

    def _import_commit(self, commit: GitCommit) -> bool:
        # Check if commit already exists
        existing = self.vcs_repo.get_commit_by_hash(self.project_id, commit.hash)
        if existing:
            # Earlier versions could persist just the commit row. A matching
            # SHA alone must not declare such a history complete. Restrict
            # this check to Git imports, since native commits can have a
            # different delta from their exported Git counterparts.
            if (existing['commit_hash'] in (commit.hash[:16].upper(), commit.hash)
                    and self.vcs_repo._file_changes_normalized()):
                self._verify_existing_commit(existing['id'], commit)
            return False

        branch_id = self.vcs_repo.get_or_create_branch(self.project_id, self._branch_name)

        # Create commit record.
        #
        # `commit_hash` is the NATIVE id and `git_commit_hash` is the git
        # SHA. This line used to pass `commit_hash=commit.hash`, putting
        # a 40-char lowercase SHA into the native-id column -- which is
        # the precise defect migration 126 was written to clean up, and
        # which it names at this call site in its own header. 126 fixed
        # the DATA and not the WRITER, so the next history import put it
        # straight back: oeisgame's 38 non-canonical rows were all
        # written after 126 was applied, and `commit_hash_is_canonical`
        # reports them.
        #
        # The minted id matches 126's rule exactly -- upper(substr(sha,
        # 1, 16)) -- so it is deterministic, derived from the SHA so the
        # link stays legible, and the same shape as every other native
        # id. The raw SHA is not lost: it goes to git_commit_hash, and
        # `get_commit_by_hash` matches EITHER column, so every existing
        # reference to a lowercase SHA in a report, handoff or commit
        # message still resolves.
        native_hash = commit.hash[:16].upper()

        commit_id = self.vcs_repo.create_commit(
            project_id=self.project_id,
            branch_id=branch_id,
            commit_hash=native_hash,
            author=commit.author,
            message=commit.message,
            parent_hash=commit.parent_hashes[0] if commit.parent_hashes else None
        )

        # Record the git SHA. Written immediately rather than in a later
        # pass because the parent lookup in create_commit resolves
        # `parent_hash` (a raw SHA) through git_commit_hash, and commits
        # arrive in topological order -- so a child imported next must
        # find its parent's SHA already stored, or its parent link is
        # silently dropped.
        self.vcs_repo.execute(
            "UPDATE vcs_commits SET git_commit_hash = ? WHERE id = ?",
            (commit.hash, commit_id),
            commit=False
        )

        # Store additional metadata
        if commit.author_email:
            self.vcs_repo.execute(
                "UPDATE vcs_commits SET author_email = ? WHERE id = ?",
                (commit.author_email, commit_id),
                commit=False
            )

        for status, file_path in commit.files_changed:
            try:
                self._import_file_version(commit_id, commit.hash, file_path, status)
            except Exception as exc:
                raise FileImportError(f"{file_path} at {commit.hash}: {exc}") from exc
            self._files_versioned += 1
        return True

    def _import_file_version(self, commit_id: int, commit_hash: str, file_path: str,
                             status: str):
        file_record = self.file_repo.get_by_path(self.project_id, file_path)
        if status == 'D':
            if not file_record:
                raise ValueError("missing file record for deletion")
            self.vcs_repo.record_file_change(
                commit_id=commit_id, file_id=file_record['id'],
                change_type='deleted', old_path=file_path)
            return

        content = subprocess.check_output(
            ['git', 'show', f'{commit_hash}:{file_path}'], cwd=self.git_repo_path)

        digest = hashlib.sha256(content).hexdigest()
        try:
            text = content.decode('utf-8')
        except UnicodeDecodeError:
            text = None
        binary = text is None

        if not file_record:
            # History needs a stable file id, but does not populate the
            # working tree. Never publish a historical path as an active
            # file with no current content, even transiently.
            file_name = Path(file_path).name
            component_name = Path(file_path).stem
            file_type_id = self._get_file_type_id(
                file_path, is_binary=binary)

            file_id = self.file_repo.execute("""
                INSERT INTO project_files
                (project_id, file_path, file_name, file_type_id, component_name, status)
                VALUES (?, ?, ?, ?, ?, 'archived')
            """, (self.project_id, file_path, file_name, file_type_id, component_name), commit=False)
        else:
            # `get_file_by_path` projects `pf.id`, not `pf.id AS
            # file_id`, so this raised KeyError('file_id') for every
            # path that ALREADY had a row — i.e. every file in a
            # project that was imported before its history was. The
            # per-file handler then logged it as a warning and the run
            # still reported success.
            file_id = file_record['id']

        self.file_repo.execute("""
            INSERT INTO content_blobs
            (hash_sha256, content_text, content_blob, content_type, encoding, file_size_bytes)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(hash_sha256) DO NOTHING
        """, (digest, text, content if binary else None, 'binary' if binary else 'text',
              None if binary else 'utf-8', len(content)), commit=False)

        change_type = 'added' if status == 'A' else 'modified'
        self.vcs_repo.record_file_change(
            commit_id=commit_id,
            file_id=file_id,
            change_type=change_type,
            old_hash=None,
            new_hash=digest,
            new_path=file_path
        )

    def _import_branch(self, ref: GitRef):
        """Import a branch reference"""
        branch_name = ref.name.removeprefix('refs/heads/')

        # Get or create branch
        branch_id = self.vcs_repo.get_or_create_branch(self.project_id, branch_name)

        # Update branch to point to correct commit
        commit = self.vcs_repo.get_commit_by_hash(self.project_id, ref.commit_hash)

        if not commit:
            raise ValueError(f"Missing target {ref.commit_hash}")
        self.vcs_repo.execute("""
            UPDATE vcs_branches SET head_commit_id = ?
            WHERE id = ? AND head_commit_id IS NOT ?
        """, (commit['id'], branch_id, commit['id']), commit=False)

    def _import_tag(self, ref: GitRef):
        commit = self.vcs_repo.get_commit_by_hash(self.project_id, ref.commit_hash)
        if not commit:
            raise ValueError(f"Missing target {ref.commit_hash}")
        self.vcs_repo.execute("""
            INSERT INTO vcs_tags (project_id, tag_name, commit_id)
            VALUES (?, ?, ?)
            ON CONFLICT(project_id, tag_name) DO UPDATE SET commit_id = excluded.commit_id
            WHERE vcs_tags.commit_id != excluded.commit_id
        """, (self.project_id, ref.name.removeprefix('refs/tags/'), commit['id']), commit=False)

    def _get_file_type_id(self, file_path: str, is_binary: bool = False) -> int:
        """Resolve a file type id for a path. Never returns None.

        `project_files.file_type_id` is `INTEGER NOT NULL` with no default,
        so a None here is not a soft "unknown" — it is an aborted INSERT.
        This function used to carry its own nine-entry extension map and
        fall back to the literal type name 'unknown', and BOTH halves of
        that were broken against the live `file_types` table:

          - there is no 'unknown' row, so every unmapped extension
            (.cjs, .mjs, .gd, .png, .html, .sh, .toml, ...) resolved to
            None;
          - and five of the nine mapped names do not exist either —
            'sql', 'text', 'json' and 'yaml' are spelled `sql_file`,
            `text_file`, `config_json` and `config_yaml`.

        So only .py/.js/.ts/.md could ever import, and everything else
        raised `NOT NULL constraint failed: project_files.file_type_id`
        part-way through a history import — leaving the project half
        written, with contentless rows for paths whose blob insert never
        ran. That is what `vcs import-history oeisgame --branch main` did
        on 2026-12-23.

        This is the third instance of one mistake, so it forwards rather
        than re-deriving. `scanner.classify_path` is "the single
        classifier" by its own docstring, which already records the second
        instance: commit.py carried a smaller map and fell back to
        `file_types LIMIT 1`, "which is why every `.rs` file in
        templedb-rust is recorded as `api_route`". A private map here
        would be the same bug a third time.

        Unrecognised falls back to the generic text/binary types for the
        reason scan_directory gives: git tracking a path means the user
        has already declared it part of the project, so "I don't
        recognise this" must not become "this isn't part of the project".
        Every path reaching this function came out of `git show`, so that
        authority always holds here — unlike the scanner, this function
        has no skip branch.
        """
        type_name = classify_path(file_path) or (
            GENERIC_BINARY_TYPE if is_binary else GENERIC_TEXT_TYPE)

        row = self.file_repo.query_one(
            "SELECT id FROM file_types WHERE type_name = ?", (type_name,))
        if row:
            return row['id']

        # classify_path returned a name the table does not have, or the
        # generic fallbacks are themselves missing. Raise rather than
        # return None: the caller's INSERT would fail on the NOT NULL
        # anyway, and it would fail without naming the path or the type
        # that could not be resolved.
        raise RuntimeError(
            f"no file_types row for {type_name!r} (path {file_path!r}); "
            f"file_types is incomplete — check migrations applied")
