#!/usr/bin/env python3
"""
Project importer - Unified Python importer for TempleDB

Replaces all Node.js populate_*.cjs scripts with a single,
modular Python implementation.
"""
import sys
from pathlib import Path
from typing import Optional, Dict, List
from dataclasses import dataclass

sys.path.insert(0, str(Path(__file__).parent.parent))
from db_utils import query_one, query_all, execute, executemany, get_connection, transaction

from importer.scanner import FileScanner, ScannedFile
from importer.git_analyzer import GitAnalyzer
from importer.content import ContentStore, FileContent
from importer.sql_analyzer import SqlAnalyzer, SqlObject
from importer.dependency_analyzer import DependencyAnalyzer, Dependency


@dataclass
class ImportStats:
    """Statistics from import operation"""
    total_files_scanned: int = 0
    files_imported: int = 0
    files_skipped: int = 0
    content_stored: int = 0
    versions_created: int = 0
    sql_objects_found: int = 0
    dependencies_found: int = 0
    metadata_entries: int = 0
    ghosts_purged: int = 0


class ProjectImporter:
    """Main project importer - orchestrates file scanning, content storage, and metadata extraction"""

    def __init__(self, project_slug: str, project_root: str, dry_run: bool = False):
        self.project_slug = project_slug
        self.project_root = Path(project_root).resolve()
        self.dry_run = dry_run
        self.stats = ImportStats()

        # Initialize components
        self.scanner = FileScanner(self.project_root)
        self.git_analyzer = GitAnalyzer(self.project_root)
        self.content_store = ContentStore()

        # Get project from database
        self.project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
        if not self.project:
            raise ValueError(f"Project '{project_slug}' not found in database")

        self.project_id = self.project['id']

        # Load file type IDs
        self.file_types = self._load_file_types()

        # Storage for SQL objects (analyzed before metadata population)
        self.sql_objects_by_file = {}

    def _load_file_types(self) -> Dict[str, int]:
        """Load file type IDs from database"""
        file_types = {}
        rows = query_all("SELECT id, type_name FROM file_types")
        for row in rows:
            file_types[row['type_name']] = row['id']
        return file_types

    def import_files(self) -> ImportStats:
        """Scan and import project files"""
        print(f"\n{'='*80}")
        print(f"Importing project: {self.project_slug}")
        print(f"{'='*80}")
        print(f"Project root: {self.project_root}")
        print(f"Dry run: {self.dry_run}\n")

        # Step 1: Scan files
        print("🔍 Scanning files...")
        scanned_files = self.scanner.scan_directory()
        self.stats.total_files_scanned = len(scanned_files)
        print(f"   Found {len(scanned_files)} trackable files")

        # Show file type distribution
        type_dist = self.scanner.get_type_distribution(scanned_files)
        print("\n📊 File type distribution:")
        for file_type, count in type_dist.items():
            print(f"   {file_type}: {count}")

        if self.dry_run:
            print("\n🏃 Dry run - no changes made")
            return self.stats

        # Wrap entire import in transaction for atomicity
        with transaction():
            # Step 2: Import file metadata
            print("\n💾 Importing file metadata...")
            self._import_file_metadata(scanned_files)
            print(f"   Imported {self.stats.files_imported} files")

            # Step 3: Store file contents and create versions
            print("\n📄 Storing file contents...")
            self._store_file_contents()
            print(f"   Stored {self.stats.content_stored} files")
            print(f"   Created {self.stats.versions_created} versions")

            # Step 4: Analyze SQL files
            print("\n🔬 Analyzing SQL files...")
            sql_files = [f for f in scanned_files if f.file_type in ('sql_file', 'sql_migration')]
            self._analyze_sql_files(sql_files)
            print(f"   Found {self.stats.sql_objects_found} SQL objects")

            # Step 5: Analyze dependencies
            print("\n🔗 Analyzing dependencies...")
            self._analyze_dependencies(scanned_files)
            print(f"   Found {self.stats.dependencies_found} dependencies")

            # Step 6: Populate file metadata
            print("\n📋 Populating file metadata...")
            self._populate_file_metadata(scanned_files)
            print(f"   Created {self.stats.metadata_entries} metadata entries")

        # Transaction committed successfully
        print(f"\n{'='*80}")
        print("✅ Import complete!")
        print(f"{'='*80}\n")

        return self.stats

    def _import_file_metadata(self, files: List[ScannedFile]):
        """Import file metadata into project_files table"""
        records = []
        unknown_types: Dict[str, int] = {}

        for file in files:
            # Skip if file type not recognized
            if file.file_type not in self.file_types:
                self.stats.files_skipped += 1
                unknown_types[file.file_type] = \
                    unknown_types.get(file.file_type, 0) + 1
                continue

            # Get git info
            git_info = self.git_analyzer.get_file_info(Path(file.absolute_path))

            records.append((
                self.project_id,
                self.file_types[file.file_type],
                file.relative_path,
                file.file_name,
                file.component_name,
                file.lines_of_code,
                git_info.commit_hash,
                'active'
            ))

        # Batch insert (commit=False because we're in a transaction)
        if records:
            executemany("""
                INSERT OR REPLACE INTO project_files
                (project_id, file_type_id, file_path, file_name, component_name,
                 lines_of_code, last_commit_hash, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, records, commit=False)

            self.stats.files_imported = len(records)

        # A scan that found files and imported none is not an empty import,
        # it is a broken one: `file_types` is the lookup the scanner's
        # vocabulary is resolved through, and when a row is missing every
        # file of that type is dropped. Reporting success here is how an
        # import of 0-of-4 files came to print "Import complete". Raise
        # inside the caller's transaction so nothing partial is committed.
        if files and not records:
            detail = ", ".join(f"{t}({n})" for t, n in sorted(unknown_types.items()))
            raise RuntimeError(
                f"import scanned {len(files)} file(s) and matched none: no "
                f"file_types row for {detail or 'any scanned type'}. "
                f"The table has {len(self.file_types)} type(s). Seed it with "
                f"migrations/138_seed_scanner_file_types.sql (the scanner "
                f"vocabulary) before importing."
            )
        if unknown_types:
            detail = ", ".join(f"{t}({n})" for t, n in sorted(unknown_types.items()))
            print(f"   ⚠ skipped {self.stats.files_skipped} file(s) with no "
                  f"file_types row: {detail}")

    def _store_file_contents(self):
        """Store file contents and create versions"""
        # Get all tracked files for this project
        files = query_all("""
            SELECT id, file_path
            FROM project_files
            WHERE project_id = ?
        """, (self.project_id,))

        # Get author info
        author_info = self.git_analyzer.author_info
        author = author_info['name']

        for file in files:
            file_path = self.project_root / file['file_path']

            if not file_path.exists():
                self.stats.files_skipped += 1
                continue

            # Store content — modern path: BlobMetadata handles inline vs external
            # (external for files > BLOB_INLINE_THRESHOLD, default 10MB, with optional zstd).
            blob_meta = self.content_store.store_content(file_path)
            if not blob_meta:
                # File too large (> BLOB_MAX_SIZE) or unreadable
                self.stats.files_skipped += 1
                continue

            # Check if content changed
            existing = query_one(
                "SELECT content_hash FROM file_contents WHERE file_id = ?",
                (file['id'],)
            )
            if not self.content_store.content_changed(
                existing['content_hash'] if existing else None,
                blob_meta.content_hash
            ):
                continue

            # Insert content_blobs row (dedup by hash). Populates the same columns for both
            # inline (content_text/content_blob) and external (external_path, compression) modes.
            execute("""
                INSERT OR IGNORE INTO content_blobs
                (hash_sha256, content_text, content_blob, content_type, encoding,
                 file_size_bytes, storage_location, external_path, compression, chunk_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                blob_meta.content_hash,
                blob_meta.content_text if blob_meta.storage_location == 'inline' and blob_meta.content_type == 'text' else None,
                blob_meta.content_blob if blob_meta.storage_location == 'inline' and blob_meta.content_type == 'binary' else None,
                blob_meta.content_type,
                blob_meta.encoding,
                blob_meta.file_size,
                blob_meta.storage_location,
                blob_meta.external_path,
                blob_meta.compression,
                blob_meta.chunk_count,
            ), commit=False)

            execute("""
                INSERT OR REPLACE INTO file_contents
                (file_id, content_hash, file_size_bytes, line_count, is_current)
                VALUES (?, ?, ?, ?, 1)
            """, (
                file['id'],
                blob_meta.content_hash,
                blob_meta.file_size,
                blob_meta.line_count
            ), commit=False)

            self.stats.content_stored += 1

            # Note: Versions are now managed by VCS system (vcs_commits + vcs_file_states)
            # Not creating file_versions entries during import - they'll be created on commit

        # Reconcile: _import_file_metadata inserted a project_files row for
        # every scanned file, but this method skips any file that doesn't
        # exist, exceeds BLOB_MAX_SIZE, or is unreadable. Without this pass,
        # those metadata rows linger forever as "ghost records"
        # (project_files.status='active' with no file_contents blob), showing
        # up in listings and confusing every downstream tool. Historically
        # this accumulated 50%+ ghost ratios in some projects (see
        # 2026-08-29 investigation, task #9).
        purged = query_all("""
            SELECT id, file_path FROM project_files
             WHERE project_id = ?
               AND status = 'active'
               AND id NOT IN (SELECT file_id FROM file_contents WHERE is_current = 1)
        """, (self.project_id,))
        if purged:
            execute("""
                UPDATE project_files
                   SET status = 'deleted', updated_at = datetime('now')
                 WHERE project_id = ?
                   AND status = 'active'
                   AND id NOT IN (SELECT file_id FROM file_contents WHERE is_current = 1)
            """, (self.project_id,), commit=False)
            self.stats.ghosts_purged = len(purged)

    def _analyze_sql_files(self, sql_files: List[ScannedFile]):
        """Analyze SQL files and extract database objects (stored for metadata)"""
        # Store SQL objects in memory for use in _populate_file_metadata
        self.sql_objects_by_file = {}

        for sql_file in sql_files:
            file_path = self.project_root / sql_file.relative_path

            if not file_path.exists():
                continue

            try:
                # Analyze SQL file
                sql_objects = SqlAnalyzer.analyze_sql_file(file_path)

                if sql_objects:
                    self.sql_objects_by_file[sql_file.relative_path] = sql_objects
                    self.stats.sql_objects_found += len(sql_objects)

            except Exception as e:
                print(f"   Warning: Failed to analyze {sql_file.relative_path}: {e}")
                continue

    def _analyze_dependencies(self, files: List[ScannedFile]):
        """Analyze file dependencies and populate file_dependencies table"""
        # Get all file IDs for this project for cleanup
        file_ids = query_all("""
            SELECT id FROM project_files WHERE project_id = ?
        """, (self.project_id,))

        if file_ids:
            # Clear existing dependencies for these files
            file_id_list = ','.join(str(f['id']) for f in file_ids)
            execute(f"""
                DELETE FROM file_dependencies
                WHERE parent_file_id IN ({file_id_list})
            """, commit=False)

        # Build file path to ID mapping for faster lookups
        file_map = {}
        all_project_files = query_all("""
            SELECT id, file_path FROM project_files WHERE project_id = ?
        """, (self.project_id,))

        for f in all_project_files:
            file_map[f['file_path']] = f['id']
            # Also add without extension for module lookups
            base = Path(f['file_path']).stem
            if base not in file_map:
                file_map[base] = f['id']

        all_dependencies = []

        # Only analyze Python and JS files (skip SQL for now as it's slow)
        relevant_types = {'python', 'javascript', 'typescript', 'jsx_component', 'tsx_component'}

        for scanned_file in files:
            if scanned_file.file_type not in relevant_types:
                continue

            file_path = self.project_root / scanned_file.relative_path

            if not file_path.exists():
                continue

            # Get file_id from map
            file_id = file_map.get(scanned_file.relative_path)
            if not file_id:
                continue

            # Read content
            try:
                content = file_path.read_text(encoding='utf-8', errors='ignore')
            except Exception:
                continue

            # Analyze dependencies
            dependencies = DependencyAnalyzer.analyze_file(
                file_path,
                content,
                scanned_file.file_type
            )

            for dep in dependencies:
                # Skip external dependencies
                if dep.is_external:
                    continue

                # Try to find target file in project using map
                target_file_id = None

                # Try exact match first
                if dep.imported_module in file_map:
                    target_file_id = file_map[dep.imported_module]
                else:
                    # Try with extensions
                    for ext in ['.py', '.js', '.ts', '.tsx', '.jsx']:
                        potential_path = dep.imported_module + ext
                        if potential_path in file_map:
                            target_file_id = file_map[potential_path]
                            break

                # Only add if we found a target file (internal dependencies)
                if target_file_id:
                    dependency_type = dep.import_type
                    is_hard = 1  # Internal dependencies are hard dependencies
                    usage_context = f"module: {dep.imported_module}"

                    all_dependencies.append((
                        file_id,
                        target_file_id,
                        dependency_type,
                        is_hard,
                        usage_context
                    ))

        # Batch insert dependencies (deduplicate first)
        if all_dependencies:
            # Deduplicate based on (parent, dependency, type)
            seen = set()
            unique_deps = []
            for dep in all_dependencies:
                key = (dep[0], dep[1], dep[2])  # parent_file_id, dependency_file_id, dependency_type
                if key not in seen:
                    seen.add(key)
                    unique_deps.append(dep)

            if unique_deps:
                executemany("""
                    INSERT INTO file_dependencies
                    (parent_file_id, dependency_file_id, dependency_type,
                     is_hard_dependency, usage_context)
                    VALUES (?, ?, ?, ?, ?)
                """, unique_deps, commit=False)

                self.stats.dependencies_found = len(unique_deps)

    def _populate_file_metadata(self, files: List[ScannedFile]):
        """Populate file_metadata table with structured metadata"""
        # Clear existing metadata
        execute("""
            DELETE FROM file_metadata
            WHERE file_id IN (
                SELECT id FROM project_files WHERE project_id = ?
            )
        """, (self.project_id,), commit=False)

        metadata_records = []

        for scanned_file in files:
            # Get file_id
            file_record = query_one("""
                SELECT id FROM project_files
                WHERE project_id = ? AND file_path = ?
            """, (self.project_id, scanned_file.relative_path))

            if not file_record:
                continue

            file_id = file_record['id']

            # Determine metadata type based on file type
            metadata_type = None
            metadata_json = {}

            if scanned_file.file_type in ('sql_file', 'sql_migration'):
                # Get SQL objects from memory (analyzed earlier)
                sql_objects = self.sql_objects_by_file.get(scanned_file.relative_path, [])

                if sql_objects:
                    metadata_type = 'sql_object'
                    metadata_json = {
                        'object_count': len(sql_objects),
                        'object_types': list(set(obj.object_type for obj in sql_objects)),
                        'objects': [
                            {
                                'type': obj.object_type,
                                'name': obj.object_name,
                                'schema': obj.schema_name,
                                'has_rls': obj.has_rls_enabled,
                                'has_foreign_keys': obj.has_foreign_keys
                            }
                            for obj in sql_objects
                        ]
                    }

            elif scanned_file.file_type in ('jsx_component', 'tsx_component'):
                metadata_type = 'js_component'
                metadata_json = {
                    'component_name': scanned_file.component_name,
                    'file_type': scanned_file.file_type
                }

            elif scanned_file.file_type == 'edge_function':
                metadata_type = 'edge_function'
                metadata_json = {
                    'function_name': scanned_file.component_name,
                    'file_path': scanned_file.relative_path
                }

            elif scanned_file.file_type in ('package_json', 'tsconfig', 'config_json', 'config_yaml'):
                metadata_type = 'config'
                metadata_json = {
                    'config_type': scanned_file.file_type,
                    'file_name': scanned_file.file_name
                }

            if metadata_type:
                import json
                metadata_records.append((
                    file_id,
                    metadata_type,
                    scanned_file.component_name or scanned_file.file_name,
                    json.dumps(metadata_json)
                ))

        # Batch insert metadata
        if metadata_records:
            executemany("""
                INSERT INTO file_metadata
                (file_id, metadata_type, object_name, metadata_json)
                VALUES (?, ?, ?, ?)
            """, metadata_records, commit=False)

            self.stats.metadata_entries = len(metadata_records)


