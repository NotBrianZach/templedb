# TempleDB Test Suite

Unified pytest-based test suite for TempleDB.

## Quick Start

```bash
# Run all tests
./run_tests.sh

# Run with verbose output
./run_tests.sh -v

# Run specific test file
./run_tests.sh tests/test_workflow.py

# Run specific test
./run_tests.sh -k test_checkout_edit_commit_workflow

# Run tests by marker
./run_tests.sh -m unit          # Only unit tests
./run_tests.sh -m integration   # Only integration tests
./run_tests.sh -m workflow      # Only workflow tests
./run_tests.sh -m concurrent    # Only concurrency tests
./run_tests.sh -m constraints   # Only constraint tests
```

## Test Structure

```
tests/
├── conftest.py              # Shared fixtures and utilities
├── test_workflow.py         # Checkout → Edit → Commit workflow tests
├── test_concurrent.py       # Multi-agent locking and conflict detection
├── test_snapshot.py         # Snapshot update and false conflict prevention
├── test_transactions.py     # Transaction rollback and atomicity
├── test_constraints.py      # Database constraint validation
└── README.md               # This file
```

## Test Categories

### Unit Tests (`-m unit`)
- Test individual components in isolation
- Fast execution
- No database modifications that persist

### Integration Tests (`-m integration`)
- Test complete workflows end-to-end
- May modify database (cleaned up after)
- Test interactions between components

### Workflow Tests (`-m workflow`)
- Test checkout/commit workflows
- Verify round-trip integrity
- Test sequential operations

### Concurrent Tests (`-m concurrent`)
- Test multi-agent scenarios
- Conflict detection
- Version control

### Constraint Tests (`-m constraints`)
- Database constraint enforcement
- Data integrity validation
- Foreign key validation

## Common Fixtures

Available in `conftest.py`:

- `db_path` - Path to database
- `db_connection` - Database connection (auto-rollback)
- `temp_project_dir` - Temporary project with sample files
- `temp_workspace` - Temporary workspace directory
- `test_project` - Full test project setup in database
- `clean_db_session` - Ensures clean database session

## Helper Functions

Available in `conftest.py`:

**CLI Operations:**
- `run_templedb_cmd(args)` - Run CLI command
- `checkout_project(slug, workspace)` - Checkout project
- `commit_project(slug, workspace, message)` - Commit changes

**Database Queries:**
- `get_project_stats(slug)` - Get file/commit counts
- `get_latest_commit(slug)` - Get latest commit info
- `count_table_rows(table)` - Count table rows

**File Operations:**
- `create_file(path, content)` - Create file
- `modify_file(path, append)` - Modify file
- `delete_file(path)` - Delete file

**Assertions:**
- `assert_file_exists(path)` - Assert file exists
- `assert_file_not_exists(path)` - Assert file doesn't exist
- `assert_file_contains(path, text)` - Assert file contains text

## Configuration

Test configuration is in `pytest.ini` at the project root:

- Test discovery paths
- Output formatting
- Markers
- Logging configuration

## Installation

Use the flake devShell — it already has pytest, pytest-timeout and
pytest-xdist, and it is the only thing that pins the versions the suite
is validated against:

```bash
nix develop            # then: pytest tests/
```

There is no `pip install` step and improvising one is a trap. A
hand-rolled `nix-shell -p 'python3.withPackages(...)'` resolves a
*different pytest* than the devShell pins (9.0.3 vs 9.1.1 on
2026-12-06), so the suite gets validated against a runner the project
does not specify — and each distinct ad-hoc package set builds its own
env derivation, where a warm `nix develop` is 4s.

```bash
# Optional, not in the devShell:
pytest-cov    # coverage reports
```

## Coverage Reports

```bash
# Generate coverage report
pytest --cov=src --cov-report=html --cov-report=term

# View HTML report
open htmlcov/index.html
```

## Parallel Execution

```bash
pytest -n auto          # or -n 8
```

Measured 2026-12-06 on 8 cores: **120s serial → ~40s at `-n 8`**, with
identical counts (1454 passed / 2 skipped / 1 xfailed). It needs no
fixture changes — both `tests/conftest.py` and `tests/agent/conftest.py`
`mkstemp` their database at module import, so each worker process gets
its own, and pytest's `tmp_path` is already worker-scoped.

Opt-in on purpose, not a default in `pytest.ini`: xdist interleaves
output and disables `-x` and `pdb`, which is the wrong trade when you
are chasing one failure rather than running the whole suite. (Note also
that the commented `addopts` lines in `pytest.ini` must not simply be
uncommented — an INI file has no array merge, so a second `addopts` key
replaces the first and drops `--import-mode=importlib`. The comment
there explains the damage.)

**Parallelism is a flake detector.** Going parallel does not make tests
racy, it widens windows that were already open. `-n 8` turned up
`test_wal_size_budget.py::test_check_does_not_checkpoint_the_database`
failing 2 runs in 6 — and the same test then reproduced **1 in 20 runs
serially**. It patched `sqlite3.connect` process-globally and asserted
that *nothing at all* opened a connection, while `agent.service`'s
`_ask_poll_loop` daemon thread — left running by any test under
`tests/agent/`, and opening a connection per poll tick by design — was
still ticking. Fixed by scoping the assertion to the database under
test. If a new test asserts on a process-global patch, expect the same.

## Debugging Tests

```bash
# Stop on first failure
pytest -x

# Drop into debugger on failure
pytest --pdb

# Show local variables in traceback
pytest -l

# Show print statements
pytest -s
```

## Writing New Tests

1. Create test file in `tests/test_*.py`
2. Import fixtures from `conftest`
3. Use pytest markers to categorize
4. Follow naming convention: `test_*`

Example:

```python
import pytest
from conftest import temp_workspace, checkout_project

@pytest.mark.workflow
@pytest.mark.integration
def test_my_workflow(temp_workspace):
    """Test description"""

    # Your test code here
    checkout_project("templedb", temp_workspace)

    assert something, "Assertion message"
```

## CI/CD Integration

The test suite is designed for easy CI/CD integration:

```yaml
# Example GitHub Actions
- name: Run tests
  run: |
    pip install pytest
    ./run_tests.sh
```

## Troubleshooting

**Database not found:**
- Set `TEMPLEDB_PATH` environment variable
- Or ensure database exists at `~/.local/share/templedb/templedb.sqlite`

**Import errors:**
- Ensure you're running from project root
- Check that `src/` is in Python path (conftest.py handles this)

**Test failures:**
- Check database state
- Run with `-v` for verbose output
- Check test logs in `tests/test_output.log`

## Test Metrics

Current test coverage:

- **5 test files**
- **30+ individual tests**
- **Coverage areas:**
  - ✅ Workflow operations (checkout, commit)
  - ✅ Concurrency and conflict detection
  - ✅ Transaction atomicity
  - ✅ Database constraints
  - ✅ Data integrity validation

## Migration from Old Tests

All bash test scripts have been converted to pytest:

- `test_phase3_workflow.sh` → `test_workflow.py`
- `test_phase4_concurrent.sh` → `test_concurrent.py`
- `test_snapshot_update.sh` → `test_snapshot.py`
- `test_transactions.py` → Updated with fixtures
- `test_constraints.py` → Updated with fixtures

Old files have been removed from the project root.
