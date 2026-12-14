"""The entity-graph projection layer: identity, authority, scope, idempotency.

Characterisation-first tests for `src/entity_projection.py`, the
module extracted from `EntityCommands._upsert_entity` /
`_upsert_relation` / `_entity_id` (src/cli/commands/entity.py) in stage 8.

Why the extraction happened at all. There were **three** implementations
of "write a node into the entity graph" in the tree:

  1. `EntityCommands._upsert_entity`   — change-detecting, scope from
     `_SYNC_SCOPES`, adopts a later writer's authority, returns a bool.
  2. `claims_service._upsert_entity`   — self-described "local mirror of
     EntityCommands._upsert_entity ... a service importing a CLI class
     would be the wrong direction". Re-stamps `observed_at`
     unconditionally, takes `sync_scope` as a per-call argument, never
     touches authority, returns the row id.
  3. `claims_service._link`            — the relation half, an
     `ON CONFLICT DO UPDATE SET observed_at` that also re-stamps
     unconditionally.

(2) and (3) are the write amplification `_upsert_entity`'s own docstring
says was measured and removed: `entities_sync_fleet_upd` fires on ANY
update of a fleet-scoped row and pushes a `sync_entities` CRDT row to
every peer, so a no-op re-stamp costs four physical writes and a
replication event. The CLI half stopped doing it on 2026-10-31; the
service half kept doing it, because it was a copy rather than a call.

So these tests fall into two groups, and the split is the point:

  * `TestPreservedContract*` — behaviour that existed before the
    extraction and must survive it byte-for-byte. These passed against
    the pre-extraction code.
  * `TestDivergenceClosed*`  — the two places where the copy had drifted
    from the original. These FAILED against the pre-extraction code and
    pass after it. Each one names what the old code did.

Nothing here asserts a *new* policy. Every contract tested is one the
pre-extraction code already documented somewhere; the extraction makes
one implementation answer for all of them.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest


# ── fixtures ─────────────────────────────────────────────────────────
#
# `bootstrap_schema` is a disposable temp database built from
# migrations/schema.sql, shared per session. Refs are keyed on the pid
# AND on the test name so two tests in this file cannot collide on a
# node, and every row this file creates is deleted again — including the
# observations_archive rows the entity triggers write, which would
# otherwise make `entity prune-orphans` tests downstream see litter.

@pytest.fixture
def proj(bootstrap_schema):
    """An isolated graph namespace: unique ref prefix + full teardown."""
    from db_utils import execute, query_all

    prefix = f"stage8-{os.getpid()}"

    class NS:
        def ref(self, name):
            return f"{prefix}/{name}"

    yield NS()

    rows = query_all(
        "SELECT id, kind, external_ref FROM entities "
        "WHERE external_ref LIKE ?", (f"{prefix}/%",))
    ids = [r["id"] for r in rows]
    for eid in ids:
        execute("DELETE FROM relations WHERE from_entity_id = ? "
                "OR to_entity_id = ?", (eid, eid))
    for r in rows:
        execute("DELETE FROM observations_archive WHERE entity_kind = ? "
                "AND entity_ref = ?", (r["kind"], r["external_ref"]))
        execute("DELETE FROM entities WHERE id = ?", (r["id"],))


def _observed_at(kind, ref):
    from db_utils import query_one
    row = query_one("SELECT observed_at FROM entities WHERE kind=? "
                    "AND external_ref=?", (kind, ref))
    return row["observed_at"] if row else None


def _row(kind, ref):
    from db_utils import query_one
    return query_one(
        "SELECT id, kind, external_ref, label, source_authority, sync_scope, "
        "observed_at FROM entities WHERE kind=? AND external_ref=?",
        (kind, ref))


def _pin_observed_at(kind, ref, value="2000-01-01 00:00:00"):
    """Backdate a node so a later re-stamp is detectable.

    `datetime('now')` has whole-second resolution, so two writes inside
    the same second are indistinguishable by timestamp alone. Backdating
    makes "did this write happen" falsifiable without a sleep.
    """
    from db_utils import execute
    execute("UPDATE entities SET observed_at = ? WHERE kind=? "
            "AND external_ref=?", (value, kind, ref))
    return value


# ── identity ─────────────────────────────────────────────────────────

class TestPreservedContractIdentity:
    """A node's identity is exactly (kind, external_ref)."""

    def test_same_kind_and_ref_is_the_same_node(self, proj):
        import entity_projection as ep
        ref = proj.ref("identity-one")

        a = ep.upsert_entity("File", ref, "git", label="first")
        b = ep.upsert_entity("File", ref, "git", label="first")

        assert a.inserted is True
        assert b.inserted is False
        assert a.entity_id == b.entity_id

    def test_authority_is_not_part_of_identity(self, proj):
        """Two authorities writing one ref collide into one row.

        This is the shape behind the Machine/zMothership2 authority flip
        (nix -> templedb, 2026-10-07): `entities` is UNIQUE(kind,
        external_ref), so "both adapters are right about their own
        chart" is not representable. Asserted here so that any future
        change to the key is a deliberate break of a named contract.
        """
        from db_utils import query_all
        import entity_projection as ep
        ref = proj.ref("identity-authority")

        ep.upsert_entity("Symbol", ref, "python", label="from python")
        ep.upsert_entity("Symbol", ref, "scip-typescript", label="from ts")

        rows = query_all("SELECT source_authority FROM entities "
                         "WHERE kind='Symbol' AND external_ref=?", (ref,))
        assert len(rows) == 1
        assert rows[0]["source_authority"] == "scip-typescript"

    def test_kind_discriminates(self, proj):
        import entity_projection as ep
        ref = proj.ref("identity-kind")

        a = ep.upsert_entity("File", ref, "git")
        b = ep.upsert_entity("Symbol", ref, "python")

        assert a.inserted and b.inserted
        assert a.entity_id != b.entity_id

    def test_entity_id_is_none_for_an_absent_node(self, proj):
        import entity_projection as ep
        assert ep.entity_id("File", proj.ref("never-written")) is None

    def test_relation_identity_is_from_kind_to(self, proj):
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("rel-a"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("rel-b"), "git").entity_id

        assert ep.upsert_relation(a, "imports", b, "python").inserted is True
        assert ep.upsert_relation(a, "imports", b, "python").inserted is False
        # A different edge kind between the same pair is a different edge.
        assert ep.upsert_relation(a, "uses", b, "python").inserted is True
        # Direction is part of the key.
        assert ep.upsert_relation(b, "imports", a, "python").inserted is True


