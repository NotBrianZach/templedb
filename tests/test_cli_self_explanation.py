"""The three surfaces that tell a user what TempleDB is.

All three failed the same way: the information needed to explain the
tool was already in scope and was discarded.

  command_invocations   Of 463 commands, fewer than 20 left any trace
    that they ran (graph_query_log covered 9; audit_log's 2,860 rows are
    99% `get-secret`). Every usage-derived feature -- decaying a hint
    for someone who has demonstrated competence, ordering help by what
    they run, finding the messages that aren't working -- was blocked on
    the absence of the log rather than on itself.

  the unknown-command handler   `templedb doctor list` had
    ['entities', 'history'] parsed into a local variable and printed
    neither, answering only "Available commands: ./templedb --help" --
    a path that does not exist, since the CLI installs to
    ~/.nix-profile/bin/templedb.

  the help groups block   A hand-written epilog literal listed 18 of 45
    top-level groups. It could not have been right: it was passed to
    add_parser() in __init__, before any command registers.

The emphasis here is on the negative cases. A logger that cannot drop a
row silently would be worse than none (it would fail the commands it
observes), and an invariant that cannot go red is decoration -- so both
are tested for the failure, not just the success.
"""
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from cli.core import (  # noqa: E402
    COMMAND_GROUPS,
    TempleDBCLI,
    _registered_top_level,
    build_command_groups_epilog,
)
from cli.invocation_log import _shape, log_invocation  # noqa: E402


SCHEMA = """
CREATE TABLE command_invocations (
    id INTEGER PRIMARY KEY, command TEXT NOT NULL, args_json TEXT,
    project_slug TEXT, exit_code INTEGER, error_kind TEXT,
    duration_ms INTEGER, actor TEXT, host TEXT, session_id INTEGER,
    started_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE vcs_sessions (
    id INTEGER PRIMARY KEY, name TEXT, author TEXT NOT NULL,
    ended_at TEXT);
"""


@pytest.fixture
def logdb(tmp_path, monkeypatch):
    """A throwaway DB wired into log_invocation's DB_PATH.

    Patches db_utils.DB_PATH rather than evicting the module: a
    `del sys.modules['db_utils']` builds a second module object and
    leaves stale `from db_utils import ...` bindings pointing at the old
    path, which has cost this suite real debugging time before.
    """
    import db_utils

    path = tmp_path / "t.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_utils, "DB_PATH", str(path))
    monkeypatch.delenv("TEMPLEDB_NO_COMMAND_LOG", raising=False)
    monkeypatch.delenv("TEMPLEDB_SESSION", raising=False)
    monkeypatch.delenv("TEMPLEDB_SESSION_ID", raising=False)
    return path


def rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in
                conn.execute("SELECT * FROM command_invocations ORDER BY id")]
    finally:
        conn.close()


# --- the logger must never raise -------------------------------------
#
# Property 1 in cli/invocation_log.py's docstring, and the reason the
# bare `except Exception: pass` there is correct rather than a smell. A
# diagnostic hook that can fail converts "I have no usage data" into
# "nothing works", on every one of 463 commands at once.

def test_survives_a_missing_database(tmp_path, monkeypatch):
    import db_utils
    monkeypatch.setattr(db_utils, "DB_PATH", str(tmp_path / "nope" / "x.db"))
    monkeypatch.delenv("TEMPLEDB_NO_COMMAND_LOG", raising=False)
    log_invocation(command="vcs.status", exit_code=0)


def test_survives_a_missing_table(tmp_path, monkeypatch):
    """The window between deploying the hook and applying migration 154."""
    import db_utils
    path = tmp_path / "empty.sqlite"
    sqlite3.connect(path).close()
    monkeypatch.setattr(db_utils, "DB_PATH", str(path))
    monkeypatch.delenv("TEMPLEDB_NO_COMMAND_LOG", raising=False)
    log_invocation(command="vcs.status", exit_code=0)


def test_survives_an_unserialisable_argument(logdb):
    class Hostile:
        def __str__(self):
            raise RuntimeError("no")

    log_invocation(command="x.y", args=Namespace(thing=Hostile()), exit_code=0)


# --- redaction -------------------------------------------------------

