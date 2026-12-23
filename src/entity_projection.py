#!/usr/bin/env python3
"""The entity-graph projection layer: one writer for `entities`/`relations`.

Every adapter, service and doctor check that puts a node or an edge into
the entity graph goes through this module. It owns five contracts and
nothing else — no argparse, no output formatting, no adapter-specific
reading of an authority's native tables.

    identity    A node is (kind, external_ref). An edge is
                (from_entity_id, kind, to_entity_id). Nothing else
                participates, and in particular `source_authority` does
                NOT: `entities` is UNIQUE(kind, external_ref), so two
                authorities naming the same ref collide into one row
                rather than coexisting. See `on_conflict_authority`.

    authority   `source_authority` names the chart a row was read out
                of. On insert it is always written. On conflict the
                caller declares a policy: ADOPT (the ingest adapters'
                historical behaviour — a later writer relabels the node)
                or PRESERVE (the claims mirror's — the first writer's
                authority is final). A relation's authority is
                insert-only under every policy; several adapters prune
                edges scoped by it, so a late relabel would move an edge
                out of its owner's prune scope and strand it.

    time        `observed_at` means last-CHANGED, not last-seen. A write
                that would change nothing is not performed at all. Per-
                authority freshness — the thing "last seen" was wanted
                for — lives in `ingestion_runs`, which is what
                `templedb summary` and `ingest history` read. Derivation
                time is not recorded here and never has been: `ingest`
                mostly projects TempleDB's own relational tables rather
                than re-reading the authority, so the moment a row was
                *derived* is the moment the ingest ran, and that is the
                `ingestion_runs` row.

    idempotency Re-projecting an unchanged graph is a no-op at the
                storage layer, not merely at the logical layer. This is
                load-bearing rather than tidy: `entities_sync_fleet_upd`
                fires on ANY update of a fleet-scoped row and upserts
                into `sync_entities`, a cr-sqlite table, so one no-op
                re-stamp costs four physical writes and ships a CRDT
                change to every peer. Measured before change detection
                landed (2026-10-31): 61,563 of 83,951 entities and
                58,541 of 92,618 relations all carried an `observed_at`
                inside the single minute of the last run.

    failure     `upsert_entity` / `upsert_relation` let the database
                refuse: a dangling endpoint is an adapter bug and the FK
                is the right place to catch it. `link()` is the lenient
                variant for side-channel writers (claim mirroring) whose
                endpoints legitimately may not exist yet — it drops the
                edge and returns `inserted=False`. Neither swallows a
                database error. Callers that must not fail on a graph
                write wrap the call, as `_mirror_to_graph` does.

Why it exists
-------------
There were three implementations of "write a node into the entity
graph":

  * `EntityCommands._upsert_entity` / `_upsert_relation`
    (src/cli/commands/entity.py) — change-detecting, scope from the kind
    table, adopts authority.
  * `claims_service._upsert_entity` — a copy, self-described as a "local
    mirror ... a service importing a CLI class would be the wrong
    direction". It re-stamped `observed_at` unconditionally and took
    `sync_scope` as a per-call argument.
  * `claims_service._link` — the edge half, an `ON CONFLICT DO UPDATE
    SET observed_at` that also re-stamped unconditionally.

The diagnosis in the copy's own comment was right — a service must not
import a CLI class — and the remedy was wrong: it duplicated the policy
instead of moving it below both. So the CLI half stopped amplifying
writes on 2026-10-31 and the service half kept doing it, and the
agreement between the two scope tables was maintained by a comment
("Registered in EntityCommands._SYNC_SCOPES so
machine_local_kinds_never_fleet_scope enforces it") rather than by code.

`EntityCommands._upsert_entity` and `claims_service._upsert_entity` both
survive as thin forwards: their signatures and return types are part of
other modules' and tests' expectations, and changing those is not what
this extraction is for.

See docs/ENTITY_PROJECTION.md for the layering diagram and the recipe
for adding an adapter; docs/ENTITY_GRAPH_DESIGN.md for the framing.
"""
import json
from typing import Any, Dict, NamedTuple, Optional

from logger import get_logger

logger = get_logger(__name__)


# ── authority-conflict policy ────────────────────────────────────────
#
# Named constants rather than a bool, because "True" at a call site
# would say nothing about which direction it means and this is the
# decision that produced the only authority flip in the graph's history
# (Machine/zMothership2, nix -> templedb, 2026-10-07).

ADOPT = 'adopt'
"""A later writer relabels the node's authority. Ingest adapters."""

PRESERVE = 'preserve'
"""The first writer's authority is final. Side-channel projectors that
upsert a node another adapter owns — the claims mirror creating the
`Commit` node that `ingest git` owns."""


# ── sync scope ───────────────────────────────────────────────────────