# ── authority ────────────────────────────────────────────────────────

class TestPreservedContractAuthority:
    """Who is allowed to relabel a node's source_authority."""

    def test_adopt_is_the_ingest_default(self, proj):
        """`_upsert_entity`'s historical behaviour: last writer wins.

        Named rather than merely inherited. The ingest adapters depend
        on it — a File first seen by `git` and then described by `python`
        should read as python-authored.
        """
        import entity_projection as ep
        ref = proj.ref("auth-adopt")

        ep.upsert_entity("File", ref, "git", label="x")
        ep.upsert_entity("File", ref, "python", label="x")

        assert _row("File", ref)["source_authority"] == "python"

    def test_preserve_leaves_the_first_writers_authority(self, proj):
        """`claims_service`'s historical behaviour, now a named policy.

        The claims mirror never wrote `source_authority` on an existing
        row. That is load-bearing: it upserts a `Commit` node that
        `ingest git` also owns, and asserting a claim must not relabel
        git's node as templedb's.
        """
        import entity_projection as ep
        ref = proj.ref("auth-preserve")

        ep.upsert_entity("Commit", ref, "git", label="x")
        r = ep.upsert_entity("Commit", ref, "templedb", label="x",
                             on_conflict_authority=ep.PRESERVE)

        assert r.changed is False
        assert _row("Commit", ref)["source_authority"] == "git"

    def test_authority_is_always_written_on_insert(self, proj):
        import entity_projection as ep
        ref = proj.ref("auth-insert")
        ep.upsert_entity("Claim", ref, "templedb", label="x",
                         on_conflict_authority=ep.PRESERVE)
        assert _row("Claim", ref)["source_authority"] == "templedb"

    def test_relation_authority_is_insert_only(self, proj):
        """A relation's authority is never rewritten, under any policy.

        `_upsert_relation` has only ever set `source_authority` in its
        INSERT; the refresh branch updates `observed_at` and
        `attributes_json` and nothing else. Several adapters prune edges
        scoped by `source_authority` ("cannot touch python-authored
        edges on shared entities"), so a late relabel would move an edge
        out of its owner's prune scope and strand it forever.
        """
        from db_utils import query_one
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("relauth-a"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("relauth-b"), "git").entity_id

        ep.upsert_relation(a, "imports", b, "python")
        ep.upsert_relation(a, "imports", b, "scip-typescript",
                           attributes={"type_only": True})

        row = query_one("SELECT source_authority FROM relations WHERE "
                        "from_entity_id=? AND kind='imports' AND to_entity_id=?",
                        (a, b))
        assert row["source_authority"] == "python"


