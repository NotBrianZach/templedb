#!/usr/bin/env python3
"""Incremental verification: reuse a verdict only when its inputs are unmoved.

The engine behind `templedb verify`. Semantics, the supported class and
every known limitation are documented in
`docs/INCREMENTAL_VERIFICATION.md`; this module is the implementation and
the registry.

The question this answers is narrow and mechanical:

    `doctor entities` re-ran 55 checks an hour ago and will re-run them
    in an hour. Which of those re-runs can be skipped *without* weakening
    what the system is entitled to say?

The answer is never "it ran recently". `ran_at` is a clock reading, not a
statement about state: a verdict from three minutes ago is already void
if a migration landed, and a verdict from three weeks ago is exactly
current if nothing the check reads has moved. So the axis is content, not
time — every reusable check declares a **footprint**, the footprint is
digested from the bytes and rows themselves, and a verdict is carried
forward only when that digest, the environment digest and the digest of
the check's own source all still match.

Two gates, and only one of them can license a skip
--------------------------------------------------

`--affected` seeds `impact_service` and asks which checks the change
implicates. That is the *attention* gate: it decides what the run is
about. It never licenses a skip, because `docs/IMPACT_ANALYSIS.md`
measures three of its edge kinds as incomplete, two severely, and a skip
grounded on an incomplete reachability walk is exactly the silent
false-negative this repo keeps paying for.

The **content gate** is what licenses a skip, and it does not consult
impact at all. When the two disagree — a check outside the affected set
whose inputs moved anyway — the disagreement is reported rather than
resolved, because it means either the impact walk missed an edge or
something else changed the state concurrently, and both are worth
seeing.

What makes a check supported
----------------------------

Three conditions, all of which have to hold:

1. **Its inputs are exactly enumerable.** Every byte and row the verdict
   depends on is named by a component. Under-declaring is the one
   failure mode that produces a wrong `ok`, so each footprint carries an
   `exactness` note arguing the case against the check's own source.
2. **The digest is strictly cheaper than the check.** Otherwise
   incremental verification is a slower way to get the same answer.
   `relations_reference_valid_entities` fails this: its input is both
   endpoint columns of all 173k relations plus every entity id, so
   digesting it costs more than the two anti-joins it would avoid.
3. **The verdict is a pure function of those inputs plus the declared
   environment.** No clock, no filesystem, no network, no process table.

Everything else is `UNSUPPORTED`, named with a reason, and always runs.
An unclassified check also always runs: the planner's default is to
compute, so forgetting to classify a new check costs time, never
correctness.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from logger import get_logger

logger = get_logger(__name__)


# Bumped by hand when a footprint declaration changes meaning in a way
# `code_digest` cannot observe — adding a component, widening a glob,
# raising a ceiling. Rows written under an older version stop matching
# instead of silently comparing a narrower input set to a wider one.
FOOTPRINT_VERSION = 1

# How long a matched observation stays reusable even with every digest
# unchanged. This is NOT a semantic requirement: if the footprint is
# exact, an unmoved digest means the verdict still holds however old it
# is. It is a hedge against the footprint being *wrong* — an
# under-declared input makes the digest blind to a real change, and a
# ceiling on reuse bounds how long such a blind spot can go unnoticed.
# Named `DEFAULT_MAX_AGE_SECONDS` rather than `TTL` for that reason:
# expiry here admits a possible mistake, it does not express one.
DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 3600


# ── component kinds ──────────────────────────────────────────────────
#
# `content` and `roster` are separated deliberately, and the separation
# is observable: editing README.md changes the content digest of the
# text-bearing components that include it and leaves every roster digest
# alone, while *adding* README.md changes the roster. A check that reads
# the set of tracked paths but not their bytes is therefore unaffected by
# an edit and affected by an addition, which is the truth and is what
# `nix_path_references_are_tracked` needs.
CONTENT = 'content'      # (path, content_hash) pairs — bytes matter
ROSTER = 'roster'        # (slug, path) tuples — existence matters
ROWS = 'rows'            # an exact projection of the rows a check reads
SCHEMA = 'schema'        # sqlite_master
ENV = 'env'              # not DB content: interpreter, resolved build

COMPONENT_KINDS = (CONTENT, ROSTER, ROWS, SCHEMA, ENV)


@dataclass(frozen=True)
class Component:
    """One enumerable input to a check.

    `sql` must carry an explicit ORDER BY. A digest over an unordered
    read is not a digest — SQLite promises no row order without one, so
    two runs over identical data can disagree and every check would
    report `inputs-changed` forever. `test_verification_service` asserts
    the ORDER BY over every declared component rather than trusting the
    author to remember.
    """
    key: str
    kind: str
    gloss: str
    sql: str = ''
    params: Tuple[Any, ...] = ()
    # Above this many rows the component is *undecidable* rather than
    # expensive: the digest would cost more than the check, so the
    # planner degrades to `component-undecidable` and runs. A ceiling
    # that silently truncated would be the one bug class this whole
    # module exists to avoid.
    ceiling: int = 20000


@dataclass(frozen=True)
class Footprint:
    """Everything one supported check reads, declared."""
    check_name: str
    components: Tuple[Component, ...]
    # Methods on EntityCommands whose source IS the predicate. Hashed
    # together, so editing the check or any helper it delegates to
    # invalidates every verdict it produced.
    code_symbols: Tuple[str, ...]
    # Repo-relative globs, slug-qualified (`templedb/src/*.py`), naming
    # the paths whose CONTENT this check reads. Used only by the
    # attention gate, never by the content gate.
    path_globs: Tuple[str, ...]
    # True when a component reads a projection that lags its authority —
    # the graph, refreshed by an hourly `ingest`. For such a check an
    # implicated path forces a run even with the digest unchanged,
    # because the digest is reading yesterday's projection of today's
    # file. This is the only case where the attention gate can force work
    # the content gate would not.
    graph_lag: bool = False
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS
    # The argument that the component list is EXACTLY this check's input.
    # Prose on purpose: it is a claim about the check's source that a
    # reader has to be able to check, and a boolean would hide it.
    exactness: str = ''


def _file_content_component(key: str, gloss: str, slug_clause: str,
                            like: str, params: Tuple[Any, ...],
                            ceiling: int = 20000) -> Component:
    """A (slug, path, content_hash) component over current tracked bytes.

    `content_blobs.hash_sha256` is the content address TempleDB already
    maintains, so this is a digest of digests and reads no blob text at
    all. The `cb.content_text IS NOT NULL` filter mirrors the checks'
    own queries: a blob stored only as `content_blob` is invisible to
    them, so including it here would make the digest move for a file the
    check cannot see.
    """
    return Component(
        key=key, kind=CONTENT, gloss=gloss, params=params, ceiling=ceiling,
        sql=f"""
            SELECT p.slug AS slug, pf.file_path AS path,
                   fc.content_hash AS content_hash
              FROM project_files pf
              JOIN projects p         ON p.id = pf.project_id
              JOIN file_contents fc   ON fc.file_id = pf.id
                                     AND fc.is_current = 1
              JOIN content_blobs cb   ON cb.hash_sha256 = fc.content_hash
             WHERE pf.status = 'active'
               AND pf.file_path LIKE '{like}'
               AND cb.content_text IS NOT NULL
               {slug_clause}
             ORDER BY p.slug, pf.file_path
        """)


# ── the supported class ──────────────────────────────────────────────

FOOTPRINTS: Dict[str, Footprint] = {}


def _declare(fp: Footprint) -> None:
    FOOTPRINTS[fp.check_name] = fp


_declare(Footprint(
    check_name='no_undefined_names',
    components=(
        _file_content_component(
            key='templedb-python-bytes',
            gloss="content hash of every active .py file in templedb",
            slug_clause="AND p.slug = 'templedb'",
            like='%.py', params=(), ceiling=5000),
        Component(key='interpreter', kind=ENV,
                  gloss="python implementation and version — `symtable` is "
                        "the compiler's own view of what binds, so a "
                        "different compiler can bind differently"),
    ),
    code_symbols=('_check_no_undefined_names', '_undefined_names_in',
                  # A constant, and part of the predicate: every name in
                  # it is one the check will NOT report. Leaving it out
                  # was an under-declaration — adding a name here changes
                  # the verdict and would not have changed the digest.
                  '_IMPLICIT_NAMES'),
    path_globs=('templedb/*.py',),
    exactness=(
        "The check selects (file_path, content_text) for templedb's active "
        "`%.py` files with a non-NULL content_text and folds each through "
        "`_undefined_names_in`, which calls `symtable.symtable(source, path)` "
        "and compares against `dir(builtins)`. Its inputs are therefore "
        "exactly: that path/text set, the interpreter's symtable semantics, "
        "and `dir(builtins)` — the last being a function of the interpreter. "
        "`content_hash` is sha256 of the stored bytes, so hashing the hashes "
        "addresses the text without reading it. The `_retired_impl` scope "
        "filter and `_IMPLICIT_NAMES` are constants inside the hashed source."
    ),
))

_declare(Footprint(
    check_name='nix_path_references_are_tracked',
    components=(
        _file_content_component(
            key='nix-bytes',
            gloss="content hash of every active .nix file in every project",
            slug_clause='', like='%.nix', params=(), ceiling=5000),
        Component(
            key='tracked-path-roster', kind=ROSTER,
            gloss="every active (slug, path) — existence only, not bytes",
            ceiling=50000,
            sql="""
                SELECT p.slug AS slug, pf.file_path AS path
                  FROM project_files pf
                  JOIN projects p ON p.id = pf.project_id
                 WHERE pf.status = 'active'
                 ORDER BY p.slug, pf.file_path
            """),
    ),
    code_symbols=('_check_nix_path_references_are_tracked',
                  '_nix_relative_references'),
    path_globs=('*/*.nix', '*.nix'),
    exactness=(
        "Two queries, mirrored one-for-one. The check reads .nix bodies to "
        "extract `./relative` references and the full active path roster to "
        "resolve them (including the `startswith(target + '/')` directory "
        "rule, which is a function of the roster alone). Nothing else is "
        "touched: `posixpath` is pure and the regex lives in the hashed "
        "source. Splitting bytes from roster is what makes an unrelated "
        "README *edit* reuse and a README *addition* recompute."
    ),
))

_declare(Footprint(
    check_name='no_import_cycles',
    components=(
        Component(
            key='file-import-edges', kind=ROWS, ceiling=50000,
            gloss="every non-type-only File→imports→File edge in the graph",
            sql="""
                SELECT e1.external_ref AS src, e2.external_ref AS dst
                  FROM relations r
                  JOIN entities e1 ON e1.id = r.from_entity_id
                  JOIN entities e2 ON e2.id = r.to_entity_id
                 WHERE r.kind = 'imports'
                   AND e1.kind = 'File'
                   AND e2.kind = 'File'
                   AND COALESCE(
                         json_extract(r.attributes_json, '$.type_only'),
                         0) != 1
                 ORDER BY e1.external_ref, e2.external_ref
            """),
    ),
    code_symbols=('_check_no_import_cycles',),
    path_globs=('*.py', '*.ts', '*.tsx', '*.js'),
    graph_lag=True,
    exactness=(
        "The component IS the check's own query with the projection "
        "narrowed to the two columns it uses; the DFS below it is pure. "
        "Exact with respect to the GRAPH, which is the honest scope: the "
        "graph is a projection refreshed by the hourly `python`/`scip` "
        "adapters, so an edited import is invisible here until `ingest` "
        "runs. That lag is why `graph_lag` is set — an implicated path "
        "forces a run rather than reusing a verdict about yesterday's "
        "projection."
    ),
))

_declare(Footprint(
    check_name='views_are_runnable',
    components=(
        Component(
            key='sqlite-master', kind=SCHEMA, ceiling=2000,
            gloss="every table and view definition in sqlite_master",
            sql="""
                SELECT type, name, COALESCE(sql, '') AS sql
                  FROM sqlite_master
                 WHERE type IN ('table', 'view')
                 ORDER BY type, name
            """),
    ),
    code_symbols=('_check_views_are_runnable',),
    path_globs=('templedb/migrations/*.sql',),
    exactness=(
        "`EXPLAIN SELECT * FROM <view> LIMIT 0` compiles the statement and "
        "reads no rows, so the verdict is a function of name resolution "
        "alone: which views exist, their bodies, and which tables and "
        "columns those bodies can resolve against. Both are in "
        "sqlite_master. Indexes are excluded on purpose — compilation "
        "succeeds or fails identically without them, and including them "
        "would make every `CREATE INDEX` migration invalidate a verdict "
        "it cannot change."
    ),
))

_declare(Footprint(
    check_name='report_impls_reference_valid_reports',
    components=(
        Component(
            key='report-impl-resolution', kind=ROWS, ceiling=20000,
            gloss="each report_implementations row with the reports and "
                  "projects rows it resolves to",
            sql="""
                SELECT ri.id AS id, ri.report_path AS report_path,
                       ri.project_slug AS project_slug,
                       r.id AS resolved, r.slug AS report_slug,
                       p.slug AS owner_slug
                  FROM report_implementations ri
                  LEFT JOIN reports r  ON r.id = ri.report_id
                  LEFT JOIN projects p ON p.id = r.project_id
                 ORDER BY ri.id
            """),
    ),
    code_symbols=('_check_report_impls_valid_report',),
    path_globs=(),
    exactness=(
        "The component is the check's own LEFT JOIN with the WHERE clause "
        "dropped, so it covers both the rows that violate and the rows that "
        "do not — necessary, because a row ceasing to violate is as much a "
        "change of verdict as one starting to. `report_path` is projected "
        "because it appears in the issue text, and the issue text is part "
        "of what a claim's evidence_hash fingerprints."
    ),
))

_declare(Footprint(
    check_name='report_impls_reference_valid_commits',
    components=(
        Component(
            key='report-impl-commits', kind=ROWS, ceiling=20000,
            gloss="each report_implementations.commit_hash and whether a "
                  "vcs_commits row carries it",
            sql="""
                SELECT ri.id AS id, ri.commit_hash AS commit_hash,
                       ri.report_path AS report_path,
                       c.id AS resolved
                  FROM report_implementations ri
                  LEFT JOIN vcs_commits c
                         ON c.commit_hash = ri.commit_hash
                 ORDER BY ri.id
            """),
    ),
    code_symbols=('_check_report_impls_valid_commit',),
    path_globs=(),
    exactness=(
        "Same shape as its sibling: the check's own join, unfiltered. The "
        "join is project-blind exactly as the check is — digesting a "
        "project-scoped resolution would make the digest disagree with the "
        "predicate, which is worse than inheriting the predicate's own "
        "looseness."
    ),
))


# ── the unsupported register ─────────────────────────────────────────
#
# Every check that is NOT incrementally verifiable, with the reason. The
# point of enumerating them is that "unsupported" should be a judgement
# on the record rather than an absence, so a reader can disagree with a
# specific line instead of wondering whether anyone looked.
#
# Reason codes:
#   reads-host       filesystem, process table, systemd, network or nix
#                    store state. Not content-addressable from the DB at
#                    all, and genuinely nondeterministic between two
#                    calls a second apart.
#   reads-clock      the verdict is a function of elapsed time: a budget,
#                    a recency window, an expiry. Reusing it is wrong by
#                    construction, because the input that moved is now.
#   digest-costlier  the input is a whole large table (or every table),
#                    so digesting it exceeds the cost of the check.
#   reads-code       reads the running interpreter's own module tree,
#                    which in dev mode is not the DB content the digest
#                    would address.
#   derived-wide     input spans many loosely-coupled tables whose exact
#                    projection has not been established. Supportable in
#                    principle; not claimed here, because an
#                    under-declared footprint is the one bug that
#                    produces a wrong `ok`.
UNSUPPORTED: Dict[str, Tuple[str, str]] = {
    'edit_intent_applied_to_valid_commit':
        ('derived-wide', 'edit_intents × vcs_commits × projects'),
    'every_edit_intent_has_entity':
        ('derived-wide', 'ingest-lag check over edit_intents and entities'),
    'every_commit_has_entity':
        ('derived-wide', 'ingest-lag check over vcs_commits and entities'),
    'relations_reference_valid_entities':
        ('digest-costlier', 'both endpoint columns of all relations plus '
                            'every entity id — the digest exceeds the two '
                            'anti-joins it would replace'),
    'every_tool_call_has_entity':
        ('digest-costlier', '92k ToolCall rows and their entities'),
    'every_generation_with_commit_has_relation':
        ('reads-host', 'nix_generations is refreshed by probing nix-store'),
    'every_deployment_has_entity':
        ('derived-wide', 'deployment_history × entities'),
    'fleet_machines_reconciled_within_7_days':
        ('reads-clock', 'a 7-day recency window'),
    'entity_counts_match_source_tables':
        ('digest-costlier', 'counts every source table and every entity kind'),
    'every_entity_has_sync_scope':
        ('digest-costlier', '163k entities, one column'),
    'machine_local_kinds_never_fleet_scope':
        ('digest-costlier', '163k entities, two columns'),
    'hygiene_no_untracked_dead_growth':
        ('reads-clock', 'a 30-day growth window over hygiene_snapshots'),
    'no_expired_active_sessions':
        ('reads-clock', 'session expiry is measured against now'),
    'deploy_stages_have_no_stale_runs':
        ('reads-clock', '"stale" is an age'),
    'working_state_references_valid_files':
        ('derived-wide', 'vcs_working_state × project_files'),
    'promoted_findings_are_reconciled':
        ('derived-wide', 'agent_finding_promotions × agent_session_sections'),
    'foreign_keys_hold':
        ('digest-costlier', 'PRAGMA foreign_key_check walks every table'),
    'checkout_matches_db':
        ('reads-host', 'hashes files on disk in every checkout'),
    'checkout_roles_are_unambiguous':
        ('reads-host', 'reads checkout directories and live sessions'),
    'exec_targets_are_executable':
        ('reads-host', 'stats ExecStart targets for the POSIX exec bit'),
    'wal_within_size_budget':
        ('reads-host', 'the size of the -wal file right now'),
    'offsite_backup_is_recent':
        ('reads-clock', 'a recency window, and it probes remote storage'),
    'local_backups_within_budget':
        ('reads-host', 'lists and sizes files in the backup directory'),
    'crsqlite_extension_loads':
        ('reads-host', 'tries to load a shared object'),
    'no_new_unmaintained_columns':
        ('digest-costlier', 'COUNT(DISTINCT col) over every column of every '
                            'table in the database — the check IS a '
                            'full-database scan, so its digest would be a '
                            'second one'),
    'deployed_build_matches_db':
        ('reads-host', 'resolves ~/.nix-profile and hashes what it finds'),
    'profile_matches_system_closure':
        ('reads-host', 'reads /run/current-system'),
    'long_lived_processes_match_installed_build':
        ('reads-host', 'walks /proc'),
    'checkout_files_are_mode_locked':
        ('reads-host', 'stats file modes'),
    'ingested_authorities_not_emptied':
        ('reads-clock', 'compares ingest counts across a time window'),
    'commit_hash_is_canonical':
        ('digest-costlier', 'every commit hash in the project'),
    'cli_help_is_populated':
        ('reads-code', 'builds the live argparse tree from the running '
                       'modules, which in dev mode are a workspace rather '
                       'than DB content'),
    'help_groups_cover_all_commands':
        ('reads-code', 'same live parser tree'),
    'generated_file_matches_generator':
        ('reads-host', 'parses configuration.nix on disk with tree-sitter, '
                       'and abstains when the grammar is missing'),
    'blob_refcount_is_accurate':
        ('digest-costlier', 'every blob and every reference to one'),
    'blob_orphans_within_budget':
        ('digest-costlier', 'the most expensive check in the suite (6.2s '
                            'mean) precisely because its input is every '
                            'blob; a digest over that input cannot be '
                            'cheaper'),
    'no_long_uncommitted_content':
        ('reads-clock', 'an uncommitted-for-N-hours grace period'),
    'baseline_rows_still_describe_reality':
        ('derived-wide', 'each baseline row names its own query'),
    'file_states_have_recoverable_content':
        ('digest-costlier', 'every vcs_file_states row against content_blobs'),
    'active_files_have_current_content':
        ('digest-costlier', 'every active project_files row'),
    'authority_claims_are_stable':
        ('derived-wide', 'entities × observations_archive authority history'),
    'machines_with_generations_are_registered':
        ('reads-host', 'nix_generations is a probe of nix-store'),
    'generation_log_covers_profile_links':
        ('reads-host', 'reads the profile symlink farm'),
    'health_verdict_describes_current_address':
        ('derived-wide', 'machine health rows and their address history'),
    'read_handoffs_are_acked':
        ('reads-clock', 'read-but-unacked is measured against now'),
    'active_sessions_have_live_processes':
        ('reads-host', 'probes the process table, with a 6h grace'),
    'branch_heads_are_published':
        ('derived-wide', 'branch heads against publish state'),
    'session_bases_are_not_self_owned':
        ('derived-wide', 'vcs_session_heads × vcs_commits ancestry'),
    'commit_project_matches_branch_project':
        ('derived-wide', 'vcs_commits × vcs_branches × projects'),
    'test_claims_rest_on_verified_runs':
        ('derived-wide', 'claims × claim_evidence × test_runs × '
                         'test_run_identity'),
}


# ── decisions ────────────────────────────────────────────────────────

RUN = 'run'
REUSE = 'reuse'

# Ordered by precedence. The planner evaluates every gate and reports the
# first that fires as `reason`, with the rest in `also`. Precedence is
# deliberately "most structural first": a reader seeing
# `unsupported-footprint` should not also have to wonder whether the
# inputs moved, because the question does not arise.
RUN_REASONS = (
    'unsupported-footprint',     # not in FOOTPRINTS
    'footprint-version-changed',
    'component-undecidable',     # a ceiling was exceeded, or a query failed
    'code-changed',              # the predicate's own source moved
    'environment-changed',
    'no-prior-observation',
    'inputs-changed',
    'prior-not-ok',              # last verdict was violated/error
    'observation-expired',
    'implicated-and-lagging',    # attention gate, graph_lag only
    'explicitly-selected',       # --check NAME
)

REASON_GLOSS = {
    'unsupported-footprint':
        "no declared footprint: the inputs are not exactly enumerable, so "
        "there is nothing to compare and the check must run",
    'footprint-version-changed':
        "the footprint declaration has changed since that observation, so "
        "its digest describes a different input set",
    'component-undecidable':
        "an input component could not be digested within its cost ceiling, "
        "so reuse would rest on an unmeasured input",
    'code-changed':
        "the check's own source has changed: a verdict is a function of the "
        "predicate as well as of the data",
    'environment-changed':
        "the declared environment moved under the verdict",
    'no-prior-observation':
        "nothing has ever been observed against these inputs",
    'inputs-changed':
        "the inputs moved",
    'prior-not-ok':
        "the last verdict against these inputs was not `ok`; a red result is "
        "re-observed rather than carried forward, since the point of asking "
        "again is to find out whether it was fixed",
    'observation-expired':
        "the matching observation is older than this footprint's reuse "
        "ceiling — a hedge against the footprint being wrong, not a claim "
        "that the inputs moved",
    'implicated-and-lagging':
        "implicated by the change, and this check reads a projection that "
        "lags its authority, so an unchanged digest may describe the state "
        "before the change was ingested",
    'explicitly-selected':
        "named on the command line",
}

REUSE_REASON = 'inputs-unchanged'
REUSE_GLOSS = ("every declared input, the environment and the check's own "
               "source are byte-identical to a prior `ok` observation")


@dataclass
class Decision:
    """What the planner decided about one check, and why."""
    check_name: str
    action: str
    reason: str
    supported: bool
    detail: str = ''
    also: List[str] = field(default_factory=list)
    input_digest: Optional[str] = None
    env_digest: Optional[str] = None
    code_digest: Optional[str] = None
    components: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    moved: List[str] = field(default_factory=list)
    prior: Optional[Dict[str, Any]] = None
    implicated_by: List[str] = field(default_factory=list)
    digest_ms: int = 0
    # Mean duration of this check over recorded history, so a plan can
    # state what reuse is worth without running anything.
    typical_ms: Optional[int] = None
    # Filled in by execute(); absent in plan mode, which is the whole
    # point of plan mode.
    status: Optional[str] = None
    issue_count: Optional[int] = None
    issues: List[str] = field(default_factory=list)
    ran_at: Optional[str] = None
    invariant_check_id: Optional[int] = None
    elapsed_ms: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'check': self.check_name,
            'action': self.action,
            'reason': self.reason,
            'reason_gloss': (REUSE_GLOSS if self.action == REUSE
                             else REASON_GLOSS.get(self.reason, '')),
            'supported': self.supported,
            'detail': self.detail,
            'also': self.also,
            'input_digest': self.input_digest,
            'env_digest': self.env_digest,
            'code_digest': self.code_digest,
            'components': self.components,
            'moved': self.moved,
            'prior': self.prior,
            'implicated_by': self.implicated_by,
            'digest_ms': self.digest_ms,
            'typical_ms': self.typical_ms,
            'status': self.status,
            'issue_count': self.issue_count,
            'issues': self.issues,
            'ran_at': self.ran_at,
            'invariant_check_id': self.invariant_check_id,
            'elapsed_ms': self.elapsed_ms,
        }


@dataclass
class Plan:
    decisions: List[Decision]
    affected: Dict[str, Any] = field(default_factory=dict)
    plan_ms: int = 0
    table_present: bool = True

    @property
    def to_run(self) -> List[Decision]:
        return [d for d in self.decisions if d.action == RUN]

    @property
    def to_reuse(self) -> List[Decision]:
        return [d for d in self.decisions if d.action == REUSE]

    def saved_ms(self) -> int:
        return sum(d.typical_ms or 0 for d in self.to_reuse)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'decisions': [d.to_dict() for d in self.decisions],
            'affected': self.affected,
            'plan_ms': self.plan_ms,
            'table_present': self.table_present,
            'counts': {
                'run': len(self.to_run),
                'reuse': len(self.to_reuse),
                'total': len(self.decisions),
            },
            'estimated_saved_ms': self.saved_ms(),
        }


# ── readiness ────────────────────────────────────────────────────────

def ready() -> bool:
    """True when migration 160 has been applied.

    Mirrors `claims_service.ready()`: the whole module degrades to
    "nothing is reusable" rather than raising, because a database that
    predates the migration is a normal state and an incremental verifier
    that crashes on it is worse than one that computes everything.
    """
    try:
        from db_utils import query_one
        return bool(query_one(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='verification_inputs'"))
    except Exception as exc:              # pragma: no cover - defensive
        logger.debug("verification_inputs probe failed: %s", exc)
        return False


# ── digests ──────────────────────────────────────────────────────────

def _hash_rows(rows: Sequence[Dict[str, Any]]) -> str:
    """Order-sensitive sha256 over a query result.

    Unit-separated and record-separated rather than JSON-dumped per row:
    the delimiters make `('a\\x1fb',)` and `('a', 'b')` distinct, which a
    naive concatenation would not, and a NULL is distinguished from the
    empty string by a sentinel rather than by both rendering as ''.
    """
    h = hashlib.sha256()
    for row in rows:
        for value in row.values():
            if value is None:
                h.update(b'\x00NULL')
            else:
                h.update(b'\x01')
                h.update(str(value).encode('utf-8', 'surrogatepass'))
            h.update(b'\x1f')
        h.update(b'\x1e')
    return h.hexdigest()


def environment_digest() -> Tuple[str, Dict[str, str]]:
    """Digest of the non-DB inputs a supported verdict can depend on.

    Only two entries, and both are claimed narrowly. The interpreter is
    here because `symtable` and `dir(builtins)` are the compiler's view
    rather than the DB's. The host is here because nothing stops the same
    database being read from two machines (it is replicated), and a
    verdict earned on one is not automatically earned on the other — the
    supported class happens to be host-independent today, but recording
    the host costs nothing and makes a future host-reading member safe by
    default rather than by review.
    """
    parts = {
        'interpreter': (f"{sys.implementation.name}-"
                        f"{sys.version_info.major}.{sys.version_info.minor}."
                        f"{sys.version_info.micro}"),
        'host': _host_name(),
    }
    h = hashlib.sha256()
    for key in sorted(parts):
        h.update(key.encode())
        h.update(b'=')
        h.update(parts[key].encode())
        h.update(b'\x1e')
    return h.hexdigest(), parts


def _host_name() -> str:
    try:
        return socket.gethostname()
    except Exception:                      # pragma: no cover - defensive
        return 'unknown'


def code_digest(footprint: Footprint) -> Tuple[Optional[str], Optional[str]]:
    """sha256 over the source of the check and every helper it declares.

    Returns (digest, error). A digest that cannot be taken is an error,
    never a pass: an unreadable predicate means we cannot tell whether
    the verdict we hold was produced by the code now in front of us.

    Reads the CLASS attribute rather than a bound method so no
    `EntityCommands` instance (and no database connection) is needed, and
    so this works in plan mode.
    """
    import inspect
    try:
        from cli.commands.entity import EntityCommands
    except Exception as exc:
        return None, f"cannot import the check roster: {exc}"
    h = hashlib.sha256()
    for symbol in footprint.code_symbols:
        attr = getattr(EntityCommands, symbol, None)
        if attr is None:
            return None, f"declared code symbol {symbol!r} does not exist"
        try:
            src = inspect.getsource(attr)
        except (OSError, TypeError):
            # A constant, not a callable. `_undefined_names_in` compares
            # against `_IMPLICIT_NAMES`, so that frozenset is part of the
            # predicate every bit as much as the function body is, and
            # `getsource` cannot see a value. Hashing `repr` covers it.
            # Sorted for a set, because set iteration order is not
            # stable across interpreter runs and an unsorted repr would
            # make the digest move for no reason.
            try:
                if isinstance(attr, (set, frozenset)):
                    src = repr(sorted(attr))
                else:
                    src = repr(attr)
            except Exception as exc:       # pragma: no cover - defensive
                return None, f"no source or repr for {symbol!r}: {exc}"
        h.update(symbol.encode())
        h.update(b'\x1e')
        h.update(src.encode('utf-8', 'surrogatepass'))
        h.update(b'\x1d')
    return h.hexdigest(), None


def component_digest(component: Component) -> Dict[str, Any]:
    """Digest one component. Never raises; failure is a reported state."""
    out: Dict[str, Any] = {
        'key': component.key, 'kind': component.kind,
        'gloss': component.gloss, 'digest': None, 'rows': None,
        'error': None, 'ms': 0,
    }
    t0 = time.perf_counter()
    if component.kind == ENV:
        # Environment components carry no SQL: their value is the
        # environment digest, which is compared separately. Recording
        # them here keeps `--explain` able to say which environment
        # facts a given check actually depends on.
        _, parts = environment_digest()
        out['digest'] = hashlib.sha256(
            json.dumps(parts, sort_keys=True).encode()).hexdigest()
        out['rows'] = len(parts)
        out['ms'] = int((time.perf_counter() - t0) * 1000)
        return out
    from db_utils import query_all
    try:
        # Ceiling + 1, so "exactly at the ceiling" and "over it" stay
        # distinguishable — the same trick impact uses for fan-out.
        rows = query_all(
            f"SELECT * FROM ({component.sql}) LIMIT {component.ceiling + 1}",
            component.params)
    except Exception as exc:
        out['error'] = f"query failed: {exc}"
        out['ms'] = int((time.perf_counter() - t0) * 1000)
        return out
    if len(rows) > component.ceiling:
        out['error'] = (f"over the {component.ceiling}-row ceiling; "
                        f"digesting this component would cost more than "
                        f"running the check")
        out['rows'] = len(rows)
        out['ms'] = int((time.perf_counter() - t0) * 1000)
        return out
    out['rows'] = len(rows)
    out['digest'] = _hash_rows(rows)
    out['ms'] = int((time.perf_counter() - t0) * 1000)
    return out


def input_digest(footprint: Footprint) -> Tuple[Optional[str],
                                                Dict[str, Dict[str, Any]],
                                                int]:
    """(digest, per-component detail, ms). Digest is None if any failed."""
    t0 = time.perf_counter()
    detail: Dict[str, Dict[str, Any]] = {}
    failed = False
    h = hashlib.sha256()
    for component in footprint.components:
        got = component_digest(component)
        detail[component.key] = got
        if got['digest'] is None:
            failed = True
            continue
        h.update(component.key.encode())
        h.update(b'=')
        h.update(got['digest'].encode())
        h.update(b'\x1e')
    ms = int((time.perf_counter() - t0) * 1000)
    if failed:
        return None, detail, ms
    return h.hexdigest(), detail, ms


# ── prior observations ───────────────────────────────────────────────

def last_matching_observation(check_name: str, inp: str, env: str,
                              code: str) -> Optional[Dict[str, Any]]:
    """The newest COMPUTED row whose digests and footprint version match.

    `execution='computed'` is the load-bearing filter. A reused row
    records a decision, not an observation, so chaining reuse off reuse
    would let one real measurement support an unbounded chain of
    verdicts whose age nothing bounds. Every reuse points at the
    observation itself.

    `footprint_version` belongs in the WHERE clause and not in a
    post-match check, which is how the first version of this had it: the
    `footprint-version-changed` branch in `_decide` only runs when
    nothing matched, so with the filter missing a row written under an
    older declaration matched happily and the branch was unreachable.
    The column exists precisely to stop a narrower input set from being
    compared against a wider one, and leaving it out of the lookup
    disabled the whole mechanism while the code still read as if it
    worked. Caught by
    `test_a_changed_footprint_version_invalidates_the_verdict`.
    """
    if not ready():
        return None
    from db_utils import query_one
    return query_one(
        """SELECT vi.id, vi.invariant_check_id, vi.status, vi.issue_count,
                  vi.decided_at, vi.footprint_version, vi.host_name,
                  ic.ran_at, ic.duration_ms, ic.sample_issues_json
             FROM verification_inputs vi
             LEFT JOIN invariant_checks ic ON ic.id = vi.invariant_check_id
            WHERE vi.check_name = ?
              AND vi.input_digest = ?
              AND vi.env_digest = ?
              AND vi.code_digest = ?
              AND vi.footprint_version = ?
              AND vi.execution = 'computed'
            ORDER BY vi.id DESC
            LIMIT 1""",
        (check_name, inp, env, code, FOOTPRINT_VERSION))


def last_observation_any_inputs(check_name: str) -> Optional[Dict[str, Any]]:
    """The newest computed row for this check, whatever it ran against.

    Used only to explain an `inputs-changed` decision: naming which
    component moved needs the digests of the run we are NOT reusing.
    """
    if not ready():
        return None
    from db_utils import query_one
    return query_one(
        """SELECT id, input_digest, env_digest, code_digest,
                  components_json, status, issue_count, decided_at,
                  footprint_version, invariant_check_id
             FROM verification_inputs
            WHERE check_name = ? AND execution = 'computed'
            ORDER BY id DESC LIMIT 1""",
        (check_name,))


def typical_duration_ms(check_name: str) -> Optional[int]:
    """Mean recorded duration, so a plan can price reuse without running.

    Deliberately over the last 50 observations rather than all of them:
    the point is what this check costs *now*, and
    `blob_orphans_within_budget` has grown by an order of magnitude over
    the history in the table.
    """
    from db_utils import query_one
    row = query_one(
        """SELECT AVG(duration_ms) AS avg_ms FROM (
               SELECT duration_ms FROM invariant_checks
                WHERE check_name = ? AND duration_ms IS NOT NULL
                ORDER BY id DESC LIMIT 50)""",
        (check_name,))
    if not row or row['avg_ms'] is None:
        return None
    return int(row['avg_ms'])


def _age_seconds(stamp: Optional[str]) -> Optional[float]:
    if not stamp:
        return None
    from datetime import datetime, timezone
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            then = datetime.strptime(stamp[:19], fmt).replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
        return (datetime.now(timezone.utc) - then).total_seconds()
    return None


# ── the attention gate ───────────────────────────────────────────────

def affected_paths(slug: str, paths: Sequence[str] = (),
                   diff: Optional[str] = None,
                   depth: int = 3, node_budget: int = 400
                   ) -> Dict[str, Any]:
    """Expand a change into the set of paths it implicates, via impact.

    Only the `code` and `history` layers are walked, and bridges are off:
    the question here is "which tracked paths does this reach", and the
    deploy/evidence/report layers answer a different one at a cost this
    gate cannot justify. The result is reported with impact's own gap
    codes attached, because a reader has to be able to see that the
    answer is a lower bound.

    Returns a dict even on failure — a gate that raised would make a
    seed typo look like "nothing is affected".
    """
    from services import impact_service as imp

    out: Dict[str, Any] = {
        'requested': list(paths), 'diff': diff,
        'seeds': [], 'paths': [], 'symbols': 0, 'gaps': [],
        'notes': [], 'ms': 0, 'walks': 0,
    }
    t0 = time.perf_counter()
    seed_paths = list(paths)
    if diff:
        try:
            changed, notes = imp.changed_paths(slug, diff)
            out['notes'].extend(notes)
            seed_paths.extend(changed)
            if not changed:
                out['notes'].append(
                    f"no tracked file in {diff} differs from the DB snapshot")
        except Exception as exc:
            out['notes'].append(f"--diff could not be read: {exc}")

    found: set = set()
    gaps: set = set()
    symbols = 0
    for path in seed_paths:
        found.add(f"{slug}/{path.lstrip('./')}")
        try:
            result = imp.analyze(slug, path=path, depth=depth,
                                 node_budget=node_budget,
                                 layers=('code', 'history'), bridges=False)
        except Exception as exc:
            out['notes'].append(f"impact walk for {path} failed: {exc}")
            out['walks'] += 1
            continue
        out['walks'] += 1
        for seed in result.seeds:
            out['seeds'].append({'ref': seed.qualified, 'exists': seed.exists,
                                 'note': seed.note})
        for node in result.nodes:
            if node.kind == 'File':
                found.add(node.ref)
            elif node.kind == 'Symbol':
                symbols += 1
                # A Symbol ref is `<slug>:<file>:<name>`; the file it is
                # declared in is the thing a path footprint can match.
                bits = node.ref.split(':')
                if len(bits) >= 2:
                    found.add(f"{bits[0]}/{bits[1]}")
        for gap in result.gaps:
            gaps.add(gap.code)
    out['paths'] = sorted(found)
    out['symbols'] = symbols
    out['gaps'] = sorted(gaps)
    out['ms'] = int((time.perf_counter() - t0) * 1000)
    return out


def implicated(footprint: Footprint, paths: Sequence[str]) -> List[str]:
    """Which affected paths this check's declared globs match.

    Paths are slug-qualified (`templedb/src/foo.py`), which is the form
    both `impact`'s File refs and `_file_content_component` use, so a
    glob can scope itself to one project (`templedb/*.py`) or to all of
    them (`*.nix`). `fnmatch` treats `*` as matching `/` as well, which
    is what makes `templedb/*.py` reach `templedb/src/cli/foo.py`
    without a recursive pattern.
    """
    hits = []
    for path in paths:
        if any(fnmatch.fnmatch(path, glob) for glob in footprint.path_globs):
            hits.append(path)
    return hits


# ── planning ─────────────────────────────────────────────────────────

def check_names() -> List[str]:
    """The live roster, from the code that owns it."""
    from cli.commands.entity import EntityCommands
    return list(EntityCommands().CHECK_NAMES)


def plan(slug: str = 'templedb', *,
         only: Sequence[str] = (),
         affected: Optional[Dict[str, Any]] = None,
         force: bool = False) -> Plan:
    """Decide run-vs-reuse for every check. Executes no check.

    Plan mode is not a dry run of execution — it is a different
    computation that stops before the predicate. The digests ARE
    computed (that is the decision), the checks are not. The separation
    is what makes `--plan` safe to run against a busy database: nothing
    here writes, nothing probes a host, nothing takes a lock it would not
    take for a read.
    """
    t0 = time.perf_counter()
    roster = check_names()
    selected = [n for n in roster if not only or n in only]
    table = ready()
    affected_paths_list = (affected or {}).get('paths') or []

    decisions: List[Decision] = []
    # Whether an affected set was ASKED for, which is not the same as
    # whether it is non-empty. Without the distinction the "NOT
    # implicated by the affected set" note fires on every run, including
    # runs with no seed — asserting that the impact walk missed
    # something when no impact walk happened.
    asked_for_affected = affected is not None
    for name in selected:
        decisions.append(_decide(
            name, affected_paths_list,
            explicitly_selected=bool(only) and name in only,
            force=force, table_present=table,
            asked_for_affected=asked_for_affected))
    return Plan(decisions=decisions, affected=affected or {},
                plan_ms=int((time.perf_counter() - t0) * 1000),
                table_present=table)


def _decide(name: str, affected_list: Sequence[str],
            *, explicitly_selected: bool, force: bool,
            table_present: bool,
            asked_for_affected: bool = False) -> Decision:
    footprint = FOOTPRINTS.get(name)
    typical = typical_duration_ms(name)

    if footprint is None:
        code, gloss = UNSUPPORTED.get(
            name, ('derived-wide', 'not yet classified'))
        return Decision(
            check_name=name, action=RUN, reason='unsupported-footprint',
            supported=False, typical_ms=typical,
            detail=f"[{code}] {gloss}")

    hits = implicated(footprint, affected_list)
    reasons: List[str] = []

    inp, components, digest_ms = input_digest(footprint)
    code, code_err = code_digest(footprint)
    env, env_parts = environment_digest()

    d = Decision(check_name=name, action=RUN, reason='', supported=True,
                 input_digest=inp, env_digest=env, code_digest=code,
                 components=components, implicated_by=hits,
                 digest_ms=digest_ms, typical_ms=typical)

    if not table_present:
        d.reason = 'no-prior-observation'
        d.detail = ("migration 160 is not applied, so no inputs have ever "
                    "been recorded; everything computes")
        return d

    if code is None:
        d.reason = 'code-changed'
        d.detail = code_err or 'the check source could not be read'
        return d

    if inp is None:
        broken = [c['key'] for c in components.values() if c['digest'] is None]
        d.reason = 'component-undecidable'
        d.detail = '; '.join(
            f"{components[k]['key']}: {components[k]['error']}" for k in broken)
        return d

    if explicitly_selected and force:
        d.reason = 'explicitly-selected'
        d.detail = "--force with an explicit --check always recomputes"
        return d

    match = last_matching_observation(name, inp, env, code)
    if match is None:
        prior = last_observation_any_inputs(name)
        d.prior = prior
        if prior is None:
            d.reason = 'no-prior-observation'
            d.detail = ("no run of this check has ever recorded its inputs; "
                        "the first run under `verify` establishes the "
                        "baseline")
            return d
        if (prior['footprint_version'] or 0) != FOOTPRINT_VERSION:
            d.reason = 'footprint-version-changed'
            d.detail = (f"last observation was taken under footprint version "
                        f"{prior['footprint_version']}, this is "
                        f"{FOOTPRINT_VERSION}")
            return d
        if prior['code_digest'] != code:
            d.reason = 'code-changed'
            d.detail = (f"{', '.join(footprint.code_symbols)} — source digest "
                        f"{(prior['code_digest'] or '')[:12]} → {code[:12]}")
            return d
        if prior['env_digest'] != env:
            d.reason = 'environment-changed'
            d.detail = (f"environment digest "
                        f"{(prior['env_digest'] or '')[:12]} → {env[:12]} "
                        f"({', '.join(f'{k}={v}' for k, v in sorted(env_parts.items()))})")
            return d
        d.reason = 'inputs-changed'
        d.moved = _moved_components(prior, components)
        d.detail = (("moved: " + ', '.join(d.moved)) if d.moved
                    else "the combined input digest moved but no single "
                         "component did, which should be impossible — "
                         "treat as a defect in this module")
        if hits:
            d.also.append(f"implicated by {len(hits)} affected path(s)")
        elif asked_for_affected:
            d.also.append(
                "NOT implicated by the affected set: either the impact walk "
                "missed an edge or something else changed this state "
                "concurrently")
        return d

    # A match exists. Everything from here is a reason to decline it.
    d.prior = dict(match)
    if match['status'] != 'ok':
        d.reason = 'prior-not-ok'
        d.detail = (f"the matching observation (#{match['invariant_check_id']}, "
                    f"{match['ran_at'] or match['decided_at']}) was "
                    f"{match['status']} with {match['issue_count']} issue(s)")
        return d

    age = _age_seconds(match['ran_at'] or match['decided_at'])
    if age is not None and age > footprint.max_age_seconds:
        d.reason = 'observation-expired'
        d.detail = (f"matching observation is {int(age // 3600)}h old, "
                    f"ceiling {footprint.max_age_seconds // 3600}h")
        return d

    if hits and footprint.graph_lag:
        d.reason = 'implicated-and-lagging'
        d.detail = (f"{len(hits)} affected path(s) match "
                    f"{', '.join(footprint.path_globs)}, and this check reads "
                    f"a graph projection refreshed by `ingest`")
        return d

    if explicitly_selected and force:          # pragma: no cover - early exit
        d.reason = 'explicitly-selected'
        return d

    d.action = REUSE
    d.reason = REUSE_REASON
    d.status = match['status']
    d.issue_count = match['issue_count']
    d.ran_at = match['ran_at'] or match['decided_at']
    d.invariant_check_id = match['invariant_check_id']
    d.detail = (f"carried forward from observation "
                f"#{match['invariant_check_id']} at {d.ran_at}")
    if hits:
        d.also.append(
            f"implicated by {len(hits)} affected path(s), but every declared "
            f"input is unmoved — the change did not reach what this check "
            f"reads")
    return d


def _moved_components(prior: Dict[str, Any],
                      now: Dict[str, Dict[str, Any]]) -> List[str]:
    """Component keys whose digest differs from the prior observation."""
    try:
        before = json.loads(prior.get('components_json') or '{}')
    except (TypeError, ValueError):
        return []
    moved = []
    for key, got in sorted(now.items()):
        was = (before.get(key) or {}).get('digest')
        if was != got.get('digest'):
            moved.append(key)
    return moved


# ── execution ────────────────────────────────────────────────────────

def execute(plan_obj: Plan, *, record: bool = True) -> Plan:
    """Run every `run` decision; record what every decision concluded.

    A computed check goes through `EntityCommands._record_check_result`,
    the same seam `doctor entities` uses, so a verdict reached here is
    indistinguishable from one reached there — same `invariant_checks`
    row, same claim assertion, same reconciliation episode. That is a
    correctness requirement, not tidiness: if `verify` recorded results
    its own way, the comparison against full verification would be
    comparing two different systems.

    A reused decision records a `verification_inputs` row with
    `execution='reused'` and writes NOTHING else. No `invariant_checks`
    row, no claim, no reconciliation — nothing was observed.
    """
    from cli.commands.entity import EntityCommands

    ec = EntityCommands()
    by_name = dict(ec._checks())
    claim_scope = ec._claim_scope()

    for d in plan_obj.decisions:
        if d.action == REUSE:
            if record:
                _record_decision(d, execution='reused')
            continue
        fn = by_name.get(d.check_name)
        if fn is None:                     # pragma: no cover - defensive
            d.status = 'error'
            d.detail += "; no such check in the roster"
            continue
        t0 = time.monotonic()
        try:
            issues = fn()
            status = 'ok' if not issues else 'violated'
            note = None
        except Exception as exc:
            issues, status, note = [], 'error', str(exc)
        elapsed = int((time.monotonic() - t0) * 1000)
        d.status = status
        d.issues = [str(i) for i in issues[:20]]
        d.issue_count = len(issues)
        d.elapsed_ms = elapsed
        if record:
            d.invariant_check_id = ec._record_check_result(
                d.check_name, status, issues, note, elapsed, claim_scope)
            _record_decision(d, execution='computed')
    return plan_obj


def _record_decision(d: Decision, *, execution: str) -> None:
    """Append one `verification_inputs` row. Best-effort by design.

    `verify` is a diagnostic surface like `doctor`: failing to record the
    bookkeeping must not change the verdict it reports. Logged at warning
    rather than debug for the reason `_assert_invariant_claim` gives for
    the same choice — a recording path that silently stops is invisible
    work.
    """
    if not ready() or not d.supported or d.input_digest is None:
        return
    try:
        from db_utils import execute as db_execute
        db_execute(
            """INSERT INTO verification_inputs
                   (check_name, invariant_check_id, input_digest,
                    components_json, env_digest, code_digest,
                    footprint_version, status, issue_count, execution,
                    reused_from, digest_ms, host_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (d.check_name,
             d.invariant_check_id if execution == 'computed' else None,
             d.input_digest, json.dumps(d.components, sort_keys=True,
                                        default=str),
             d.env_digest, d.code_digest, FOOTPRINT_VERSION,
             d.status or 'error', d.issue_count or 0, execution,
             (d.prior or {}).get('id') if execution == 'reused' else None,
             d.digest_ms, _host_name()))
    except Exception as exc:
        logger.warning("verification_inputs row not recorded for %s: %s",
                       d.check_name, exc)


