"""Four doctor invariants that were stating conclusions they had not earned.

Each had the same shape: a check deriving a fact its own way, confidently,
and getting it wrong. A red light nobody can act on is worse than no
light, because the operator who follows it once stops trusting the rest
of the output.

  active_sessions_have_live_processes   probed `vcs_sessions.pid`, which
    under the agent CLI is a Bash tool-call shell that exits in seconds.
    43 flagged on 2026-11-28, 0 of 43 recorded pids alive, including the
    session that run was committing through.
  file_states_have_recoverable_content  called itself "a ratchet against
    growth" with no baseline, so it reported the same unrepairable
    Jun-Sep 2026 rows forever. Growth from 102 to 103 was invisible.
  generated_file_matches_generator      reported "could not compare" as
    drift when the tree-sitter grammar was missing at parse time. An
    inability to measure is not a measurement.
  entity_counts_match_source_tables     advised `prune-orphans --kind X`
    for kinds prune-orphans refuses, so the remedy could not run.
"""
import os
import sys
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


@pytest.fixture
def cmd():
    from cli.commands.entity import EntityCommands
    return EntityCommands()


# --- active_sessions_have_live_processes ------------------------------

def _session_rows(rows):
    """Patch query_all so the check sees exactly these session rows."""
    return patch("db_utils.query_all", return_value=rows)


def _row(**kw):
    base = dict(id=1, name=None, pid=999999999, started_at='2026-01-01',
                host='testhost', staged_rows=0,
                last_active='2026-01-01', idle_hours=999)
    base.update(kw)
    return base


class TestActiveSessionLiveness:

    def test_a_session_driven_by_name_right_now_is_not_flagged(self, cmd):
        """The regression that mattered: a live session with a dead pid.

        An explicitly-named session is addressed through TEMPLEDB_SESSION
        across any number of fresh shells, so its recorded pid is dead by
        construction. Recent activity has to outrank the missing process.
        """
        with patch("socket.gethostname", return_value='testhost'), \
             _session_rows([_row(id=1582, name='agent-inv-1128f',
                                 idle_hours=0,
                                 last_active='2026-11-28 18:00:00')]):
            assert cmd._check_active_sessions_have_live_processes() == []

    def test_an_idle_session_with_no_process_is_still_flagged(self, cmd):
        with patch("socket.gethostname", return_value='testhost'), \
             _session_rows([_row(id=1553, name='agent-promote55-1127',
                                 idle_hours=18)]):
            issues = cmd._check_active_sessions_have_live_processes()
        assert len(issues) == 1
        assert '#1553' in issues[0]
        assert 'idle 18h' in issues[0]
        assert 'no process behind it' in issues[0]

    def test_a_claude_code_agent_session_probes_the_backend_not_the_row(
            self, cmd):
        """`claude-code-agent-<N>` encodes the serving backend's pid.

        That backend is what the session's life follows. os.getpid() is a
        pid guaranteed alive, so a session named for it must be treated as
        live however old and however dead the recorded pid is.
        """
        live = os.getpid()
        with patch("socket.gethostname", return_value='testhost'), \
             _session_rows([_row(id=1550, name=f'claude-code-agent-{live}',
                                 idle_hours=999)]):
            assert cmd._check_active_sessions_have_live_processes() == []

    def test_a_dead_backend_is_named_as_the_backend(self, cmd):
        with patch("socket.gethostname", return_value='testhost'), \
             _session_rows([_row(id=1554,
                                 name='claude-code-agent-999999999',
                                 idle_hours=18)]):
            issues = cmd._check_active_sessions_have_live_processes()
        assert len(issues) == 1
        assert 'backend PID 999999999 is gone' in issues[0]

    def test_staged_rows_are_still_called_out(self, cmd):
        """A dead session holding staged rows is the urgent case."""
        with patch("socket.gethostname", return_value='testhost'), \
             _session_rows([_row(id=1216, name='agent-x', idle_hours=48,
                                 staged_rows=3)]):
            issues = cmd._check_active_sessions_have_live_processes()
        assert 'holding 3 staged row(s)' in issues[0]
        assert 'names any divergent file first' in issues[0]

    def test_the_grace_window_is_not_so_long_it_hides_abandonment(self):
        from cli.commands.entity import EntityCommands
        assert 1 <= EntityCommands.ACTIVE_SESSION_IDLE_GRACE_HOURS <= 24


# --- file_states_have_recoverable_content -----------------------------

