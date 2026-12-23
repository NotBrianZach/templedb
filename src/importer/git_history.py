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

from logger import get_logger
from repositories import VCSRepository, FileRepository, ProjectRepository
from importer.content import ContentStore, FileContent
from importer.scanner import (
    classify_path, GENERIC_TEXT_TYPE, GENERIC_BINARY_TYPE)

logger = get_logger(__name__)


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
    files_changed: List[str]


@dataclass
class GitRef:
    """Represents a git ref (branch or tag)"""
    name: str
    ref_type: str  # 'branch' or 'tag'
    commit_hash: str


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
        self.content_store = ContentStore()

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

        # Per-file outcomes, accumulated by _import_commit. Instance state
        # rather than a return value because _import_commit already returns
        # nothing to three callers' worth of existing code, and a per-file
        # failure must not look like a per-commit one: `errors` counts
        # commits that died outright, and conflating the two is what let a
        # run drop most of a project and still print a zero error count.
        self._files_versioned = 0
        self._file_failures: List[Tuple[str, str, str]] = []

        try:
            # Get all refs (branches and tags)
            refs = self._get_all_refs()
            logger.info(f"Found {len(refs)} refs")

            # Filter to specific branch if requested
            if branch:
                refs = [r for r in refs if r.name == branch or r.name == f'refs/heads/{branch}']
                if not refs:
                    raise ValueError(f"Branch not found: {branch}")

            # Get all commits reachable from refs
            all_commits = self._get_all_commits(refs)
            logger.info(f"Found {len(all_commits)} commits")

            # Import commits in topological order (parents before children)
            sorted_commits = self._topological_sort(all_commits)

            with self.vcs_repo.transaction():
                # Import commits
                for commit in sorted_commits:
                    try:
                        self._import_commit(commit)
                        stats['commits_imported'] += 1

                        if stats['commits_imported'] % 10 == 0:
                            logger.info(f"Imported {stats['commits_imported']}/{len(sorted_commits)} commits")

                    except Exception as e:
                        logger.error(f"Failed to import commit {commit.hash}: {e}")
                        stats['errors'] += 1

                # Import branches and tags
                for ref in refs:
                    try:
                        if ref.ref_type == 'branch':
                            self._import_branch(ref)
                            stats['branches_imported'] += 1
                        else:
                            self._import_tag(ref)
                            stats['tags_imported'] += 1

                    except Exception as e:
                        logger.error(f"Failed to import ref {ref.name}: {e}")
                        stats['errors'] += 1

            stats['files_versioned'] = self._files_versioned
            stats['files_failed'] = len(self._file_failures)

            logger.info("Git history import complete")
            logger.info(f"  Commits: {stats['commits_imported']}")
            logger.info(f"  Branches: {stats['branches_imported']}")
            logger.info(f"  Tags: {stats['tags_imported']}")
            logger.info(f"  Files versioned: {stats['files_versioned']}")
            if stats['errors'] > 0:
                logger.warning(f"  Errors: {stats['errors']}")

            # Name the dropped paths rather than only counting them. A
            # count alone sends the reader back through the log to find
            # out what is missing, and the log line for each is a warning
            # among thousands of info lines.
            if stats['files_failed']:
                logger.error(
                    f"  Files FAILED: {stats['files_failed']} — these paths "
                    f"are absent or contentless in the database")
                shown = self._file_failures[:20]
                for commit_hash, file_path, message in shown:
                    logger.error(
                        f"    {file_path} at {commit_hash[:8]}: {message}")
                if len(self._file_failures) > len(shown):
                    logger.error(
                        f"    ... and {len(self._file_failures) - len(shown)} "
                        f"more")

            return stats

        except Exception as e:
            logger.error(f"Git history import failed: {e}", exc_info=True)
            raise

    def _get_all_refs(self) -> List[GitRef]:
        """Get all branches and tags from git repository"""
        refs = []

        try:
            # Get branches
            output = subprocess.check_output(
                ['git', 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/'],
                cwd=self.git_repo_path,
                text=True
            ).strip()

            for line in output.split('\n'):
                if not line:
                    continue

                parts = line.split()
                if len(parts) >= 2:
                    ref_name = parts[0]
                    commit_hash = parts[1]

                    refs.append(GitRef(
                        name=ref_name,
                        ref_type='branch',
                        commit_hash=commit_hash
                    ))

            # Get tags
            output = subprocess.check_output(
                ['git', 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/tags/'],
                cwd=self.git_repo_path,
                text=True
            ).strip()

            for line in output.split('\n'):
                if not line:
                    continue

                parts = line.split()
                if len(parts) >= 2:
                    ref_name = parts[0]
                    commit_hash = parts[1]

                    refs.append(GitRef(
                        name=ref_name,
                        ref_type='tag',
                        commit_hash=commit_hash
                    ))

        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to get git refs: {e}")

        return refs

    def _get_all_commits(self, refs: List[GitRef]) -> List[GitCommit]:
        """Get all commits reachable from given refs"""
        commits_by_hash = {}

        try:
            # Get commit list with metadata
            # Format: hash|author|author_email|committer|committer_email|timestamp|subject|parents
            format_str = '%H|%an|%ae|%cn|%ce|%ai|%s|%P'

            ref_commits = [ref.commit_hash for ref in refs]

            output = subprocess.check_output(
                ['git', 'log', '--all', f'--format={format_str}'],
                cwd=self.git_repo_path,
                text=True
            ).strip()

            for line in output.split('\n'):
                if not line:
                    continue

                parts = line.split('|')
                if len(parts) < 7:
                    continue

                commit_hash = parts[0]
                author = parts[1]
                author_email = parts[2]
                committer = parts[3]
                committer_email = parts[4]
                timestamp = parts[5]
                subject = parts[6]
                parents = parts[7].split() if len(parts) > 7 else []

                # Get full commit message
                message = self._get_commit_message(commit_hash)

                # Get files changed in this commit
                files_changed = self._get_commit_files(commit_hash)

                commits_by_hash[commit_hash] = GitCommit(
                    hash=commit_hash,
                    author=author,
                    author_email=author_email,
                    committer=committer,
                    committer_email=committer_email,
                    timestamp=timestamp,
                    message=message,
                    parent_hashes=parents,
                    files_changed=files_changed
                )

        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to get git commits: {e}")

        return list(commits_by_hash.values())

    def _get_commit_message(self, commit_hash: str) -> str:
        """Get full commit message"""
        try:
            output = subprocess.check_output(
                ['git', 'log', '-1', '--format=%B', commit_hash],
                cwd=self.git_repo_path,
                text=True
            ).strip()
            return output
        except Exception:
            return ""

    def _get_commit_files(self, commit_hash: str) -> List[str]:
        """Get list of files changed in commit"""
        try:
            output = subprocess.check_output(
                # `--root` is required, not cosmetic. Without it
                # diff-tree emits NOTHING for a root commit, because
                # there is no parent to diff against — so the initial
                # commit of every repository imported zero file
                # versions, which for most projects is where the bulk
                # of the tree first appears. Measured on a two-commit
                # fixture: the root commit holds 14 files and
                # diff-tree reported 0; with --root it reports 14, and
                # non-root commits are byte-identical either way.
                ['git', 'diff-tree', '--no-commit-id', '--name-only', '-r',
                 '--root', commit_hash],
                cwd=self.git_repo_path,
                text=True
            ).strip()

            return [f for f in output.split('\n') if f]

        except Exception:
            return []

    def _topological_sort(self, commits: List[GitCommit]) -> List[GitCommit]:
        """Sort commits in topological order (parents before children)"""
        commits_by_hash = {c.hash: c for c in commits}

        visited = set()
        result = []

        def visit(commit_hash: str):
            if commit_hash in visited:
                return
            if commit_hash not in commits_by_hash:
                return  # Parent not in our set

            commit = commits_by_hash[commit_hash]

            # Visit parents first
            for parent_hash in commit.parent_hashes:
                visit(parent_hash)

            visited.add(commit_hash)
            result.append(commit)

        # Visit all commits
        for commit in commits:
            visit(commit.hash)

        return result

    def _import_commit(self, commit: GitCommit):
        """Import a single commit into database"""

        # Check if commit already exists
        existing = self.vcs_repo.get_commit_by_hash(self.project_id, commit.hash)
        if existing:
            logger.debug(f"Commit {commit.hash[:8]} already imported")
            return

        # Get or create branch (assume main for now, will be updated by ref import)
        branch_id = self.vcs_repo.get_or_create_branch(self.project_id, 'main')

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

        # Import file versions at this commit.
        #
        # A failure here is per-FILE and must be counted as such. This
        # handler used to log a warning and nothing else: `stats['errors']`
        # is incremented only by the per-commit handler in
        # import_full_history, so a run that lost every file in a commit
        # still counted that commit as imported and finished with
        # "Errors: 0". `vcs import-history oeisgame` printed exactly that
        # on 2026-12-23 while dropping ~20 paths, which is why the damage
        # was found by reading the database rather than by the tool.
        for file_path in commit.files_changed:
            try:
                self._import_file_version(commit_id, commit.hash, file_path)
                self._files_versioned += 1
            except Exception as e:
                self._file_failures.append(
                    (commit.hash, file_path, str(e)))
                logger.warning(
                    f"Could not import {file_path} at {commit.hash[:8]}: {e}")

    def _import_file_version(self, commit_id: int, commit_hash: str, file_path: str):
        """Import a file version at a specific commit"""

        # Get file content at this commit
        try:
            content = subprocess.check_output(
                ['git', 'show', f'{commit_hash}:{file_path}'],
                cwd=self.git_repo_path
            )

            # Try to decode as text
            try:
                content_text = content.decode('utf-8')
                file_content = FileContent(
                    content_text=content_text,
                    content_blob=None,
                    content_type='text',
                    encoding='utf-8',
                    file_size=len(content),
                    line_count=content_text.count('\n') + 1 if content_text else 0,
                    hash_sha256=hashlib.sha256(content).hexdigest()
                )
            except UnicodeDecodeError:
                # Binary file
                file_content = FileContent(
                    content_text=None,
                    content_blob=content,
                    content_type='binary',
                    encoding=None,
                    file_size=len(content),
                    line_count=0,
                    hash_sha256=hashlib.sha256(content).hexdigest()
                )

            # Get or create file record
            file_record = self.file_repo.get_by_path(self.project_id, file_path)

            if not file_record:
                # Create file record
                file_name = Path(file_path).name
                component_name = Path(file_path).stem
                file_type_id = self._get_file_type_id(
                    file_path, is_binary=file_content.content_type == 'binary')

                file_id = self.file_repo.execute("""
                    INSERT INTO project_files
                    (project_id, file_path, file_name, file_type_id, component_name)
                    VALUES (?, ?, ?, ?, ?)
                """, (self.project_id, file_path, file_name, file_type_id, component_name), commit=False)
            else:
                # `get_file_by_path` projects `pf.id`, not `pf.id AS
                # file_id`, so this raised KeyError('file_id') for every
                # path that ALREADY had a row — i.e. every file in a
                # project that was imported before its history was. The
                # per-file handler then logged it as a warning and the run
                # still reported success.
                file_id = file_record['id']

            # Store content blob (deduplication via INSERT OR IGNORE)
            if file_content.content_type == 'text':
                self.file_repo.execute("""
                    INSERT OR IGNORE INTO content_blobs
                    (hash_sha256, content_text, content_blob, content_type, encoding, file_size_bytes)
                    VALUES (?, ?, NULL, ?, ?, ?)
                """, (
                    file_content.hash_sha256,
                    file_content.content_text,
                    file_content.content_type,
                    file_content.encoding,
                    file_content.file_size
                ), commit=False)
            else:
                self.file_repo.execute("""
                    INSERT OR IGNORE INTO content_blobs
                    (hash_sha256, content_text, content_blob, content_type, encoding, file_size_bytes)
                    VALUES (?, NULL, ?, ?, ?, ?)
                """, (
                    file_content.hash_sha256,
                    file_content.content_blob,
                    file_content.content_type,
                    file_content.encoding,
                    file_content.file_size
                ), commit=False)

            # Record in commit_files with proper change type
            change_type = 'added' if not file_record else 'modified'
            self.vcs_repo.record_file_change(
                commit_id=commit_id,
                file_id=file_id,
                change_type=change_type,
                old_hash=None,
                new_hash=file_content.hash_sha256,
                new_path=file_path
            )

        except subprocess.CalledProcessError:
            # File was deleted at this commit
            file_record = self.file_repo.get_by_path(self.project_id, file_path)
            if file_record:
                # Same wrong key as the create path above; here it meant a
                # deletion never got recorded, which is half of why
                # long-dead paths came back as active rows.
                file_id = file_record['id']
                self.vcs_repo.record_file_change(
                    commit_id=commit_id,
                    file_id=file_id,
                    change_type='deleted',
                    old_hash=None,
                    new_hash=None,
                    old_path=file_path
                )

    def _import_branch(self, ref: GitRef):
        """Import a branch reference"""
        branch_name = ref.name.replace('refs/heads/', '')

        # Get or create branch
        branch_id = self.vcs_repo.get_or_create_branch(self.project_id, branch_name)

        # Update branch to point to correct commit
        commit = self.vcs_repo.get_commit_by_hash(self.project_id, ref.commit_hash)

        if commit:
            # HEAD update uses CAS for consistency with the Phase C
            # publish_session_head + cli/commands/vcs.py:517 patterns.
            # Import is normally single-writer per project (concurrent
            # imports would be user error), so on a lost race we log
            # and force the imported value anyway -- git import is
            # authoritative for its ref.
            prev = self.vcs_repo.query_one(
                "SELECT head_commit_id FROM vcs_branches WHERE id = ?",
                (branch_id,),
            )
            prev_head = prev['head_commit_id'] if prev else None
            from db_utils import get_connection
            cur = get_connection().execute(
                "UPDATE vcs_branches SET head_commit_id = ? "
                "WHERE id = ? AND head_commit_id IS ?",
                (commit['id'], branch_id, prev_head),
            )
            if cur.rowcount == 0:
                logger.warning(
                    f"vcs_branches.head_commit_id for branch {branch_id} "
                    f"advanced concurrently during import; forcing to "
                    f"imported ref {commit['commit_hash'][:8]}"
                )
                self.vcs_repo.execute(
                    "UPDATE vcs_branches SET head_commit_id = ? WHERE id = ?",
                    (commit['id'], branch_id),
                    commit=False,
                )

    def _import_tag(self, ref: GitRef):
        """Import a tag reference"""
        tag_name = ref.name.replace('refs/tags/', '')

        # Get commit
        commit = self.vcs_repo.get_commit_by_hash(self.project_id, ref.commit_hash)

        if commit:
            # Store tag (assuming vcs_tags table exists)
            self.vcs_repo.execute("""
                INSERT OR REPLACE INTO vcs_tags
                (project_id, tag_name, commit_id)
                VALUES (?, ?, ?)
            """, (self.project_id, tag_name, commit['id']), commit=False)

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