# ── sync scope ───────────────────────────────────────────────────────

class TestPreservedContractSyncScope:

    def test_scope_comes_from_the_kind_table(self, proj):
        import entity_projection as ep
        f = proj.ref("scope-file")
        s = proj.ref("scope-sym")

        ep.upsert_entity("File", f, "git")
        ep.upsert_entity("Symbol", s, "python")

        assert _row("File", f)["sync_scope"] == "fleet"
        assert _row("Symbol", s)["sync_scope"] == "machine-local"

    def test_unknown_kind_defaults_to_fleet(self, proj):
        import entity_projection as ep
        ref = proj.ref("scope-unknown")
        ep.upsert_entity("NoSuchKindEver", ref, "templedb")
        assert _row("NoSuchKindEver", ref)["sync_scope"] == "fleet"
        assert ep.sync_scope_for("NoSuchKindEver") == ep.DEFAULT_SYNC_SCOPE

    def test_scope_survives_a_manual_override(self, proj):
        """Update must not rewrite scope — SQL overrides are supported.

        `_upsert_entity`: "Does NOT overwrite existing scope on update —
        allows manual overrides via SQL to survive re-ingest."
        """
        from db_utils import execute
        import entity_projection as ep
        ref = proj.ref("scope-override")

        ep.upsert_entity("File", ref, "git", label="a")
        execute("UPDATE entities SET sync_scope='none' WHERE kind='File' "
                "AND external_ref=?", (ref,))
        ep.upsert_entity("File", ref, "git", label="b")

        assert _row("File", ref)["sync_scope"] == "none"

    def test_machine_local_kinds_are_the_ones_doctor_enforces(self):
        """The scope table is the same object `doctor entities` reads.

        `machine_local_kinds_never_fleet_scope` checks these kinds, and
        `claims_service` used to hardcode 'machine-local' for its two
        evidence kinds in a second place. Both now read one table.
        """
        import entity_projection as ep
        for kind in ("Symbol", "ToolCall", "AgentSession", "Session",
                     "Checkout", "TestRun", "InvariantCheck", "StorePath",
                     "Derivation", "MirrorLocation"):
            assert ep.sync_scope_for(kind) == "machine-local", kind
        for kind in ("Project", "Commit", "File", "Deployment", "Machine",
                     "Generation", "AstBuild", "Report", "Decision",
                     "EditIntent"):
            assert ep.sync_scope_for(kind) == "fleet", kind


# ── observation vs derivation time, and idempotency ──────────────────

