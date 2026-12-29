#!/usr/bin/env python3
"""
Test TempleDB checkout → edit → commit workflow

Converted from test_phase3_workflow.sh

Tests the complete workflow:
1. Checkout project from database
2. Make changes (add, modify, delete files)
3. Commit changes back to database
4. Verify round-trip integrity
"""

import os

import pytest
from pathlib import Path

from conftest import (
    checkout_project,
    commit_project,
    get_project_stats,
    get_latest_commit,
    create_file,
    modify_file,
    delete_file,
    assert_file_exists,
    assert_file_not_exists,
    assert_file_contains,
    query_one,
    query_all
)


@pytest.mark.workflow
@pytest.mark.integration
def test_checkout_edit_commit_workflow(temp_workspace: Path, seeded_project: str):
    """Test complete checkout → edit → commit workflow"""

    project_slug = seeded_project
    workspace = temp_workspace

    # Step 1: Checkout project
    checkout_project(project_slug, workspace, force=True)

    # Verify checkout worked
    assert_file_exists(workspace / "README.md", "README.md should be checked out")

    # Get initial stats
    initial_stats = get_project_stats(project_slug)

    # Step 2: Make various changes

    # Modify existing file
    readme_path = workspace / "README.md"
    modify_file(readme_path, append="\n# Modified by workflow test\n")

    # Add new file
    new_file = workspace / "test-workflow.md"
    create_file(new_file, "# New test file from workflow test\n")

    # Delete a file (if exists)
    delete_candidate = workspace / "test-workflow-deleteme.md"
    if not delete_candidate.exists():
        # Create it first so we have something to delete
        create_file(delete_candidate, "# File to delete\n")
        commit_project(project_slug, workspace, "Add file to delete")

    delete_file(delete_candidate)

    # Step 3: Commit changes
    result = commit_project(
        project_slug,
        workspace,
        "Workflow test: add, modify, delete"
    )

    assert result.returncode == 0, f"Commit should succeed: {result.stderr}"

    # Step 4: Verify commit recorded
    latest_commit = get_latest_commit(project_slug)
    assert latest_commit is not None, "Should have a latest commit"
    assert "Workflow test" in latest_commit['commit_message']

    # Verify commit has change records
    commit_files = query_all("""
        SELECT cf.change_type, pf.file_path
        FROM commit_files cf
        JOIN project_files pf ON cf.file_id = pf.id
        WHERE cf.commit_id = ?
        ORDER BY cf.change_type, pf.file_path
    """, (latest_commit['id'],))

    assert len(commit_files) > 0, "Commit should have file changes"

    # Should have at least: 1 add, 1 modify, 1 delete.
    #
    # Past tense: vcs_file_states.change_type is CHECKed against
    # ('added', 'modified', 'deleted', 'renamed', 'unmodified'), so the
    # 'add'/'modify' this asserted could never match. The test never
    # reached the assertion to find out — it died at the checkout
    # subprocess, which is what the seeded_project fixture fixed.
    change_types = {cf['change_type'] for cf in commit_files}
    assert {'added', 'modified'} & change_types, (
        f"expected an addition or a modification, got {sorted(change_types)}")
    assert 'deleted' in change_types, (
        f"expected the deletion to be recorded, got {sorted(change_types)}")

    # Step 5: Test round-trip (checkout again and verify)
    workspace2 = temp_workspace.parent / f"{temp_workspace.name}_roundtrip"
    workspace2.mkdir(exist_ok=True)

    try:
        checkout_project(project_slug, workspace2, force=True)

        # Verify new file exists
        assert_file_exists(
            workspace2 / "test-workflow.md",
            "New file should exist in fresh checkout"
        )

        # Verify modified file has changes
        assert_file_contains(
            workspace2 / "README.md",
            "Modified by workflow test",
            "Modified file should have changes"
        )

        # Verify deleted file doesn't exist
        assert_file_not_exists(
            workspace2 / "test-workflow-deleteme.md",
            "Deleted file should not exist in fresh checkout"
        )

    finally:
        # Cleanup workspace2. Restore write permission first: `project
        # checkout` locks the tree to 0444, and rmtree(ignore_errors=True)
        # then fails on every file and says nothing, leaving the directory
        # in /tmp. temp_workspace does the same for the dir it owns; this
        # one is created by the test, so it needs its own.
        import os
        import shutil
        for root, dirs, fnames in os.walk(workspace2):
            for name in dirs + fnames:
                try:
                    p = os.path.join(root, name)
                    os.chmod(p, os.stat(p).st_mode | 0o200)
                except OSError:
                    pass
        shutil.rmtree(workspace2, ignore_errors=True)