@pytest.mark.parametrize("dest", [
    "secret", "password", "token", "api_key", "credential",
    "passphrase", "content", "body", "message",
    "value",  # `env var set` / `var set` -- the one that would leak today
])
def test_sensitive_dests_are_redacted(dest):
    shaped = json.loads(_shape(Namespace(**{dest: "hunter2"})))
    assert shaped[dest] == "<redacted>"
    assert "hunter2" not in json.dumps(shaped)


def test_redaction_still_records_presence():
    """"Was --content passed?" is worth answering; its bytes are not."""
    assert "content" in json.loads(_shape(Namespace(content="x" * 5000)))


def test_unset_and_plumbing_arguments_are_dropped():
    shaped = json.loads(_shape(Namespace(
        project="templedb", force=False, limit=None, verbose=True,
        command="vcs", vcs_subcommand="status", json=False,
    )))
    assert shaped == {"project": "templedb", "verbose": True}


def test_shape_is_none_when_nothing_was_passed():
    assert _shape(Namespace(command="summary", json=False)) is None


def test_long_values_are_truncated_not_dropped():
    shaped = json.loads(_shape(Namespace(path="p" * 500)))
    assert len(shaped["path"]) < 200
    assert shaped["path"].startswith("ppp")


def test_oversized_blob_degrades_to_valid_json():
    """Truncating JSON yields invalid JSON, so it degrades structurally."""
    shaped = json.loads(_shape(Namespace(
        **{f"arg{i}": "v" * 100 for i in range(60)})))
    assert shaped["_truncated"] is True
    assert len(shaped["_keys"]) == 60


# --- what lands in the row -------------------------------------------

def test_records_the_resolved_command_and_outcome(logdb):
    log_invocation(command="vcs.commit", args=Namespace(project="templedb"),
                   exit_code=1, error_kind="ValueError", duration_ms=42)
    (row,) = rows(logdb)
    assert row["command"] == "vcs.commit"
    assert row["project_slug"] == "templedb"
    assert (row["exit_code"], row["error_kind"]) == (1, "ValueError")
    assert row["duration_ms"] == 42


def test_opt_out_writes_nothing(logdb, monkeypatch):
    """The unattended agent-tick timer's rows are not usage."""
    monkeypatch.setenv("TEMPLEDB_NO_COMMAND_LOG", "1")
    log_invocation(command="summary", exit_code=0)
    assert rows(logdb) == []


def test_session_name_resolves_without_creating_a_session(logdb, monkeypatch):
    """Read-only resolution, on purpose.

    The staging-path resolver CREATES a vcs_sessions row for an unknown
    name. A logger that can bring a session into existence as a side
    effect of observing a command would be inventing what it records --
    and unowned/invented session rows are exactly what makes
    checkout_roles_are_unambiguous go red.
    """
    conn = sqlite3.connect(logdb)
    conn.execute("INSERT INTO vcs_sessions (id, name, author) "
                 "VALUES (77, 'agent-x', 'zach')")
    conn.commit()
    conn.close()

    monkeypatch.setenv("TEMPLEDB_SESSION", "agent-x")
    log_invocation(command="file.cat", exit_code=0)
    assert rows(logdb)[0]["session_id"] == 77

    monkeypatch.setenv("TEMPLEDB_SESSION", "does-not-exist")
    log_invocation(command="file.cat", exit_code=0)
    assert rows(logdb)[1]["session_id"] is None

    conn = sqlite3.connect(logdb)
    try:
        assert conn.execute("SELECT COUNT(*) FROM vcs_sessions").fetchone()[0] == 1
    finally:
        conn.close()