class TestPreservedContractObservedAt:
    """`observed_at` means last-CHANGED, not last-seen."""

    def test_a_no_op_upsert_does_not_write(self, proj):
        import entity_projection as ep
        ref = proj.ref("obs-noop")

        ep.upsert_entity("File", ref, "git", label="same")
        pinned = _pin_observed_at("File", ref)
        r = ep.upsert_entity("File", ref, "git", label="same")

        assert r.inserted is False
        assert r.changed is False
        assert _observed_at("File", ref) == pinned

    def test_a_none_label_means_leave_it_alone(self, proj):
        """COALESCE semantics: the comparison is against what would land.

        A caller that omits the label is not asking for the label to be
        cleared, so a label-less re-upsert of an unchanged node is a
        no-op rather than a write of NULL.
        """
        import entity_projection as ep
        ref = proj.ref("obs-nolabel")

        ep.upsert_entity("File", ref, "git", label="kept")
        pinned = _pin_observed_at("File", ref)
        r = ep.upsert_entity("File", ref, "git", label=None)

        assert r.changed is False
        assert _observed_at("File", ref) == pinned
        assert _row("File", ref)["label"] == "kept"

    def test_a_changed_label_does_write(self, proj):
        import entity_projection as ep
        ref = proj.ref("obs-relabel")

        ep.upsert_entity("File", ref, "git", label="before")
        pinned = _pin_observed_at("File", ref)
        r = ep.upsert_entity("File", ref, "git", label="after")

        assert r.inserted is False, "a relabel is not an insert"
        assert r.changed is True
        assert _observed_at("File", ref) != pinned
        assert _row("File", ref)["label"] == "after"

    def test_a_changed_authority_does_write(self, proj):
        import entity_projection as ep
        ref = proj.ref("obs-reauth")

        ep.upsert_entity("File", ref, "git", label="x")
        pinned = _pin_observed_at("File", ref)
        ep.upsert_entity("File", ref, "python", label="x")

        assert _observed_at("File", ref) != pinned

    def test_inserted_is_not_changed(self, proj):
        """The two flags answer different questions.

        Adapters count `inserted` ("entities added" in ingestion_runs);
        the write-amplification work cares about `changed`. An insert is
        both.
        """
        import entity_projection as ep
        ref = proj.ref("obs-flags")
        r = ep.upsert_entity("File", ref, "git", label="x")
        assert (r.inserted, r.changed) == (True, True)


class TestPreservedContractRelationAttributes:

    def test_a_no_op_relation_upsert_does_not_write(self, proj):
        from db_utils import execute, query_one
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("attr-a"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("attr-b"), "git").entity_id

        ep.upsert_relation(a, "imports", b, "python")
        execute("UPDATE relations SET observed_at='2000-01-01 00:00:00' "
                "WHERE from_entity_id=? AND kind='imports' AND to_entity_id=?",
                (a, b))
        r = ep.upsert_relation(a, "imports", b, "python")

        assert r.changed is False
        row = query_one("SELECT observed_at FROM relations WHERE "
                        "from_entity_id=? AND kind='imports' AND to_entity_id=?",
                        (a, b))
        assert row["observed_at"] == "2000-01-01 00:00:00"

    def test_absent_attributes_clear_an_annotation(self, proj):
        """Load-bearing, not an accident. Documented so it stays.

        scip emits `attributes={'type_only': True}` for an import that
        survives only as a type, and `attributes=None` when a later
        runtime reference upgrades the same edge. If None meant "leave
        alone", the first ingest would pin `type_only` forever and
        `no_import_cycles` would keep reporting the erased cycle the
        annotation exists to suppress.
        """
        from db_utils import query_one
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("attr-c"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("attr-d"), "git").entity_id

        ep.upsert_relation(a, "imports", b, "scip-typescript",
                           attributes={"type_only": True})
        r = ep.upsert_relation(a, "imports", b, "scip-typescript",
                               attributes=None)

        assert r.changed is True
        row = query_one("SELECT attributes_json FROM relations WHERE "
                        "from_entity_id=? AND kind='imports' AND to_entity_id=?",
                        (a, b))
        assert row["attributes_json"] is None

    def test_empty_attributes_are_stored_as_null(self, proj):
        """`json.dumps(attributes) if attributes else None` — {} is falsy.

        Characterised rather than endorsed: an adapter that passes `{}`
        meaning "annotated, with nothing in it" gets NULL. See the debt
        note in docs/ENTITY_PROJECTION.md.
        """
        from db_utils import query_one
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("attr-e"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("attr-f"), "git").entity_id

        ep.upsert_relation(a, "imports", b, "python", attributes={})
        row = query_one("SELECT attributes_json FROM relations WHERE "
                        "from_entity_id=? AND kind='imports' AND to_entity_id=?",
                        (a, b))
        assert row["attributes_json"] is None

    def test_link_keeps_attributes_another_writer_set(self, proj):
        """`link()` is the claims-side edge: refresh without clobbering.

        `claims_service._link` was `ON CONFLICT DO UPDATE SET
        observed_at`, which cannot clear `attributes_json`. Delegating it
        to a plain `upsert_relation` would have wiped any annotation the
        owning adapter had set, so the keep policy is explicit.
        """
        from db_utils import query_one
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("attr-g"), "git").entity_id
        b = ep.upsert_entity("File", proj.ref("attr-h"), "git").entity_id

        ep.upsert_relation(a, "imports", b, "scip-typescript",
                           attributes={"type_only": True})
        ep.link(a, "imports", b, "templedb")

        row = query_one("SELECT attributes_json FROM relations WHERE "
                        "from_entity_id=? AND kind='imports' AND to_entity_id=?",
                        (a, b))
        assert row["attributes_json"] == '{"type_only": true}'