# ── claim staleness ──────────────────────────────────────────────────
#
# `claims list` answers "does this claim still cover HEAD" — a question
# about revisions. This answers a different one: "are the inputs the
# claim's evidence was observed against still the inputs that are there".
# A claim can cover HEAD and be input-stale (the revision has not moved
# but a `file set` has), and can be input-current while covering nothing
# (two commits later, same inputs). Neither implies the other, which is
# why this is a separate verdict rather than a column on the old one.

STALENESS = ('stale', 'current', 'unknown', 'defeated', 'out-of-scope')

STALENESS_GLOSS = {
    'stale': "the inputs this claim's evidence was observed against have "
             "moved; the claim has not been re-observed since",
    'current': "every declared input is byte-identical to what the "
               "supporting observation saw",
    'unknown': "no input digest was ever recorded for the supporting "
               "observation, or the check has no declared footprint — this "
               "is NOT the same as current",
    'defeated': "the claim already carries undercutting evidence; its "
                "inputs are not the live question",
    'out-of-scope': "not a doctor-invariant claim, so this command has "
                    "nothing to say about it",
}


def stale_claims(project_slug: str, limit: int = 500) -> Dict[str, Any]:
    """Per-claim input staleness for `doctor-invariant` claims.

    Every claim in scope gets exactly one of `STALENESS`, and `unknown`
    is a first-class answer for the same reason
    CLAIMS_AND_WARRANTS.md makes `unverifiable` one: "we never recorded
    the inputs" and "the inputs are unchanged" must never be the same
    answer. A claim resting on an observation older than migration 160
    is `unknown`, permanently, until the check is computed again under
    `verify`.
    """
    from db_utils import query_all
    out: Dict[str, Any] = {
        'project': project_slug, 'claims': [], 'counts': {},
        'table_present': ready(), 'out_of_scope': 0,
    }
    rows = query_all(
        """SELECT c.id, c.statement, c.warrant_kind, c.created_at,
                  c.updated_at,
                  substr(vc.commit_hash, 1, 12) AS revision,
                  (SELECT COUNT(*) FROM claim_evidence ce
                    WHERE ce.claim_id = c.id
                      AND ce.role = 'undercuts') AS undercutting,
                  (SELECT ce.evidence_ref FROM claim_evidence ce
                    WHERE ce.claim_id = c.id
                      AND ce.role = 'supports'
                      AND ce.evidence_kind = 'InvariantCheck'
                    ORDER BY ce.id DESC LIMIT 1) AS check_ref
             FROM claims c
             JOIN projects p    ON p.id = c.project_id
             JOIN vcs_commits vc ON vc.id = c.commit_id
            WHERE p.slug = ?
            ORDER BY c.id DESC
            LIMIT ?""", (project_slug, limit)) or []

    # Digests are computed once per check, not once per claim: doctor
    # asserts one claim per invariant per commit, so a project with 2,500
    # claims holds only ~55 distinct checks and digesting per claim would
    # repeat the same read fifty times.
    digest_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    component_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
    try:
        roster = set(check_names())
    except Exception:                      # pragma: no cover - defensive
        roster = set()

    for row in rows:
        if row['warrant_kind'] != 'doctor-invariant':
            out['out_of_scope'] += 1
            continue
        name = _check_name_from_statement(row['statement'])
        entry = {
            'claim_id': row['id'], 'statement': row['statement'],
            'check': name, 'revision': row['revision'],
            'created_at': row['created_at'], 'updated_at': row['updated_at'],
            'verdict': 'unknown', 'why': '', 'moved': [],
            'observation': row['check_ref'],
        }
        if row['undercutting']:
            entry['verdict'] = 'defeated'
            entry['why'] = (f"{row['undercutting']} undercutting "
                            f"observation(s) already attached")
            out['claims'].append(entry)
            continue
        footprint = FOOTPRINTS.get(name) if name else None
        if footprint is None:
            if name in UNSUPPORTED:
                why = (f"{name} has no declared footprint: "
                       f"[{UNSUPPORTED[name][0]}] {UNSUPPORTED[name][1]}")
            elif name and name not in roster:
                # A claim can outlive the check that asserted it —
                # `symbol_refs_are_authority_disjoint` was retired by
                # migration 156 and its claims are still in the table.
                # "retired" and "unclassified" are different facts and
                # reporting them as one would make a renamed check look
                # like an oversight.
                why = (f"{name} is not in the current check roster — "
                       f"retired or renamed, so there is no predicate left "
                       f"to re-observe these inputs against")
            else:
                why = (f"{name or 'the check'} has no declared footprint "
                       f"and is not classified in UNSUPPORTED — a new check "
                       f"that nobody has judged yet")
            entry['why'] = why
            out['claims'].append(entry)
            continue
        if not row['check_ref']:
            entry['why'] = "no InvariantCheck evidence row to compare against"
            out['claims'].append(entry)
            continue
        recorded = _recorded_inputs_for_observation(row['check_ref'])
        if recorded is None:
            entry['why'] = (f"observation #{row['check_ref']} predates "
                            f"migration 160 or was produced by `doctor "
                            f"entities`, which records no input digest")
            out['claims'].append(entry)
            continue
        if name not in digest_cache:
            inp, components, _ms = input_digest(footprint)
            code, _err = code_digest(footprint)
            digest_cache[name] = (inp, code)
            component_cache[name] = components
        inp, code = digest_cache[name]
        if inp is None:
            entry['why'] = ("an input component is undecidable right now, so "
                            "staleness cannot be determined")
            out['claims'].append(entry)
            continue
        if recorded['input_digest'] == inp and recorded['code_digest'] == code:
            entry['verdict'] = 'current'
            entry['why'] = (f"input digest {inp[:12]} unchanged since "
                            f"observation #{row['check_ref']}")
        else:
            entry['verdict'] = 'stale'
            entry['moved'] = _moved_components(
                recorded, component_cache.get(name) or {})
            if recorded['code_digest'] != code:
                entry['moved'].append('<check source>')
            entry['why'] = (f"input digest {recorded['input_digest'][:12]} → "
                            f"{inp[:12]}")
        out['claims'].append(entry)

    counts: Dict[str, int] = {}
    for entry in out['claims']:
        counts[entry['verdict']] = counts.get(entry['verdict'], 0) + 1
    out['counts'] = counts
    return out


def _check_name_from_statement(statement: str) -> Optional[str]:
    """`invariant <name> holds` → `<name>`.

    Parsed rather than stored because that string is the only link
    `_assert_invariant_claim` leaves between a claim and the check that
    asserted it. Recording the check name on the claim would be the
    better fix; it is a schema change to `claims` and is listed as a
    limitation rather than smuggled in here.
    """
    if not statement:
        return None
    parts = statement.split()
    if len(parts) == 3 and parts[0] == 'invariant' and parts[2] == 'holds':
        return parts[1]
    return None


def _recorded_inputs_for_observation(check_ref: str
                                     ) -> Optional[Dict[str, Any]]:
    if not ready():
        return None
    try:
        check_id = int(check_ref)
    except (TypeError, ValueError):
        return None
    from db_utils import query_one
    return query_one(
        """SELECT input_digest, env_digest, code_digest, components_json,
                  footprint_version, decided_at
             FROM verification_inputs
            WHERE invariant_check_id = ? AND execution = 'computed'
            ORDER BY id DESC LIMIT 1""", (check_id,))