DEFAULT_SYNC_SCOPE = 'fleet'

SYNC_SCOPES: Dict[str, str] = {
    'Project':      'fleet',
    'Commit':       'fleet',
    'File':         'fleet',
    'Deployment':   'fleet',
    'Machine':      'fleet',
    'Generation':   'fleet',
    'AstBuild':     'fleet',
    'Report':       'fleet',
    'Decision':     'fleet',
    'EditIntent':   'fleet',
    'Symbol':       'machine-local',
    'ToolCall':     'machine-local',
    'AgentSession': 'machine-local',
    # A VCS session is keyed on (author, host, name) and owns trees
    # on one filesystem, so it cannot mean anything on another
    # machine.
    'Session':      'machine-local',
    # A checkout is a directory on one filesystem.
    'Checkout':     'machine-local',
    # Evidence rows projected by claims_service: a test run
    # happened on this machine, an invariant check ran against
    # this machine's database.
    'TestRun':        'machine-local',
    'InvariantCheck': 'machine-local',
    # A promoted agent finding (migration 166). Machine-local for the
    # same reason AgentSession is: it is keyed on a local
    # agent_sessions.id, which names a different conversation on every
    # peer. The CLAIM it supports stays fleet-scoped — the proposition
    # travels, the observation behind it does not.
    'AgentFinding':   'machine-local',
    # Nix store: default machine-local since per-machine.
    # Deployment references bump these implicitly at query time.
    'StorePath':    'machine-local',
    'Derivation':   'machine-local',
    # Physical file mirror locations (checkout, edit-workspace,
    # nix-store overlay) — each machine has its own filesystem
    # layout.
    'MirrorLocation': 'machine-local',
    # Claims are fleet-scoped by omission, i.e. via DEFAULT_SYNC_SCOPE:
    # a claim is a proposition about a revision, which means the same
    # thing on every machine. Its *evidence* is machine-local, which is
    # why the two are classified separately above.
}

MACHINE_LOCAL_KINDS = tuple(
    sorted(k for k, v in SYNC_SCOPES.items() if v == 'machine-local'))
"""Derived, not re-listed. `doctor entities` reads this to enforce that
no machine-local kind ever carries sync_scope='fleet'; it used to carry
its own five-element subset of the ten kinds classified here, so
Session, Checkout, TestRun, InvariantCheck and MirrorLocation were
classified but unenforced."""


def sync_scope_for(kind: Optional[str]) -> str:
    """The declared replication scope for a kind. Total — never raises.

    Adapters pass arbitrary kind strings and an unknown kind is not an
    error, it is a new kind whose author has not classified it yet.
    Defaulting to 'fleet' is the conservative reading (replicated,
    therefore visible to `doctor entities` on every peer) rather than
    the cheap one.
    """
    return SYNC_SCOPES.get(kind, DEFAULT_SYNC_SCOPE)


# ── results ──────────────────────────────────────────────────────────
#
# `inserted` and `changed` answer different questions and both have
# callers. Adapters count `inserted` into `ingestion_runs.entities_added`
# ("how much is new"); the write-amplification work cares about
# `changed` ("did this touch the disk"). An insert is both.

class EntityUpsert(NamedTuple):
    entity_id: Optional[int]
    inserted: bool
    changed: bool


class RelationUpsert(NamedTuple):
    relation_id: Optional[int]
    inserted: bool
    changed: bool


_DROPPED = RelationUpsert(None, False, False)


# ── writes ───────────────────────────────────────────────────────────

def upsert_entity(kind: str,
                  external_ref: str,
                  authority: str,
                  label: Optional[str] = None,
                  *,
                  on_conflict_authority: str = ADOPT) -> EntityUpsert:
    """Insert-or-refresh a node. Returns (entity_id, inserted, changed).

    `label=None` means "leave the label alone", matching the COALESCE in
    the UPDATE — so the change comparison is against what COALESCE would
    actually write, not against the argument. A caller that wants to
    clear a label has to do it in SQL; no caller has ever wanted to.

    `sync_scope` is set from `SYNC_SCOPES` on insert and never
    overwritten on update, which is what lets a manual override via SQL
    survive re-ingest.

    Nothing deletes or expires an entity by `observed_at` age — checked
    before the meaning was narrowed to last-changed. The two age-based
    sweeps (`graph gc`, `graph observations`) read `observations_archive`,
    whose trigger is itself guarded on a real value change, and every
    removal path (`forget`, `forget_authority`, `prune-orphans`) is
    explicit or orphan-based.
    """
    from db_utils import execute, query_one
    existing = query_one(
        "SELECT id, label, source_authority FROM entities "
        "WHERE kind=? AND external_ref=?",
        (kind, external_ref),
    )
    if existing:
        effective_label = existing['label'] if label is None else label
        effective_authority = (
            authority if on_conflict_authority == ADOPT
            else existing['source_authority'])
        if (effective_label == existing['label']
                and effective_authority == existing['source_authority']):
            return EntityUpsert(existing['id'], False, False)
        execute(
            """UPDATE entities SET label = COALESCE(?, label),
                                    observed_at = datetime('now'),
                                    source_authority = ?
                WHERE id = ?""",
            (label, effective_authority, existing['id']),
        )
        return EntityUpsert(existing['id'], False, True)
    new_id = execute(
        """INSERT INTO entities
               (kind, external_ref, source_authority, label, sync_scope)
             VALUES (?, ?, ?, ?, ?)""",
        (kind, external_ref, authority, label, sync_scope_for(kind)),
    )
    return EntityUpsert(new_id, True, True)