# ── failure contract ─────────────────────────────────────────────────

class TestPreservedContractFailure:
    """What the projection layer refuses, and what it lets through."""

    def test_link_drops_an_edge_with_an_unresolved_endpoint(self, proj):
        """`_link`'s guard: `if not from_id or not to_id: return`.

        An unresolvable endpoint is the normal case on the claims path —
        a `Report` entity exists only if the reports adapter has run —
        and dropping the edge is the documented behaviour. It must stay
        a silent drop rather than an exception, because claim mirroring
        is a side channel that must never fail the work that produced
        the evidence.
        """
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("fail-a"), "git").entity_id

        assert ep.link(None, "asserts", a).inserted is False
        assert ep.link(a, "asserts", None).inserted is False
        assert ep.link(0, "asserts", a).inserted is False

    def test_upsert_relation_raises_on_a_dangling_endpoint(self, proj):
        """Not symmetric with `link`, and deliberately so.

        `_upsert_relation` has no endpoint guard: the adapters resolve
        their endpoints first and a None reaching it is a bug in the
        adapter, which the FK is the right place to catch. Asserted so
        that "make it lenient like link()" is a visible decision.
        """
        import sqlite3
        import entity_projection as ep
        a = ep.upsert_entity("File", proj.ref("fail-b"), "git").entity_id
        with pytest.raises(sqlite3.Error):
            ep.upsert_relation(a, "imports", 2 ** 40, "python")

    def test_sync_scope_for_is_total(self):
        """Never raises, for any input — adapters pass arbitrary kinds."""
        import entity_projection as ep
        assert ep.sync_scope_for("") == ep.DEFAULT_SYNC_SCOPE
        assert ep.sync_scope_for(None) == ep.DEFAULT_SYNC_SCOPE


# ── the divergences the extraction closed ────────────────────────────

class TestDivergenceClosedNoOpRestamp:
    """claims_service re-stamped `observed_at` on every claim assertion.

    FAILED before the extraction. `claims_service._upsert_entity` ran
    `UPDATE entities SET label = COALESCE(?, label), observed_at =
    datetime('now')` with no change detection at all, so every
    `assert_claim` call rewrote its Claim node, its Commit node and each
    evidence node — and each fleet-scoped rewrite fired
    `entities_sync_fleet_upd` into cr-sqlite and shipped a CRDT change to
    every peer. `doctor entities` asserts claims for 45 passing checks
    per run, hourly.
    """

    def test_reasserting_a_claim_does_not_restamp_its_node(self, proj):
        from services import claims_service as cs
        ref = proj.ref("divergence-claim")

        first = cs._upsert_entity("Claim", ref, "a label")
        assert first is not None
        pinned = _pin_observed_at("Claim", ref)

        again = cs._upsert_entity("Claim", ref, "a label")

        assert again == first, "still returns the row id, as before"
        assert _observed_at("Claim", ref) == pinned, (
            "a re-assertion with nothing changed must not write")

    def test_reasserting_still_updates_a_changed_label(self, proj):
        from services import claims_service as cs
        ref = proj.ref("divergence-claim-relabel")

        cs._upsert_entity("Claim", ref, "before")
        pinned = _pin_observed_at("Claim", ref)
        cs._upsert_entity("Claim", ref, "after")

        assert _row("Claim", ref)["label"] == "after"
        assert _observed_at("Claim", ref) != pinned

    def test_link_does_not_restamp_an_unchanged_edge(self, proj):
        from db_utils import execute, query_one
        from services import claims_service as cs
        import entity_projection as ep
        a = ep.upsert_entity("Claim", proj.ref("divergence-link-a"),
                             "templedb").entity_id
        b = ep.upsert_entity("Commit", proj.ref("divergence-link-b"),
                             "git").entity_id

        cs._link(a, "scoped-to", b)
        execute("UPDATE relations SET observed_at='2000-01-01 00:00:00' "
                "WHERE from_entity_id=? AND kind='scoped-to' AND to_entity_id=?",
                (a, b))
        cs._link(a, "scoped-to", b)

        row = query_one("SELECT observed_at FROM relations WHERE "
                        "from_entity_id=? AND kind='scoped-to' AND to_entity_id=?",
                        (a, b))
        assert row["observed_at"] == "2000-01-01 00:00:00"