class TestContentSentinelRatchet:

    def test_the_historical_backlog_alone_is_silent(self, cmd):
        """102 unrepairable rows from before the fix must not keep firing.

        The check's own text says "Not repairable", so reporting them is
        unactionable noise that hides the one event it exists to catch.
        """
        rows = [dict(change_type='added', n=74, oldest='2026-06-27',
                     newest='2026-08-02', since_fix=0)]
        with patch("db_utils.query_all", return_value=rows):
            assert cmd._check_file_states_have_recoverable_content() == []

    def test_one_row_since_the_fix_fires(self, cmd):
        rows = [dict(change_type='added', n=75, oldest='2026-06-27',
                     newest='2026-11-20', since_fix=1)]
        with patch("db_utils.query_all", return_value=rows):
            issues = cmd._check_file_states_have_recoverable_content()
        assert len(issues) == 1
        assert "1 'added' file state(s) committed since 2026-10-07" in issues[0]
        # The backlog is context, not the finding.
        assert '75 total' in issues[0]
        assert 'bypassing' in issues[0]

    def test_the_ratchet_is_a_date_not_a_count(self):
        """A count baseline would drift the wrong way.

        These rows disappear when their commits are pruned -- 124 on
        2026-10-07, 102 by 2026-11-28 -- so a baseline of 124 would have
        silently tolerated 22 new ones. A date cannot drift.
        """
        from cli.commands.entity import EntityCommands
        fixed = EntityCommands.CONTENT_SENTINEL_FIXED_AT
        assert fixed == '2026-10-07'
        # Must be a date the SQL comparison can use against
        # commit_timestamp ('YYYY-MM-DD HH:MM:SS'), so a bare date sorts
        # before any time on that day.
        assert len(fixed) == 10 and fixed.count('-') == 2


# --- generated_file_matches_generator ---------------------------------

class TestGeneratorComparisonIsSkippedNotFailed:

    def test_a_missing_grammar_at_parse_time_is_not_drift(self, cmd, tmp_path):
        """The import guard does not cover this.

        `nix_ast_parser` imports cleanly and raises FileNotFoundError
        only when asked to parse, so the failure landed in the generic
        handler and was reported as a violation -- for both files, every
        run.
        """
        live = tmp_path / ".config" / "templedb" / "checkouts" / "system_config"
        live.mkdir(parents=True)
        (live / "configuration.nix").write_text("{}\n")
        (live / "home.nix").write_text("{}\n")

        boom = FileNotFoundError(
            "tree-sitter-nix grammar not found. Install with: "
            "nix-shell -p tree-sitter-grammars.tree-sitter-nix")

        with patch("pathlib.Path.home", return_value=tmp_path), \
             patch("nix_ast_parser.parse_nix_file", side_effect=boom), \
             patch("nix_ast_parser.parse_nix_string", side_effect=boom), \
             patch("services.config_compiler.ConfigCompilerService"):
            issues = cmd._check_generated_file_matches_generator()

        assert issues == [], \
            f"an unmeasurable invariant must not report drift: {issues}"

    def test_a_real_comparison_error_is_still_reported(self, cmd, tmp_path):
        """Only the environment class is skipped, not every failure."""
        live = tmp_path / ".config" / "templedb" / "checkouts" / "system_config"
        live.mkdir(parents=True)
        (live / "configuration.nix").write_text("{}\n")

        with patch("pathlib.Path.home", return_value=tmp_path), \
             patch("nix_ast_parser.parse_nix_file",
                   side_effect=RuntimeError("parser exploded")), \
             patch("services.config_compiler.ConfigCompilerService"):
            issues = cmd._check_generated_file_matches_generator()

        assert any('could not compare' in i for i in issues)


# --- entity_counts_match_source_tables / orphan rules -----------------