def test_ended_session_is_not_adopted(logdb, monkeypatch):
    conn = sqlite3.connect(logdb)
    conn.execute("INSERT INTO vcs_sessions (id, name, author, ended_at) "
                 "VALUES (9, 'old', 'zach', '2026-01-01')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("TEMPLEDB_SESSION", "old")
    log_invocation(command="file.cat", exit_code=0)
    assert rows(logdb)[0]["session_id"] is None


# --- the hook normalises all three failure styles --------------------
#
# The reason the hook catches BaseException. Handlers signal failure
# three ways, and `sys.exit()` -- get_project_or_exit() plus ~50 other
# call sites -- is not an Exception, so a plain `except Exception` would
# have missed the most common real failure in the CLI while looking
# correct in review.

def _cli_with(handler):
    cli = TempleDBCLI()
    cli.register_command("probe", handler, help_text="probe")
    return cli


@pytest.mark.parametrize("handler, want_code, want_kind", [
    (lambda a: None, 0, None),
    (lambda a: 0, 0, None),
    (lambda a: 3, 3, None),
])
def test_returned_exit_codes_are_recorded(handler, want_code, want_kind):
    with patch("cli.invocation_log.log_invocation") as logged:
        assert _cli_with(handler).execute(["probe"]) == want_code
    assert logged.call_args.kwargs["exit_code"] == want_code
    assert logged.call_args.kwargs["error_kind"] == want_kind


def test_sys_exit_is_recorded():
    """get_project_or_exit's path: SystemExit, not Exception."""
    def handler(a):
        sys.exit(1)

    with patch("cli.invocation_log.log_invocation") as logged:
        with pytest.raises(SystemExit):
            _cli_with(handler).execute(["probe"])
    assert logged.call_args.kwargs["exit_code"] == 1
    assert logged.call_args.kwargs["error_kind"] is None


def test_raised_exception_records_its_class():
    """error_kind is the discriminator exit_code cannot be: every
    refusal in this CLI is exit 1, so exit_code alone cannot tell a
    crash from a deliberate no-op."""
    def handler(a):
        raise KeyError("boom")

    with patch("cli.invocation_log.log_invocation") as logged:
        _cli_with(handler).execute(["probe"])
    assert logged.call_args.kwargs["exit_code"] == 1
    assert logged.call_args.kwargs["error_kind"] == "KeyError"


def test_keyboard_interrupt_is_recorded():
    def handler(a):
        raise KeyboardInterrupt

    with patch("cli.invocation_log.log_invocation") as logged:
        _cli_with(handler).execute(["probe"])
    assert logged.call_args.kwargs["error_kind"] == "KeyboardInterrupt"
    assert logged.call_args.kwargs["exit_code"] == 130


def test_the_resolved_key_is_logged_not_the_argv():
    """Alias spellings must aggregate. docs/CLI_SURFACE.md records 19
    flat/nested duplicate spellings; logging argv would split each
    command's history across two names."""
    cli = TempleDBCLI()
    cli.register_subcommand("grp", "leaf", lambda a: 0, help_text="leaf")
    with patch("cli.invocation_log.log_invocation") as logged:
        cli.execute(["grp", "leaf"])
    assert logged.call_args.kwargs["command"] == "grp.leaf"


def test_the_hook_cannot_swallow_a_handler_exception():
    """It observes; it does not intervene. The outer handler in
    execute() is what decides policy."""
    cli = TempleDBCLI()
    cli.register_command("probe", lambda a: (_ for _ in ()).throw(
        RuntimeError("visible")), help_text="probe")
    with patch("cli.invocation_log.log_invocation", side_effect=Exception):
        # Logging blowing up must not change the command's outcome.
        assert cli.execute(["probe"]) == 1


# --- the unknown-command handler -------------------------------------

def _error_output(capsys, argv):
    """Reproduce `templedb doctor list` -- a real two-choice subparser.

    Built with add_parser() directly rather than
    TempleDBCLI.register_subcommand, which cannot register a second
    child under the same parent: its parent-exists branch reaches for
    `self.subparsers._actions` and _SubParsersAction has no such
    attribute. Latent -- nothing in cli/__init__.py uses that path --
    but it would raise AttributeError on the first caller that did.
    """
    cli = TempleDBCLI()
    doctor = cli.register_command("doctor", None, help_text="doctor")
    subs = doctor.add_subparsers(dest="doctor_subcommand")
    subs.add_parser("entities", help="e")
    subs.add_parser("history", help="h")
    with pytest.raises(SystemExit):
        cli.parser.parse_args(argv)
    return capsys.readouterr().err


def test_error_lists_the_choices_it_already_parsed(capsys):
    err = _error_output(capsys, ["doctor", "list"])
    assert "entities" in err and "history" in err


def test_error_names_a_binary_that_exists(capsys):
    """`./templedb` has never existed -- see templedb_command() in
    cli/core.py, which exists precisely because that path is not
    derivable. Offering it as the remedy hands a confused user a
    command that fails."""
    err = _error_output(capsys, ["doctor", "list"])
    assert "./templedb" not in err
    assert "templedb doctor" in err


def test_error_keeps_the_did_you_mean_suggestion(capsys):
    err = _error_output(capsys, ["doctor", "histroy"])
    assert "templedb doctor history" in err


# --- the help groups block -------------------------------------------

@pytest.fixture(scope="module")
def real_parser():
    """The fully-registered parser tree.

    Session-scoped because register_all() is not idempotent -- argparse
    raises on a duplicate subparser name -- so it may be called exactly
    once per interpreter.
    """
    import cli
    from cli.core import cli as real_cli

    if not _registered_top_level(real_cli.parser):
        cli.register_all()
    return real_cli.parser


def test_epilog_lists_every_registered_top_level_command(real_parser):
    """The regression that motivated generating it: 27 of 45 absent."""
    registered = _registered_top_level(real_parser)
    assert len(registered) > 40, "parser tree did not build"
    epilog = build_command_groups_epilog(real_parser)
    missing = [n for n in registered if n not in epilog]
    assert missing == []


def test_every_entity_graph_command_is_reachable_from_help(real_parser):
    """The specific omission, named. These eleven were the entire
    entity-graph layer and none of them appeared in top-level help."""
    epilog = build_command_groups_epilog(real_parser)
    for name in ('entity', 'ingest', 'doctor', 'provenance', 'reconcile',
                 'source', 'intent', 'report', 'claims', 'hygiene', 'tool',
                 'summary'):
        assert f"\n    {name} " in epilog, f"{name} missing from help"


def test_epilog_text_comes_from_the_parsers_own_help():
    """One copy of each help string, so the listing cannot drift from
    `<command> --help`."""
    cli = TempleDBCLI()
    cli.register_command("project", lambda a: 0,
                         help_text="Sentinel help for project")
    assert "Sentinel help for project" in build_command_groups_epilog(
        cli.parser)


def test_ungrouped_commands_render_under_other():
    """Omission is structurally impossible; the worst case is a poor
    neighbourhood, which the invariant then flags."""
    cli = TempleDBCLI()
    cli.register_command("zzz-brand-new", lambda a: 0, help_text="new")
    epilog = build_command_groups_epilog(cli.parser)
    assert "Other" in epilog and "zzz-brand-new" in epilog


# --- help_groups_cover_all_commands must be able to go red -----------

@pytest.fixture
def checker():
    from cli.commands.entity import EntityCommands
    return EntityCommands()


def test_invariant_is_green_on_the_real_parser(checker, real_parser):
    assert checker._check_help_groups_cover_all_commands() == []


def test_invariant_goes_red_for_an_ungrouped_command(checker, real_parser):
    """A new top-level command nobody filed. Patched onto the REAL
    parser so the stale-entry clause stays quiet and this asserts one
    thing."""
    import argparse

    for action in real_parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            action.add_parser("zzz-ungrouped", help="brand new")
            break
    try:
        issues = checker._check_help_groups_cover_all_commands()
        assert len(issues) == 1, issues
        assert "zzz-ungrouped" in issues[0]
        assert "COMMAND_GROUPS" in issues[0], "must name the remedy"
    finally:
        for action in real_parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                action._choices_actions = [
                    p for p in action._choices_actions
                    if p.dest != "zzz-ungrouped"]
                action.choices.pop("zzz-ungrouped", None)


def test_invariant_goes_red_for_a_stale_group_entry(checker):
    """The invisible direction: the renderer intersects with what
    registered, so a group naming a dead command looks fine in --help
    and silently misdescribes the CLI."""
    cli = TempleDBCLI()
    for name in COMMAND_GROUPS["Projects & Code"]:
        cli.register_command(name, lambda a: 0, help_text=name)
    with patch("cli.core.cli", cli):
        issues = checker._check_help_groups_cover_all_commands()
    assert any("no longer register" in i for i in issues)


def test_invariant_abstains_on_an_unpopulated_parser(checker, caplog):
    """An inability to measure is not a measurement.

    cli.core.cli's parser is empty until register_all() runs inside
    main(), so it is populated for every operator-run doctor pass and
    empty for every in-process one. Reporting the empty case as a
    violation made doctor_entities() non-zero for in-process callers
    while describing a CLI that was never built -- caught by
    test_doctor_entities_clean_on_populated, which is the regression
    this asserts against.
    """
    import logging

    cli = TempleDBCLI()
    with patch("cli.core.cli", cli):
        with caplog.at_level(logging.INFO):
            assert checker._check_help_groups_cover_all_commands() == []
    assert "unverified, not satisfied" in caplog.text


# --- the tutorials ---------------------------------------------------
#
# The fourth surface, and the one a new user meets first. It failed the
# same way as the other three, twice over.
#
# `tutorial list` printed `./templedb tutorial <name>`: a path that has
# never existed, in a form the parser did not accept. Both halves were
# wrong, so the first thing a new user is told to type answered
# "Unknown command: 'basics'".
#
# Eleven of the printed commands named things that had been renamed or
# removed -- `workitem create` and `code build-graph` (whole groups
# gone), `ai vibe start`, `system schema`, `deploy register`, `ai
# claude` without `launch`, `project checkout` without its mandatory
# target_dir, `project checkout --name`, `deploy run`/`deploy status`
# with a positional target, and `env secret set` without its required
# --keys. Nothing could have caught them: the examples are string
# literals and their only reader was a human following along.
#
# Two kinds of reference, two standards. An *example* is something the
# reader will copy, so it must parse as a complete invocation. An
# inline mention in prose ("the path `templedb edit` printed") only
# needs to name a command that exists. Holding prose to the stricter
# rule would mean no mention could omit its arguments; holding examples
# to the looser one is what let `deploy run my-project production`
# survive, since `deploy run` resolves fine and the stray positional
# is the bug.

import contextlib  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402
import shlex  # noqa: E402

from cli.commands.tutorial import TutorialCommands  # noqa: E402


# Prefixes the tutorials use to introduce a command mid-prose.
_LEAD_INS = ("Try:", "Run:", "Next:", "See full list:", "See schema:",
             "Import:", "Export for use:", "Stage changes:",
             "Check status:")


def _iter_text():
    """(where, field, text) for every string a reader sees."""
    for key, tutorial in TutorialCommands.TUTORIALS.items():
        for i, step in enumerate(tutorial["steps"], 1):
            where = f"{key}[{i}]"
            for field in ("example", "explanation", "content"):
                if step.get(field):
                    yield where, field, step[field]
            for ns in step.get("next_steps", []):
                yield where, "next_steps", ns


def _examples():
    """Commands a reader would copy and run, as (where, command).

    A command standing alone on its own line -- which is how every
    example and next_step renders.
    """
    out = []
    for where, field, text in _iter_text():
        for raw in text.splitlines():
            line = raw.strip().lstrip("•").strip()
            for lead in _LEAD_INS:
                if line.startswith(lead):
                    line = line[len(lead):].strip()
            if not line.startswith("templedb "):
                continue
            # Trailing prose: "templedb x - does a thing",
            # "templedb tutorial quickstart (next tutorial)".
            for sep in (" - ", "  #"):
                if sep in line:
                    line = line.split(sep)[0]
            line = re.sub(r"\s*\([^()]*\)\s*$", "", line)
            out.append((where, line.strip().rstrip(".,")))
    return out


def _mentions():
    """Commands named inline in prose, as (where, command).

    Backtick-quoted, e.g. "merge with `templedb vcs merge my-project`".
    """
    return [(where, m.strip())
            for where, _, text in _iter_text()
            for m in re.findall(r"`(templedb [^`]+)`", text)]


def _rejects(parser, command):
    """Why argparse refuses `command`, or None if it accepts it.

    Driven by the parser rather than a reimplementation of subcommand
    lookup, because only argparse knows each flag's arity -- a
    hand-rolled walk reads the `my-project` in `--project my-project`
    as a positional and then misdiagnoses which word is wrong.
    """
    try:
        words = shlex.split(command)[1:]
    except ValueError as exc:
        return f"unparseable: {exc}"
    try:
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()):
            parser.parse_args(words)
    except SystemExit as exc:
        if exc.code in (0, None):
            return None          # --help and --version exit 0
        return (err.getvalue().strip().splitlines() or ["rejected"])[-1]
    return None