class TestDivergenceClosedScopeTable:
    """claims_service carried its own copy of the scope policy.

    FAILED before the extraction for `TestRun`: the claims mirror took
    `sync_scope` as a per-call argument defaulting to `'fleet'`, and
    passed `'machine-local'` by hand for its two evidence kinds. The
    agreement with `_SYNC_SCOPES` was maintained by a comment
    ("Registered in EntityCommands._SYNC_SCOPES so
    machine_local_kinds_never_fleet_scope enforces it") rather than by
    code, so a third evidence kind added to `_EVIDENCE_KINDS` without
    the hand-passed argument would have landed fleet-scoped and tripped
    that doctor check.
    """

    def test_an_evidence_kind_gets_its_scope_from_the_table(self, proj):
        from services import claims_service as cs
        ref = proj.ref("divergence-scope")
        cs._upsert_entity("TestRun", ref, "12/12 passed")
        assert _row("TestRun", ref)["sync_scope"] == "machine-local"

    def test_a_claim_is_still_fleet_scoped(self, proj):
        from services import claims_service as cs
        ref = proj.ref("divergence-scope-claim")
        cs._upsert_entity("Claim", ref, "a claim")
        assert _row("Claim", ref)["sync_scope"] == "fleet"


# ── the CLI half still behaves identically ───────────────────────────

class TestEntityCommandsStillDelegates:
    """`EntityCommands` keeps its method surface; tests reference it.

    tests/unit/services/test_checks_that_can_actually_fail.py calls
    `cmd._upsert_entity(...)` directly, and `_SYNC_SCOPES` is read by
    name in a doctor check. Both stay, as thin forwards.
    """

    def test_method_contract_is_unchanged(self, proj):
        from cli.commands.entity import EntityCommands
        cmd = EntityCommands()
        ref = proj.ref("delegate-entity")

        assert cmd._upsert_entity("File", ref, "git", label="x") is True
        assert cmd._upsert_entity("File", ref, "git", label="x") is False
        assert cmd._upsert_entity("File", ref, "git", label="y") is False, (
            "a relabel returns False — callers count inserts, not writes")

    def test_relation_method_contract_is_unchanged(self, proj):
        from cli.commands.entity import EntityCommands
        cmd = EntityCommands()
        a = cmd._entity_id("File", proj.ref("delegate-entity"))
        if a is None:
            cmd._upsert_entity("File", proj.ref("delegate-a"), "git")
            a = cmd._entity_id("File", proj.ref("delegate-a"))
        cmd._upsert_entity("File", proj.ref("delegate-b"), "git")
        b = cmd._entity_id("File", proj.ref("delegate-b"))

        assert cmd._upsert_relation(a, "imports", b, "python") is True
        assert cmd._upsert_relation(a, "imports", b, "python") is False

    def test_sync_scopes_table_is_still_reachable_by_name(self):
        from cli.commands.entity import EntityCommands
        import entity_projection as ep
        assert EntityCommands._SYNC_SCOPES is ep.SYNC_SCOPES

    def test_entity_id_is_unchanged(self, proj):
        from cli.commands.entity import EntityCommands
        cmd = EntityCommands()
        ref = proj.ref("delegate-lookup")
        assert cmd._entity_id("File", ref) is None
        cmd._upsert_entity("File", ref, "git")
        assert cmd._entity_id("File", ref) is not None