def upsert_relation(from_id: int,
                    kind: str,
                    to_id: int,
                    authority: str,
                    attributes: Optional[Any] = None,
                    *,
                    keep_attributes: bool = False) -> RelationUpsert:
    """Insert-or-refresh an edge. Returns (relation_id, inserted, changed).

    `attributes`, when given, is written on insert AND on refresh — an
    edge whose character changed must not keep the stale annotation, or
    the first ingest would pin it forever. Concretely: scip emits
    `{'type_only': True}` for an import that survives only as a type and
    `None` when a later runtime reference upgrades the same edge, and
    `no_import_cycles` reads that annotation. So **`attributes=None`
    clears**, and that is load-bearing rather than incidental.

    `keep_attributes=True` is the side-channel variant: refresh the edge
    without asserting anything about its annotation, for a writer that
    does not own it. Use `link()` rather than passing this by hand.

    An unresolvable endpoint raises (via the FK) rather than being
    dropped — see the module docstring's failure contract.
    """
    from db_utils import execute, query_one
    attrs_json = json.dumps(attributes) if attributes else None
    existing = query_one(
        """SELECT id, attributes_json FROM relations
            WHERE from_entity_id=? AND kind=? AND to_entity_id=?""",
        (from_id, kind, to_id),
    )
    if existing:
        if keep_attributes or attrs_json == existing['attributes_json']:
            return RelationUpsert(existing['id'], False, False)
        execute(
            """UPDATE relations
                  SET observed_at = datetime('now'),
                      attributes_json = ?
                WHERE id = ?""",
            (attrs_json, existing['id']),
        )
        return RelationUpsert(existing['id'], False, True)
    new_id = execute(
        """INSERT INTO relations
               (from_entity_id, kind, to_entity_id, source_authority,
                attributes_json)
             VALUES (?, ?, ?, ?, ?)""",
        (from_id, kind, to_id, authority, attrs_json),
    )
    return RelationUpsert(new_id, True, True)


def link(from_id: Optional[int],
         kind: str,
         to_id: Optional[int],
         authority: str = 'templedb') -> RelationUpsert:
    """Lenient edge write for side-channel projectors.

    Differs from `upsert_relation` in exactly two ways, both deliberate:
    an unresolved endpoint is dropped instead of raising, and an existing
    edge's `attributes_json` is left alone instead of being asserted.

    Dropping is the normal case on the claims path — a `Report` entity
    exists only if the reports adapter has run — and must stay silent,
    because claim mirroring is a side channel that may never fail the
    work that produced the evidence.
    """
    if not from_id or not to_id:
        return _DROPPED
    return upsert_relation(from_id, kind, to_id, authority,
                           keep_attributes=True)


# ── reads ────────────────────────────────────────────────────────────

def entity_id(kind: str, external_ref: str) -> Optional[int]:
    """The node's row id, or None if this (kind, ref) has never been
    projected. None is the answer, not an error: adapters use it to tell
    "another adapter owns this node and has not run" apart from "this
    node is mine to create"."""
    from db_utils import query_one
    row = query_one(
        "SELECT id FROM entities WHERE kind=? AND external_ref=?",
        (kind, external_ref),
    )
    return row['id'] if row else None


def commit_ref(commit_id: int) -> Optional[str]:
    """The `<slug>/<commit_hash>` external_ref for a vcs_commits row.

    The slug comes via `vcs_branches`, not via `vcs_commits.project_id`.
    The two columns can disagree — `commit_project_matches_branch_project`
    is the doctor check for exactly that — and resolving through the
    branch is what `ingest git` does, so every other projector must do
    the same or it silently creates a second node for one commit.
    """
    from db_utils import query_one
    row = query_one(
        """SELECT p.slug, c.commit_hash
             FROM vcs_commits c
             JOIN vcs_branches b ON b.id = c.branch_id
             JOIN projects p     ON p.id = b.project_id
            WHERE c.id = ?""",
        (commit_id,),
    )
    return f"{row['slug']}/{row['commit_hash']}" if row else None