def _unknown_path(parser, command):
    """The first word of `command` that is not a real subcommand.

    Walks only the subcommand tree, so a mention may stop short of a
    runnable invocation.
    """
    import argparse

    node = parser
    for word in shlex.split(command)[1:]:
        if word.startswith("-"):
            break
        subs = next((a for a in node._actions
                     if isinstance(a, argparse._SubParsersAction)), None)
        if subs is None:
            break                # into positionals; nothing left to check
        if word not in subs.choices:
            return word
        node = subs.choices[word]
    return None


def test_every_example_is_runnable_as_printed(real_parser):
    """The eleven stale commands, and anything that rots later."""
    examples = _examples()
    assert len(examples) > 25, f"extraction broke: found only {len(examples)}"
    broken = [(where, cmd, why) for where, cmd in examples
              if (why := _rejects(real_parser, cmd))]
    assert broken == []


def test_every_inline_mention_names_a_real_command(real_parser):
    mentions = _mentions()
    assert len(mentions) > 3, f"extraction broke: found only {len(mentions)}"
    bogus = [(where, cmd, bad) for where, cmd in mentions
             if (bad := _unknown_path(real_parser, cmd))]
    assert bogus == []


def test_both_checks_can_go_red(real_parser):
    """An invariant that cannot fail is decoration.

    `deploy register` is the real one that went unnoticed; it is
    `deploy config --init` now.
    """
    # Renamed command, and a whole group that was removed.
    assert _rejects(real_parser, "templedb deploy register my-project")
    assert _rejects(real_parser, "templedb workitem create x")
    assert _unknown_path(real_parser, "templedb workitem create x") == "workitem"
    assert _unknown_path(real_parser, "templedb deploy register x") == "register"
    # A real command carrying a positional it does not take -- the
    # `deploy run my-project production` shape, which resolves as a
    # command and still fails.
    assert _rejects(real_parser, "templedb deploy status my-project production")
    assert _unknown_path(real_parser, "templedb deploy status my-project production") is None
    # And the corrected forms pass.
    assert _rejects(real_parser, "templedb deploy config my-project --init") is None
    assert _rejects(real_parser, "templedb deploy status my-project") is None
    # A bare mention is allowed to omit arguments, but not to be fictional.
    assert _unknown_path(real_parser, "templedb edit") is None
    assert _rejects(real_parser, "templedb edit") is not None