class TestOrphanRulesAndAdvice:

    def test_every_kind_the_advice_names_is_actually_prunable(self):
        """The defect: advice naming a command that refuses.

        `prune-orphans` is gated on `_ORPHAN_SOURCES` and exits with
        "No orphan rule for kind(s): X" otherwise. Commit, AgentSession
        and ToolCall were all advised and all refused.
        """
        from cli.commands.entity import EntityCommands
        for kind in ('Commit', 'AgentSession', 'ToolCall'):
            assert kind in EntityCommands._ORPHAN_SOURCES, \
                f"{kind} is named by the remedy but has no orphan rule"

    def test_a_kind_without_a_rule_gets_an_explanation_not_a_command(self):
        """Absence of a rule must be stated, not papered over."""
        import inspect
        from cli.commands.entity import EntityCommands
        body = inspect.getsource(
            EntityCommands._check_entity_counts_match_sources)
        assert 'There is no orphan rule for' in body
        assert '_ORPHAN_SOURCES' in body

    @pytest.mark.parametrize("kind,table,col", [
        ('Commit', 'vcs_commits', None),
        ('AgentSession', 'agent_sessions', 'session_uuid'),
        ('ToolCall', 'tool_calls', 'id'),
    ])
    def test_each_new_rule_names_its_real_source_table(self, kind, table, col):
        from cli.commands.entity import EntityCommands
        sql = EntityCommands._ORPHAN_SOURCES[kind]
        assert f"kind = '{kind}'" in sql
        assert table in sql
        if col:
            assert col in sql

    def test_the_rules_are_valid_sql_against_the_real_schema(self, tmp_path):
        """A rule that does not parse is a prune that dies on use.

        Runs each one against a schema-only database, which is what
        catches a column that does not exist -- `content_blobs.hash_sha256`
        is not `content_hash`, and `agent_sessions` keys on session_uuid
        rather than id.
        """
        from cli.commands.entity import EntityCommands

        schema = Path(__file__).parent.parent.parent.parent / 'migrations' / 'schema.sql'
        if not schema.exists():
            pytest.skip("schema.sql not present")
        db = sqlite3.connect(str(tmp_path / "t.sqlite"))
        db.executescript(schema.read_text())

        for kind, sql in EntityCommands._ORPHAN_SOURCES.items():
            # Should return zero rows on an empty DB, and must not raise.
            assert db.execute(sql).fetchall() == [], kind

    def test_one_unevaluable_rule_does_not_abort_the_whole_sweep(self, capsys):
        """A rule naming a column this DB lacks must skip, not kill the run.

        Found by regression: adding the AgentSession rule
        (`agent_sessions.session_uuid`) broke every no-`--kind`
        prune-orphans run against a database without that column -- six
        existing tests went from passing to erroring on
        `no such column: s.session_uuid`. A sweep that prunes nothing
        because one of five rules cannot be evaluated is worse than the
        advice bug the rule was added to fix.
        """
        from cli.commands.entity import EntityCommands

        class Args:
            kind = None
            apply = False

        calls = []

        def fake_query_all(sql, *a, **kw):
            calls.append(sql)
            if 'session_uuid' in sql:
                raise Exception("no such column: s.session_uuid")
            return []

        with patch("db_utils.query_all", side_effect=fake_query_all):
            rc = EntityCommands().graph_prune_orphans(Args())

        assert rc == 0, "a skipped rule must not fail the command"
        # Every rule was still attempted, not abandoned at the bad one.
        assert len(calls) == len(EntityCommands._ORPHAN_SOURCES)
        out = capsys.readouterr().out
        assert 'AgentSession: no orphans' not in out, \
            "an unevaluable rule must not be reported as clean"

    def test_toolcall_refs_are_integer_ids_so_the_cast_is_right(self, tmp_path):
        """The rule compares CAST(t.id AS TEXT) to external_ref.

        Verified against the live graph on 2026-11-28: all 65,953 ToolCall
        refs are purely numeric, none has a leading zero, and the 215
        orphans matched the 215 gaps in the id space exactly. This pins
        the convention so a future writer using a uuid would fail here
        rather than have its nodes silently pruned.
        """
        from cli.commands.entity import EntityCommands

        schema = Path(__file__).parent.parent.parent.parent / 'migrations' / 'schema.sql'
        if not schema.exists():
            pytest.skip("schema.sql not present")
        db = sqlite3.connect(str(tmp_path / "t.sqlite"))
        db.executescript(schema.read_text())

        # run_id is NOT NULL; FK enforcement is off by default in
        # sqlite3, so a bare id is enough to make the row exist.
        db.execute("""INSERT INTO tool_calls (id, run_id, tool_name,
                                              started_at, status)
                      VALUES (7, 1, 'Read', '2026-11-28', 'completed')""")
        for ref in ('7', '8'):
            db.execute(
                """INSERT INTO entities (kind, external_ref, source_authority,
                                         label)
                   VALUES ('ToolCall', ?, 'agent-runtime', 'x')""", (ref,))
        db.commit()

        got = [r[1] for r in
               db.execute(EntityCommands._ORPHAN_SOURCES['ToolCall'])]
        assert got == ['8'], \
            "id 7 exists so its entity is not an orphan; only 8 is"