def main():
    """CLI entry point for importer"""
    import argparse

    parser = argparse.ArgumentParser(description='Import project into TempleDB')
    parser.add_argument('project_root', help='Project root directory')
    parser.add_argument('project_slug', help='Project slug')
    parser.add_argument('--dry-run', action='store_true', help='Dry run (no changes)')

    args = parser.parse_args()

    try:
        importer = ProjectImporter(args.project_slug, args.project_root, args.dry_run)
        stats = importer.import_files()

        print("\n📈 Import Statistics:")
        print(f"   Total files scanned: {stats.total_files_scanned}")
        print(f"   Files imported: {stats.files_imported}")
        print(f"   Files skipped: {stats.files_skipped}")
        if stats.ghosts_purged:
            print(f"   Ghost records purged: {stats.ghosts_purged}")
        print(f"   Content stored: {stats.content_stored}")
        print(f"   Versions created: {stats.versions_created}")
        print(f"   SQL objects found: {stats.sql_objects_found}")
        print(f"   Dependencies found: {stats.dependencies_found}")
        print(f"   Metadata entries: {stats.metadata_entries}")

    except Exception as e:
        print(f"\n❌ Error: {e}", file=sys.stderr)
        sys.exit(1)


class WorkingStateDetector:
    """Detects file changes for VCS working state"""

    def __init__(self, project_slug: str, project_root: str):
        self.project_slug = project_slug
        self.project_root = Path(project_root).resolve()

        # Get project from database
        self.project = query_one("SELECT id FROM projects WHERE slug = ?", (project_slug,))
        if not self.project:
            raise ValueError(f"Project '{project_slug}' not found in database")

        self.project_id = self.project['id']

    def _get_file_type_id(self, file_path: str) -> Optional[int]:
        """Get file type ID for a file path"""
        extension = Path(file_path).suffix.lstrip('.')

        extension_map = {
            'py': 'python',
            'js': 'javascript',
            'ts': 'typescript',
            'sql': 'sql',
            'md': 'markdown',
            'txt': 'text',
            'json': 'json',
            'yaml': 'yaml',
            'yml': 'yaml',
        }

        type_name = extension_map.get(extension, 'unknown')

        file_type = query_one("SELECT id FROM file_types WHERE type_name = ?", (type_name,))
        return file_type['id'] if file_type else None

    def _ensure_content_blob(self, file_content) -> None:
        """Insert content into content_blobs if not already present (content-addressable)."""
        if file_content.content_type == 'text':
            execute("""
                INSERT OR IGNORE INTO content_blobs
                (hash_sha256, content_text, content_blob, content_type, encoding, file_size_bytes)
                VALUES (?, ?, NULL, ?, ?, ?)
            """, (
                file_content.hash_sha256,
                file_content.content_text,
                file_content.content_type,
                file_content.encoding,
                file_content.file_size,
            ), commit=False)
        else:
            execute("""
                INSERT OR IGNORE INTO content_blobs
                (hash_sha256, content_text, content_blob, content_type, encoding, file_size_bytes)
                VALUES (?, NULL, ?, ?, NULL, ?)
            """, (
                file_content.hash_sha256,
                getattr(file_content, 'content_blob', None),
                file_content.content_type,
                file_content.file_size,
            ), commit=False)

    def _stale_disk_content(self, file_id: int, disk_hash: str):
        """The DB's current content for this file when it is strictly
        NEWER than what the checkout holds; otherwise None.

        The guard VCSService._refresh_ws_row_from_disk has, applied to
        the path that actually runs first. That one protects `vcs add`,
        but `vcs status --refresh` reaches working state through this
        rescan instead, with no age test at all — so merely asking for
        status against a left-behind tree wrote its older content into
        every row. Measured 2026-10-03 on templedb: one `--refresh`
        produced 21 'modified' rows and all 21 content hashes were blobs
        the DB had recorded and moved past, the oldest from 09-21. A
        commit from that state would have reverted every one of them.

        Blob age, not mtime, for the reason the other guard gives:
        content_blobs is content-addressed and append-only, so a row's
        created_at is when this database FIRST saw those bytes. New work
        is absent from the table (or inserted moments ago by
        _ensure_content_blob) and reads as newer; a stale tree holds
        content the DB stored and superseded, and reads as older. A
        materialise writes stale content with a fresh mtime, so mtime
        would miss exactly this case.

        Compares against file_contents.is_current — the DB's content now
        — rather than the last commit. The hazard is losing the newest
        content, and a `file set` that has not been committed yet is
        precisely the content most worth not losing.
        """
        row = query_one("""
            SELECT fc.content_hash AS db_hash,
                   cb.created_at    AS db_at,
                   (SELECT created_at FROM content_blobs
                     WHERE hash_sha256 = ?) AS disk_at
              FROM file_contents fc
              JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
             WHERE fc.file_id = ? AND fc.is_current = 1
        """, (disk_hash, file_id))
        if not row or row['db_hash'] == disk_hash:
            return None
        # Unknown on either side is no evidence of staleness, and a tie
        # is not evidence either. Both proceed, so an ordinary editor
        # write is still picked up — the behaviour this scan exists for.
        if not row['disk_at'] or not row['db_at']:
            return None
        if row['disk_at'] >= row['db_at']:
            return None
        return row

    def detect_changes(self) -> Dict[str, int]:
        """Detect file changes and update vcs_working_state table"""
        print(f"\n🔍 Detecting changes in {self.project_slug}...")

        # Get default branch
        branch = query_one("""
            SELECT id FROM vcs_branches
            WHERE project_id = ? AND is_default = 1
        """, (self.project_id,))

        if not branch:
            print("   Error: No default branch found")
            return {}

        branch_id = branch['id']

        # Scan current files
        scanner = FileScanner(self.project_root)
        current_files = scanner.scan_directory()

        # Get all tracked files from database.
        #
        # `status` comes along because deletion detection below must
        # ignore rows that are ALREADY recorded as deleted. Without that,
        # every past deletion is rediscovered on every scan: `vcs status
        # --refresh` reported "Deleted: 28" for templedb and 268 for bza,
        # counted in the header and — because the listing renders only
        # the staged/modified sets — never shown, so there was nothing to
        # act on and no way to make the number go down.
        #
        # The map itself stays complete, deleted rows included.
        # project_files has UNIQUE(project_id, file_path), so a path
        # whose row exists but is filtered out of the lookup would take
        # the "new file" branch below and fail the INSERT on the
        # constraint. Re-creating a deleted file has to find the old row.
        tracked_files = query_all("""
            SELECT id, file_path, status FROM project_files
            WHERE project_id = ?
        """, (self.project_id,))

        # Create lookup maps
        tracked_by_path = {f['file_path']: f['id'] for f in tracked_files}
        tracked_status = {f['file_path']: f['status'] for f in tracked_files}
        current_by_path = {f.relative_path: f for f in current_files}

        changes = {
            'added': 0,
            'modified': 0,
            'deleted': 0,
            'unmodified': 0,
            # Files whose checkout copy lost to the DB's newer content.
            # Reported separately because it is not a change the user
            # made — it is a measurement of the tree they are scanning.
            'stale': 0,
            # Tombstoned paths still on disk holding the very content
            # the deletion removed. Not a change and not a return — a
            # tree older than the deletion. Counted so a scan that
            # leaves them alone still says it saw them, since the old
            # behaviour (resurrect silently) left no trace either.
            'debris': 0,
        }
        stale_paths = []
        debris_paths = []

        # Snapshot currently-staged rows before the disk re-scan clobbers them.
        # A staged row represents user intent to commit that exact content_hash
        # (e.g. one written by `templedb file set` + auto-stage). Refresh must
        # not replace it with a fresh disk-scan hash, or `vcs commit` will
        # silently commit stale on-disk content instead of the intended DB blob.
        staged_before = query_all("""
            SELECT file_id, content_hash, state, staged_by_session_id
            FROM vcs_working_state
            WHERE project_id = ? AND branch_id = ?
              AND staged_by_session_id IS NOT NULL
        """, (self.project_id, branch_id))
        staged_map = {row['file_id']: row for row in staged_before}

        # Clear existing working state
        execute("""
            DELETE FROM vcs_working_state
            WHERE project_id = ? AND branch_id = ?
        """, (self.project_id, branch_id), commit=False)

        records = []

        # Check for added and modified files
        for rel_path, scanned_file in current_by_path.items():
            if rel_path not in tracked_by_path:
                # New file - create project_files entry first

                # Read file content
                file_path = self.project_root / rel_path
                file_content = ContentStore.read_file_content(file_path)

                if not file_content:
                    # Try store_content for larger files (read_file_content
                    # skips files above BLOB_INLINE_THRESHOLD)
                    store = ContentStore()
                    blob_meta = store.store_content(file_path)
                    if blob_meta:
                        # Create a FileContent-like object from BlobMetadata
                        file_content = type('FC', (), {
                            'hash_sha256': blob_meta.content_hash,
                            'content_type': blob_meta.content_type,
                            'content_text': blob_meta.content_text,
                            'content_blob': blob_meta.content_blob,
                            'encoding': blob_meta.encoding,
                            'file_size': blob_meta.file_size,
                            'line_count': blob_meta.line_count,
                        })()
                    else:
                        continue

                # Use the file_type already detected by the scanner (full mapping)
                file_type_name = scanned_file.file_type
                file_type_row = query_one(
                    "SELECT id FROM file_types WHERE type_name = ?", (file_type_name,)
                )
                if not file_type_row:
                    continue
                file_type_id = file_type_row['id']

                # Extract file name
                file_name = Path(rel_path).name

                # Create project_files entry
                execute("""
                    INSERT INTO project_files (project_id, file_type_id, file_path, file_name)
                    VALUES (?, ?, ?, ?)
                """, (self.project_id, file_type_id, rel_path, file_name), commit=False)

                # Get the new file_id
                new_file = query_one("""
                    SELECT id FROM project_files
                    WHERE project_id = ? AND file_path = ?
                """, (self.project_id, rel_path))

                if new_file:
                    file_id = new_file['id']
                    tracked_by_path[rel_path] = file_id
                    state = 'added'
                    changes['added'] += 1

                    # Ensure content_blobs entry exists (required by file_contents FK)
                    self._ensure_content_blob(file_content)

                    # Preserve pre-existing staged intent for this file (rare
                    # for a fresh 'added' path, but harmless if not present).
                    preserved = staged_map.get(file_id)
                    records.append((
                        self.project_id,
                        branch_id,
                        file_id,
                        preserved['state'] if preserved else state,
                        preserved['content_hash'] if preserved else file_content.hash_sha256,
                        preserved['staged_by_session_id'] if preserved else None,
                    ))
            else:
                # Check if modified
                file_id = tracked_by_path[rel_path]

                # The path is on disk and its row is tombstoned, so the
                # file MAY have come back — but presence alone does not
                # say that, and this used to reactivate on presence
                # alone. Decided below instead, once the disk hash is
                # known: reactivating is right for a file someone
                # rewrote, and wrong for the pre-deletion copy still
                # sitting in a tree that was cut before the deletion.
                # Deferred rather than deleted because the original
                # reasoning holds for the first case — leaving the
                # status alone would strand a file that exists, has
                # detectable content, and is invisible to everything
                # filtering on status='active': `file ls`, checkout, and
                # the checkout_matches_db invariant among them.
                was_tombstoned = (
                    tracked_status.get(rel_path) not in (None, 'active'))

                # Get last *committed* content hash (not just stored/imported content)
                # file_contents is updated by project sync, so comparing against it
                # always shows "unmodified". We need the last VCS commit hash.
                # The CLI commit stores per-file state in vcs_file_states.
                last_committed = query_one("""
                    SELECT vfs.content_hash
                    FROM vcs_file_states vfs
                    JOIN vcs_commits vc ON vc.id = vfs.commit_id
                    WHERE vfs.file_id = ? AND vfs.change_type != 'deleted'
                    ORDER BY vc.commit_timestamp DESC, vfs.commit_id DESC
                    LIMIT 1
                """, (file_id,))

                # Read current content hash
                file_path = self.project_root / rel_path
                file_content = ContentStore.read_file_content(file_path)

                if not file_content:
                    # Try store_content for larger files
                    store = ContentStore()
                    blob_meta = store.store_content(file_path)
                    if blob_meta:
                        file_content = type('FC', (), {
                            'hash_sha256': blob_meta.content_hash,
                            'content_type': blob_meta.content_type,
                            'content_text': blob_meta.content_text,
                            'content_blob': blob_meta.content_blob,
                            'encoding': blob_meta.encoding,
                            'file_size': blob_meta.file_size,
                            'line_count': blob_meta.line_count,
                        })()
                    else:
                        continue

                # Now the tombstone decision, with the hash in hand.
                #
                # Equal to the content as of the last non-deleted commit
                # means nothing was written since the deletion: this is
                # the copy the deletion was ABOUT, still on disk because
                # the tree predates it. Reactivating that resurrects a
                # file the user deliberately removed — and resurrects it
                # broken, because the branch below classifies it
                # 'unmodified' and an unmodified file writes no
                # file_contents row, while _commit_deleted_file hard-
                # deleted the ones it had. The result is status='active'
                # with no current content: the materializer omits the
                # path (it INNER JOINs file_contents) while commit's
                # scanner finds it missing from disk and reads it as a
                # deletion.
                #
                # That produced all 10 such rows in this database,
                # across templedb and woofs_projects, in one scan window
                # on 2026-10-12. templedb's src/cli/commands/workitem.py
                # was dropped by 43b437da on 10-10 and came back two
                # days later from a tree cut 09-04; it then read as
                # untracked work in four stale edit trees, which is what
                # kept checkout-gc from retiring any of them.
                #
                # Differing hash is the case the original reasoning is
                # right about — someone rewrote the file — and that path
                # must also restore the file_contents row, or
                # reactivation only puts back one of the two things that
                # make the row real.
                if was_tombstoned:
                    # An 'archived' path (history-only, see git_history.py)
                    # is a live file unless its history ends in a deletion.
                    from repositories.checkout_repository import (
                        CheckoutRepository)
                    unchanged_since_deletion = bool(
                        last_committed
                        and last_committed['content_hash']
                        == file_content.hash_sha256
                        and (tracked_status.get(rel_path) == 'deleted'
                             or CheckoutRepository().deleted_in_history(
                                 file_id, self.project_root, rel_path)))
                    if unchanged_since_deletion:
                        changes['debris'] += 1
                        debris_paths.append(rel_path)
                        continue
                    self._ensure_content_blob(file_content)
                    execute("""
                        UPDATE project_files
                           SET status = 'active', updated_at = datetime('now')
                         WHERE id = ?
                    """, (file_id,), commit=False)
                    # file_size_bytes and line_count are NOT NULL, and this
                    # statement used to omit both -- so the reactivation it
                    # exists to perform aborted the whole scan with
                    # "NOT NULL constraint failed: file_contents.file_size_bytes".
                    # Not a rare path: any tombstoned file that reappears on disk
                    # with content differing from the deletion reaches it, which
                    # is what recovering bza's 25 edge-function sources did to
                    # three paths on 2026-10-15. `vcs status --refresh` could not
                    # scan that workspace at all, while `vcs commit` went through
                    # its own write and worked -- so the repair this branch was
                    # added for had never once run successfully.
                    #
                    # Same column list as the importer's own insert above; the
                    # blob was just written by _ensure_content_blob, which reads
                    # the identical two fields off file_content.
                    execute("""
                        INSERT INTO file_contents
                            (file_id, content_hash, file_size_bytes, line_count, is_current)
                        VALUES (?, ?, ?, ?, 1)
                    """, (
                        file_id,
                        file_content.hash_sha256,
                        file_content.file_size,
                        file_content.line_count,
                    ), commit=False)
                    tracked_status[rel_path] = 'active'

                if last_committed and last_committed['content_hash'] == file_content.hash_sha256:
                    state = 'unmodified'
                    changes['unmodified'] += 1
                elif not last_committed:
                    # File is tracked in project_files but never committed — treat as added
                    state = 'added'
                    changes['added'] += 1
                    self._ensure_content_blob(file_content)
                else:
                    state = 'modified'
                    changes['modified'] += 1
                    self._ensure_content_blob(file_content)

                # Refuse to go backwards. The blob must be in
                # content_blobs before asking its age, which
                # _ensure_content_blob above guarantees: genuinely new
                # content lands with created_at = now and passes.
                record_hash = file_content.hash_sha256
                if state == 'modified':
                    stale = self._stale_disk_content(file_id, record_hash)
                    if stale:
                        # Keep the DB's newer content, exactly as the
                        # `vcs add` guard does. Recording the disk hash
                        # here is what arms the revert, and this scan is
                        # reached by a read-only-looking command, so the
                        # damage is done before anyone decides anything.
                        record_hash = stale['db_hash']
                        changes['stale'] += 1
                        stale_paths.append(
                            (rel_path, stale['disk_at'], stale['db_at']))
                        # The state has to follow the hash the row now
                        # holds, or it says 'modified' about content
                        # equal to HEAD and `vcs status` lists a file
                        # with an empty diff — the shape A9FF49B7 fixed
                        # in checkout-diff. Still 'modified' when the DB
                        # has uncommitted newer content, which is the
                        # `file set` case and genuinely is a change.
                        changes['modified'] -= 1
                        if (last_committed and last_committed['content_hash']
                                == record_hash):
                            state = 'unmodified'
                            changes['unmodified'] += 1
                        else:
                            changes['modified'] += 1

                # If the user already staged this file with a specific
                # content_hash (typically via `templedb file set`), keep
                # that hash and the session attribution. Otherwise emit
                # the fresh disk-scan state.
                preserved = staged_map.get(file_id)
                records.append((
                    self.project_id,
                    branch_id,
                    file_id,
                    preserved['state'] if preserved else state,
                    preserved['content_hash'] if preserved else record_hash,
                    preserved['staged_by_session_id'] if preserved else None,
                ))

        # Check for deleted files
        for file_path, file_id in tracked_by_path.items():
            if file_path not in current_by_path:
                # Already recorded as deleted — not news. Reporting it
                # again every scan is what produced a deletion count that
                # never dropped and listed nothing.
                if tracked_status.get(file_path) != 'active':
                    continue
                state = 'deleted'
                changes['deleted'] += 1

                # Preserve staged intent (e.g. an explicit `vcs add` on a
                # deleted path).
                preserved = staged_map.get(file_id)
                if preserved:
                    records.append((
                        self.project_id,
                        branch_id,
                        file_id,
                        preserved['state'],
                        preserved['content_hash'],
                        preserved['staged_by_session_id'],
                    ))
                    continue

                records.append((
                    self.project_id,
                    branch_id,
                    file_id,
                    state,
                    None,  # No hash for deleted files
                    None,  # staged_by_session_id
                ))

        # Insert working state
        if records:
            executemany("""
                INSERT INTO vcs_working_state
                (project_id, branch_id, file_id, state, content_hash,
                 staged_by_session_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, records, commit=True)

        print(f"   Added: {changes['added']}")
        print(f"   Modified: {changes['modified']}")
        print(f"   Deleted: {changes['deleted']}")
        print(f"   Unmodified: {changes['unmodified']}")
        if changes['stale']:
            # Loud, and above the per-file list, because the number is
            # about the tree rather than about the user's work: a scan
            # that silently normalised these would hide the fact that
            # the whole workspace is behind.
            print(f"   Stale in checkout: {changes['stale']} "
                  f"(kept the DB's newer content)")
            for rel_path, disk_at, db_at in stale_paths[:5]:
                print(f"      {rel_path}: checkout copy from {disk_at}, "
                      f"DB has {db_at}")
            if len(stale_paths) > 5:
                print(f"      ... and {len(stale_paths) - 5} more")
            print(f"   This checkout is behind the DB. `templedb edit "
                  f"{self.project_slug}` makes a current workspace; to "
                  f"revert deliberately, commit from the named tree.")
        if changes['debris']:
            print(f"   Deleted but still on disk: {changes['debris']} "
                  f"(left tombstoned)")
            for rel_path in debris_paths[:5]:
                print(f"      {rel_path}")
            if len(debris_paths) > 5:
                print(f"      ... and {len(debris_paths) - 5} more")
            print(f"   These hold the content their deletion removed, so "
                  f"this tree predates it. Reactivating them is how a "
                  f"path-only row is made; `doctor entities "
                  f"--check active_files_have_current_content` reports any "
                  f"that already exist.")

        return changes


if __name__ == '__main__':
    main()