def test_tutorials_never_print_the_dot_slash_path():
    """`./templedb` appeared 48 times. Same defect, same reason, as
    test_error_names_a_binary_that_exists."""
    for key, tutorial in TutorialCommands.TUTORIALS.items():
        assert "./templedb" not in repr(tutorial), \
            f"{key} still prints ./templedb"


def test_the_advertised_bare_form_is_accepted(real_parser):
    """`tutorial list` tells the reader to type `templedb tutorial
    basics`. That has to work, or the list is lying -- which it was."""
    for name in TutorialCommands.TUTORIALS:
        assert real_parser.parse_args(["tutorial", name]).tutorial_name == name
    assert real_parser.parse_args(
        ["tutorial", "run", "basics"]).tutorial_name == "basics"


def test_the_printed_usage_matches_what_the_parser_accepts(real_parser, capsys):
    """The two things that disagreed, compared directly."""
    TutorialCommands().list_tutorials(Namespace())
    out = capsys.readouterr().out
    checked = 0
    for line in out.splitlines():
        line = line.strip().split(" - ")[0].strip()
        if not line.startswith("templedb tutorial"):
            continue
        words = ["basics" if w == "<name>" else w for w in line.split()]
        assert _rejects(real_parser, " ".join(words)) is None, line
        checked += 1
    assert checked >= 2, "usage block no longer printed"


def test_every_tutorial_is_listed(capsys):
    """A tutorial that exists but is never named is unreachable."""
    TutorialCommands().list_tutorials(Namespace())
    out = capsys.readouterr().out
    for name in TutorialCommands.TUTORIALS:
        assert name in out