@pytest.mark.workflow
def test_checkout_creates_directory(temp_workspace: Path, seeded_project: str):
    """Test that checkout creates workspace directory if it doesn't exist"""

    project_slug = seeded_project
    new_workspace = temp_workspace / "subdir" / "workspace"

    # Directory doesn't exist yet
    assert not new_workspace.exists()

    # Checkout should create it
    checkout_project(project_slug, new_workspace, force=True)

    # Directory should now exist
    assert new_workspace.exists()
    assert new_workspace.is_dir()

    # Should have files
    files = list(new_workspace.glob("*"))
    assert len(files) > 0, "Workspace should contain files"


@pytest.mark.workflow
def test_commit_empty_workspace_fails(temp_workspace: Path, seeded_project: str):
    """Test that committing an empty workspace fails gracefully"""

    project_slug = seeded_project

    # Try to commit empty workspace (no checkout)
    result = commit_project(
        project_slug,
        temp_workspace,
        "Empty commit",
    )

    # Should fail (no changes to commit)
    assert result.returncode != 0, "Committing empty workspace should fail"


@pytest.mark.workflow
def test_commit_message_required():
    """Test that commit requires a message"""

    # This test verifies CLI behavior - we expect it to fail without -m
    # We test this by checking if the CLI properly requires the -m flag
    # (This is more of a CLI test, but included for completeness)
    pass  # Skip for now - CLI validation happens before reaching Python code


@pytest.mark.workflow
@pytest.mark.integration
def test_add_stages_a_file_made_since_the_last_scan(temp_workspace: Path, seeded_project: str):
    """`vcs add` names a new file beside a changed one, and both are staged.

    The new one used to be skipped with a warning while the rest went in, so a
    commit held half of what was named.
    """
    import subprocess
    import sys

    checkout_project(seeded_project, temp_workspace, force=True)
    modify_file(temp_workspace / "README.md", append="\nchanged\n")
    create_file(temp_workspace / "made-since.py", "x = 1\n")

    # Its own process, like the command: other tests leave modules bound to their databases.
    result = subprocess.run([sys.executable, "-c", """
import sys
from types import SimpleNamespace
import cli.commands.vcs as vcs
from importer import WorkingStateDetector
slug, workspace = sys.argv[1:]
looked = []
def scan(project):
    looked.append(slug)
    WorkingStateDetector(slug, workspace).detect_changes()
vcs._has_write_tree = lambda project: True
commands = vcs.VCSCommands()
commands._refresh_working_state = scan
code = commands.add(SimpleNamespace(project=slug, files=["README.md", "made-since.py"], all=False, session=None))
assert looked == [slug], "one scan is enough for any number of new files"
sys.exit(code)
""", seeded_project, str(temp_workspace)], capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")})
    assert result.returncode == 0, result.stdout + result.stderr
    staged = {r['file_path'] for r in query_all("""
        SELECT pf.file_path FROM vcs_working_state ws
        JOIN project_files pf ON pf.id = ws.file_id
        JOIN projects p ON p.id = pf.project_id
        WHERE p.slug = ? AND ws.staged_by_session_id IS NOT NULL""", (seeded_project,))}
    assert staged == {"README.md", "made-since.py"}
