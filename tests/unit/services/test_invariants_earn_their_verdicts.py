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
        and ToolCall were all advised and all refused. EditIntent was
        the last one left: 12 stale nodes on 2026-12-10 that the check
        reported and the command would not take.
        """
        from cli.commands.entity import EntityCommands
        for kind in ('Commit', 'AgentSession', 'ToolCall', 'EditIntent'):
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
        ('EditIntent', 'edit_intents', 'id'),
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


# --- the three staleness layers --------------------------------------
#
# Added 2026-12-09 with the same discipline as the four above: the point
# of each of these checks is the cases where it stays QUIET, because a
# staleness light that fires on a transient CLI call, or that tells you
# to restart a oneshot mid-run, is a light people learn to ignore.

def _fake_pkg(h, ver="0.1.0"):
    return f"{h * 32}-templedb-{ver}"


def _fake_home(tmp_path, pkg):
    """A fake $HOME whose .nix-profile/bin/templedb resolves into PKG.

    The checks locate the installed package exactly as the real ones do
    — `Path.home() / ".nix-profile" / "bin" / "templedb"`, resolved, then
    two parents up for the store directory — so the fixture has to be
    that shape rather than merely similar. Getting this wrong is why the
    first run of these tests had every positive case abstaining and
    every negative case passing for the wrong reason.
    """
    store = tmp_path / "store" / pkg / "bin"
    store.mkdir(parents=True)
    (store / "templedb").write_text("#!/bin/sh\n")
    prof = tmp_path / ".nix-profile" / "bin"
    prof.mkdir(parents=True)
    (prof / "templedb").symlink_to(store / "templedb")
    return tmp_path


class TestProfileMatchesSystemClosure:
    """The 2026-12-09 half-landed switch: system profile advanced,
    `nixos-activation.service` never ran, ~/.nix-profile left an hour
    behind on the old package while the switch printed success."""

    def _run(self, cmd, home, closure_lines, returncode=0):
        from pathlib import Path
        completed = type("C", (), {"returncode": returncode,
                                   "stdout": "\n".join(closure_lines)})()
        real_exists = Path.exists
        # The check abstains off NixOS, so stand in for the system link.
        with patch.object(Path, "home", staticmethod(lambda: home)), \
             patch.object(Path, "exists", lambda p, **kw:
                          str(p) == "/run/current-system"
                          or real_exists(p, **kw)), \
             patch.object(type(cmd), "_this_db_manages_templedb",
                            staticmethod(lambda: True)), \
             patch("subprocess.run", return_value=completed):
            return cmd._check_profile_matches_system_closure()

    def test_fires_when_the_profile_is_not_in_the_system_closure(self, cmd, tmp_path):
        old, new = _fake_pkg("a"), _fake_pkg("b")
        home = _fake_home(tmp_path, old)
        issues = self._run(cmd, home, [f"/nix/store/{new}"])
        assert len(issues) == 1
        assert old in issues[0] and new in issues[0]
        # The remedy must be the switch, NOT `templedb reload`. The build
        # already exists; sending someone through a full publish+rebuild
        # to fix a missing symlink is the wrong-but-plausible advice this
        # check exists to avoid.
        assert "system-switch" in issues[0]
        assert "reload" not in issues[0]

    def test_silent_when_the_profile_is_what_the_closure_wants(self, cmd, tmp_path):
        pkg = _fake_pkg("c")
        home = _fake_home(tmp_path, pkg)
        assert self._run(cmd, home, [f"/nix/store/{pkg}"]) == []

    def test_abstains_when_the_closure_holds_no_templedb(self, cmd, tmp_path):
        """templedb is installed per-user here. A closure with none means
        this check has nothing to say about this machine, which is not
        the same as something being wrong."""
        home = _fake_home(tmp_path, _fake_pkg("d"))
        assert self._run(cmd, home, ["/nix/store/xxx-coreutils-9.5"]) == []

    def test_abstains_when_nix_store_fails(self, cmd, tmp_path):
        home = _fake_home(tmp_path, _fake_pkg("e"))
        assert self._run(cmd, home, ["anything"], returncode=1) == []

    def test_does_not_match_a_differently_suffixed_package(self, cmd, tmp_path):
        """`-templedb-<digit>` is anchored so templedb-backup-service and
        friends cannot be mistaken for the package itself."""
        pkg = _fake_pkg("f")
        home = _fake_home(tmp_path, pkg)
        issues = self._run(
            cmd, home,
            [f"/nix/store/{'0' * 32}-templedb-backup-service-0.1.0"])
        assert issues == [], "a sibling package is not the closure's templedb"


class TestLongLivedProcessesMatchInstalledBuild:

    def _proc(self, tmp_path, entries):
        """entries: {pid: (cmdline, cgroup_unit, environ)}"""
        root = tmp_path / "proc"
        root.mkdir()
        for pid, (cmdline, unit, environ) in entries.items():
            d = root / str(pid)
            d.mkdir()
            (d / "cmdline").write_bytes(cmdline.replace(" ", "\0").encode())
            (d / "cgroup").write_text(
                f"0::/user.slice/user-1000.slice/user@1000.service/{unit}\n")
            (d / "environ").write_bytes(environ.encode())
        # Noise that must be skipped without error.
        (root / "cpuinfo").write_text("not a pid\n")
        return root

    def _run(self, cmd, home, proc_root, show):
        from pathlib import Path
        completed = type("C", (), {"returncode": 0, "stdout": show})()
        with patch.object(Path, "home", staticmethod(lambda: home)), \
             patch.object(type(cmd), "_this_db_manages_templedb",
                            staticmethod(lambda: True)), \
             patch("subprocess.run", return_value=completed):
            return cmd._check_long_lived_processes_match_installed_build(
                proc_root=str(proc_root))

    def test_fires_for_a_stale_daemon(self, cmd, tmp_path):
        installed, old = _fake_pkg("1"), _fake_pkg("2")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            42: (f"/py /nix/store/{old}/bin/templedb gui --port 8420",
                 "templedb-gui.service", ""),
        })
        issues = self._run(cmd, home, proc,
                           "Type=simple\nMainPID=42\nActiveState=active")
        assert len(issues) == 1
        assert "restart templedb-gui.service" in issues[0]

    def test_a_oneshot_mid_run_is_never_flagged(self, cmd, tmp_path):
        """The exclusion that matters most. templedb-agent-tick was
        running an old build when this was written; its staleness heals
        at the next firing, and the only thing a restart achieves is
        killing an autonomous task partway."""
        installed, old = _fake_pkg("3"), _fake_pkg("4")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            43: (f"/py /nix/store/{old}/bin/templedb ai agent tick",
                 "templedb-agent-tick.service", ""),
        })
        issues = self._run(cmd, home, proc,
                           "Type=oneshot\nMainPID=43\nActiveState=activating")
        assert issues == []

    def test_a_transient_cli_invocation_is_not_a_daemon(self, cmd, tmp_path):
        installed, old = _fake_pkg("5"), _fake_pkg("6")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            44: (f"/py /nix/store/{old}/bin/templedb ai mcp serve",
                 "session-2.scope", ""),
        })
        assert self._run(cmd, home, proc, "") == []

    def test_an_agent_serve_backend_is_reported_without_a_systemctl_remedy(
            self, cmd, tmp_path):
        """Long-lived by design and outside any unit. Restarting it from
        inside doctor would kill the session running doctor, so the
        remedy has to be the user-facing one."""
        installed, old = _fake_pkg("7"), _fake_pkg("8")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            45: (f"/py /nix/store/{old}/bin/templedb ai agent serve --stdio",
                 "session-2.scope", ""),
        })
        issues = self._run(cmd, home, proc, "")
        assert len(issues) == 1
        assert "agent buffer" in issues[0]
        assert "systemctl" not in issues[0]

    def test_dev_mode_is_a_different_question(self, cmd, tmp_path):
        installed, old = _fake_pkg("9"), _fake_pkg("a")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            46: (f"/py /nix/store/{old}/bin/templedb gui --port 8420",
                 "templedb-gui.service", "TEMPLEDB_DEV_MODE=1\0PATH=/bin"),
        })
        assert self._run(cmd, home, proc,
                         "Type=simple\nMainPID=46\nActiveState=active") == []

    def test_a_current_daemon_is_silent(self, cmd, tmp_path):
        installed = _fake_pkg("b")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            47: (f"/py /nix/store/{installed}/bin/templedb gui --port 8420",
                 "templedb-gui.service", ""),
        })
        assert self._run(cmd, home, proc,
                         "Type=simple\nMainPID=47\nActiveState=active") == []

    def test_many_processes_on_one_build_group_into_one_action(self, cmd, tmp_path):
        """Eight stale processes across two builds should read as the two
        or three restarts they are, not as eight findings."""
        installed, old = _fake_pkg("c"), _fake_pkg("d")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            pid: (f"/py /nix/store/{old}/bin/templedb ai agent serve --stdio",
                  "session-2.scope", "")
            for pid in (51, 52, 53)
        })
        issues = self._run(cmd, home, proc, "")
        assert len(issues) == 1
        assert "x3" in issues[0]

    def test_a_db_that_does_not_manage_templedb_asserts_nothing(self, cmd, tmp_path):
        """The gate both staleness checks share.

        They read the live machine rather than tables, so without this
        they made claims about the development host while running
        against a synthetic fixture DB — which is how three real stale
        daemons failed test_doctor_entities_clean_on_populated.
        """
        from pathlib import Path
        installed, old = _fake_pkg("e"), _fake_pkg("f")
        home = _fake_home(tmp_path, installed)
        proc = self._proc(tmp_path, {
            48: (f"/py /nix/store/{old}/bin/templedb gui --port 8420",
                 "templedb-gui.service", ""),
        })
        completed = type("C", (), {
            "returncode": 0,
            "stdout": "Type=simple\nMainPID=48\nActiveState=active"})()
        with patch.object(Path, "home", staticmethod(lambda: home)), \
             patch.object(type(cmd), "_this_db_manages_templedb",
                          staticmethod(lambda: False)), \
             patch("subprocess.run", return_value=completed):
            assert cmd._check_long_lived_processes_match_installed_build(
                proc_root=str(proc)) == []
            assert cmd._check_profile_matches_system_closure() == []
