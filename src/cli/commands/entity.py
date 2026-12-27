#!/usr/bin/env python3
"""`templedb ingest`, `templedb graph explore`, `templedb doctor entities`.

Phase 3 groundwork of the observer/integrator plan. See
`docs/ENTITY_GRAPH_DESIGN.md` for the framing (spans as first-class
relations, commuting-diagram invariants, local charts + transition
maps).

This module hosts three related surfaces that all read/write the
entities and relations tables added in migration 089:

    templedb ingest {git, agent, intent}
        Transition maps from local authorities' native models into
        TempleDB's uniform entity/relation graph.

    templedb graph explore <kind>/<ref>
        Walks outbound relations one hop. Prelude to more elaborate
        traversal in later phases.

    templedb doctor entities [--check <name>]
        Runs commuting-diagram invariant checks. Small MVP starter
        set; more get added as new entity kinds land.

All three are read-mostly. Ingest is the only writer, and it's
idempotent (upserts by (kind, external_ref) and (from, kind, to)).
"""
import posixpath
import re
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
import entity_projection
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


class EntityCommands(Command):
    """Entity graph ingest + query + reconcile."""

    # Per-kind default sync_scope. Values: 'fleet' | 'machine-local' |
    # 'none'; set at insert time by the projection layer. Q5 answer
    # classification.
    #
    # The table itself moved to src/entity_projection.py, which is the
    # one place that writes `entities`. It stays reachable under this
    # name because `_check_machine_local_scope_boundary`'s message names
    # "_SYNC_SCOPES in entity.py" and a test asserts the two are the
    # same object — the alias is what makes "there is only one table"
    # falsifiable rather than asserted in a comment, which is how
    # claims_service came to carry a second copy.
    _SYNC_SCOPES = entity_projection.SYNC_SCOPES

    # Per-adapter declared version. Bump when the adapter's emitted
    # shape changes (new entity kinds, new relations, resolution
    # semantics). Recorded on every ingestion_runs row so cross-machine
    # drift shows up as a queryable divergence, not silent noise.
    # See docs/ENTITY_GRAPH_DESIGN.md; recommended by parallel-session
    # report 2026-09-03-1947-answers-to-open-questions-*.html Q3.
    _ADAPTER_VERSIONS = {
        'git':     '1.1',    # 1.1 dual-writes Commit.attributes_json
                             # from vcs_commit_parents + metadata (Q4)
        'agent':   '1.1',    # 1.1 emits ToolCall entities too
        'intent':  '1.0',
        'reports': '1.1',
        'nix':     '1.2',    # 1.2 emits Machine + Generation + spans
        'deploy':  '1.0',
        'python':  '1.17',   # 1.17 bare method-body decorators
                             # resolver (fixes 'import os' matching
                             # nixos.py via naive endswith)
        'scip':    '1.2',    # 1.2 emits File→imports→File from Import
                             # role bit (symbol_roles & 2). Unblocks
                             # dead-imports doctor coverage for TS.
                             # Also polishes labels (strip trailing
                             # .()/. descriptor cruft) without breaking
                             # eref stability. Prune scope now covers
                             # defines+uses+imports. 1.1 was uses only.
        'mirrors': '1.0',    # emits File → :mirrored-at →
                             # MirrorLocation for checkout and
                             # edit-workspace copies. Enables the
                             # declarative "file trace" query per
                             # 2026-09-19 reframe §5.
    }

    # ==== INGEST ==============================================================

    def ingest(self, args) -> int:
        """Dispatch to a specific ingestion adapter.

        Each adapter reads from its authority's native tables and
        upserts into entities/relations. See docs/ENTITY_GRAPH_DESIGN.md
        for the local-algebras framing.

        Wraps each adapter run in an ingestion_runs row (migration 091)
        so freshness telemetry per authority is queryable via
        `templedb ingest history`."""
        adapters = {
            'git':    self._ingest_git,
            'agent':  self._ingest_agent,
            'intent': self._ingest_intent,
            'reports': self._ingest_reports,
            'nix':    self._ingest_nix,
            'deploy': self._ingest_deploy,
            'python': self._ingest_python,
            'scip':   self._ingest_scip,
            'mirrors': self._ingest_mirrors,
            'all':    self._ingest_all,
        }
        adapter = adapters.get(args.source)
        if not adapter:
            logger.error(
                f"Unknown ingest source {args.source!r}. "
                f"Available: {', '.join(sorted(adapters))}"
            )
            return 1
        # 'all' recursively calls ingest() for each sub-source, which
        # will each open their own run row. Don't double-wrap.
        if args.source == 'all':
            return adapter(args)
        return self._run_with_log(args.source, adapter, args)

    def _run_with_log(self, adapter_name, fn, args) -> int:
        """Execute an adapter inside an ingestion_runs row. Records
        status + any exception as notes. Adapters that want to report
        entity/relation counts can set self._last_counts before
        returning (a dict with e/r/x keys)."""
        from db_utils import execute
        self._last_counts = None
        version = self._ADAPTER_VERSIONS.get(adapter_name)
        run_id = execute(
            """INSERT INTO ingestion_runs (adapter, adapter_version)
                 VALUES (?, ?)""",
            (adapter_name, version),
        )
        try:
            # One transaction per adapter run instead of one per upsert.
            # _upsert_entity does a SELECT then an UPDATE per entity and
            # execute() commits by default, so a no-op `ingest all` over
            # 34,717 entities issued ~34,717 commits and appended 506 MB
            # of WAL while changing nothing. transaction() suppresses the
            # inner commits (that is its documented purpose) so the run
            # becomes one append. Measured: ingest all 509 MB -> 11 MB.
            from db_utils import transaction
            with transaction():
                rc = fn(args)
        except Exception as e:
            execute(
                """UPDATE ingestion_runs
                      SET finished_at = datetime('now'),
                          status = 'error',
                          notes = ?
                    WHERE id = ?""",
                (str(e), run_id),
            )
            self._alert_on_repeated_failure(adapter_name, str(e))
            raise
        # Success — record counts if adapter set them.
        counts = self._last_counts or {}
        execute(
            """UPDATE ingestion_runs
                  SET finished_at = datetime('now'),
                      status = ?,
                      entities_added = ?,
                      relations_added = ?,
                      extra_added = ?
                WHERE id = ?""",
            ('ok' if rc == 0 else 'partial',
             int(counts.get('e', 0)),
             int(counts.get('r', 0)),
             int(counts.get('x', 0)),
             run_id),
        )
        return rc

    # Consecutive failures at which a handoff note is raised. Three
    # catches a real outage within a few hours on the hourly timer
    # without firing on a one-off lock contention; 24 and 72 are the
    # daily/three-day reminders. Alerting on EVERY failure would have
    # produced 151 identical notes in September and been ignored.
    _FAILURE_ALERT_THRESHOLDS = (3, 24, 72)

    def _alert_on_repeated_failure(self, adapter_name: str, error: str) -> None:
        """Raise a handoff note when an adapter fails repeatedly.

        The scheduled ingest previously failed silently: 151 consecutive
        hourly `ingest git` runs errored between 2026-09-14 and 09-24
        with 'no such function: crsql_internal_sync_bit', and the only
        trace was a red timestamp in `templedb summary` that nobody had
        reason to open. A broadcast handoff note surfaces in the summary
        inbox and survives across sessions.

        Deliberately best-effort: alerting must never mask the original
        ingest failure, which the caller is about to re-raise.
        """
        try:
            from db_utils import query_all, execute
            recent = query_all(
                """SELECT status FROM ingestion_runs
                    WHERE adapter = ? AND finished_at IS NOT NULL
                    ORDER BY id DESC LIMIT ?""",
                (adapter_name, max(self._FAILURE_ALERT_THRESHOLDS)))
            streak = 0
            for row in recent:
                if row['status'] != 'error':
                    break
                streak += 1
            if streak not in self._FAILURE_ALERT_THRESHOLDS:
                return

            # from_session is NOT NULL; reuse handoff's own resolver so
            # the note is attributable even from an unregistered shell
            # (the systemd timer has no TEMPLEDB_SESSION_ID).
            from cli.commands.handoff import _current_session_id
            # to_session AND to_topic must both be NULL: that is the
            # shape `templedb summary` counts as a broadcast. Filing it
            # under a topic would have hidden the alert on the one
            # dashboard it exists to reach.
            execute(
                """INSERT INTO handoff_notes
                       (from_session, from_actor, to_session, to_topic,
                        subject, body, tags)
                     VALUES (?, ?, NULL, NULL, ?, ?, ?)""",
                (_current_session_id(), 'ingest-watchdog',
                 f"ingest {adapter_name}: {streak} consecutive failures",
                 f"The '{adapter_name}' ingest adapter has failed {streak} "
                 f"times in a row. The entity graph is drifting from its "
                 f"sources and will keep drifting until this is fixed.\n\n"
                 f"Latest error:\n  {error}\n\n"
                 f"Inspect:  templedb ingest history --limit 20\n"
                 f"Retry:    templedb ingest {adapter_name}",
                 'ingest,failure,automated'))
            logger.warning(
                "ingest %s has failed %d consecutive times — raised a "
                "handoff note", adapter_name, streak)
        except Exception as e:
            logger.debug(f"failure alerting skipped: {e}")

    def ingest_schedule(self, args) -> int:
        """Manage the systemd user timer for scheduled ingest.

        Parallel to `templedb reconcile schedule`. Ingest is cheaper
        than reconcile (no SSH), so default cadence is hourly rather
        than daily — new commits, intents, deployments show up in the
        graph within ~1h without manual runs.

        Sub-actions:
          install [--interval SPEC]   default 'hourly' (systemd OnCalendar)
          uninstall
          status
        """
        action = args.action
        if action == 'install':
            return self._ingest_schedule_install(args)
        if action == 'uninstall':
            return self._ingest_schedule_uninstall()
        if action == 'status':
            return self._ingest_schedule_status()
        logger.error(f"Unknown schedule action: {action}")
        return 1

    def _ingest_schedule_install(self, args) -> int:
        import shutil
        import subprocess
        from pathlib import Path

        interval = args.interval or 'hourly'
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)

        templedb_bin = shutil.which('templedb') \
            or '/home/zach/.nix-profile/bin/templedb'

        service = f"""[Unit]
Description=TempleDB scheduled ingest — refresh entity graph
Documentation=file://{Path.home()}/.config/templedb/checkouts/templedb/docs/ENTITY_GRAPH_DESIGN.md

[Service]
Type=oneshot
ExecStart={templedb_bin} ingest all
"""

        timer = f"""[Unit]
Description=Trigger templedb ingest {interval}
Documentation=file://{Path.home()}/.config/templedb/checkouts/templedb/docs/ENTITY_GRAPH_DESIGN.md

[Timer]
OnCalendar={interval}
RandomizedDelaySec=5m
Persistent=true

[Install]
WantedBy=timers.target
"""

        svc_path = unit_dir / "templedb-ingest.service"
        timer_path = unit_dir / "templedb-ingest.timer"
        svc_path.write_text(service)
        timer_path.write_text(timer)

        for cmd, label in (
            (['systemctl', '--user', 'daemon-reload'], 'reload'),
            (['systemctl', '--user', 'enable', '--now',
              'templedb-ingest.timer'], 'enable + start'),
        ):
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                logger.error(f"systemctl failed ({label}): "
                             f"{r.stderr.strip()}")
                return 2

        print(f"✓ Installed templedb-ingest.timer")
        print(f"  units:      {unit_dir}")
        print(f"  oncalendar: {interval} (randomized ±5m)")
        print()
        print("  status:  templedb ingest schedule status")
        print("  logs:    journalctl --user -u templedb-ingest "
              "--since '24 hours ago'")
        print("  disable: templedb ingest schedule uninstall")
        return 0

    def _ingest_schedule_uninstall(self) -> int:
        import subprocess
        from pathlib import Path
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        for cmd in (
            ['systemctl', '--user', 'disable', '--now',
             'templedb-ingest.timer'],
            ['systemctl', '--user', 'reset-failed',
             'templedb-ingest.service'],
        ):
            subprocess.run(cmd, capture_output=True)
        for name in ('templedb-ingest.timer',
                     'templedb-ingest.service'):
            p = unit_dir / name
            if p.exists():
                p.unlink()
        subprocess.run(
            ['systemctl', '--user', 'daemon-reload'],
            capture_output=True,
        )
        print("✓ Uninstalled templedb-ingest timer + service")
        return 0

    def _ingest_schedule_status(self) -> int:
        import subprocess
        r = subprocess.run(
            ['systemctl', '--user', 'list-timers',
             'templedb-ingest.timer', '--no-pager'],
            capture_output=True, text=True,
        )
        print(r.stdout)
        r2 = subprocess.run(
            ['systemctl', '--user', 'status',
             'templedb-ingest.service', '--no-pager', '-n', '3'],
            capture_output=True, text=True,
        )
        print(r2.stdout)
        return 0

    def ingest_history(self, args) -> int:
        """Print the last N ingestion runs. Handy for 'when did this
        adapter last see updates?' questions."""
        from db_utils import query_all
        rows = query_all(
            """SELECT id, adapter, adapter_version, started_at,
                      finished_at, status,
                      entities_added, relations_added, extra_added,
                      notes
                 FROM ingestion_runs
                ORDER BY started_at DESC
                LIMIT ?""",
            (int(args.limit),),
        )
        if not rows:
            print("(no ingestion runs recorded)")
            return 0
        marker = {'ok': '✓', 'partial': '⋯', 'error': '✗', 'running': '…'}
        for r in rows:
            m = marker.get(r['status'], '?')
            counts = (f"+{r['entities_added']}e "
                      f"+{r['relations_added']}r "
                      f"+{r['extra_added']}x")
            ver = f" v{r['adapter_version']}" if r['adapter_version'] else ""
            note = f"  — {r['notes']}" if r['notes'] else ""
            print(f"  {m} #{r['id']:<4} {r['adapter']:<9}{ver:<6} "
                  f"{r['started_at']}  {r['status']:<7}  {counts}{note}")
        return 0

    def _ingest_all(self, args) -> int:
        for sub in ('git', 'agent', 'intent', 'reports', 'nix', 'deploy',
                    'python'):
            args.source = sub
            rc = self.ingest(args)
            if rc != 0:
                return rc
        return 0

    def _ingest_python(self, args) -> int:
        """Parse every .py file in the DB and emit Symbol entities
        for module-level function + class definitions, with
        File → defines → Symbol relations.

        Zero external dependencies — uses stdlib `ast` module. Ships
        Phase 4 groundwork for the class of code-intelligence queries
        SCIP would give you across many languages; here we cover
        Python natively.

        Skips files that fail to parse (syntax errors in old snapshots,
        Python-2-only files). Counts skipped files in `extra_added`.
        """
        import ast
        from db_utils import query_all
        added_e, added_r, skipped = 0, 0, 0

        # Accumulators for the cross-file resolution post-pass.
        # Keyed by (slug, file_path) so the same file across projects
        # doesn't collide.
        all_defs_by_file = {}  # → dict[name → (sym_id, ast_node, enclosing)]
        all_imports_by_file = {}  # → dict[imported_name → (slug, target_path)]
        file_trees_by_file = {}  # → (ast.Module, py_file_list_for_project)
        # class inheritance: (slug, path) → [(class_sym_id, [base_name, ...])]
        class_bases_by_file = {}

        # Pruning: track every relation this run creates or refreshes,
        # keyed by from_entity_id. At the end, delete any 'defines' /
        # 'calls' / 'imports' relation from a processed File whose
        # tuple didn't appear this run — those are stale artifacts
        # from prior ingest bugs (e.g. wrong import resolution).
        touched_relations = set()  # (from_id, kind, to_id)
        processed_file_ids = set()

        rows = query_all(
            """SELECT p.slug AS slug, pf.file_path AS file_path,
                      cb.content_text AS content
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                 JOIN file_contents fc ON fc.file_id = pf.id
                    AND fc.is_current = 1
                 JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
                WHERE pf.status = 'active'
                  AND pf.file_path LIKE '%.py'
                  AND cb.content_text IS NOT NULL"""
        )

        # Cache: per-project, list of (file_path, entity_id) for .py
        # files, used for import resolution.
        py_files_by_project: dict[str, list] = {}
        for r in rows:
            slug = r['slug']
            if slug not in py_files_by_project:
                py_files_by_project[slug] = []
            py_files_by_project[slug].append(r['file_path'])

        for r in rows:
            try:
                tree = ast.parse(r['content'] or '')
            except (SyntaxError, ValueError):
                skipped += 1
                continue
            file_ref = f"{r['slug']}/{r['file_path']}"
            file_id = self._entity_id('File', file_ref)
            if not file_id:
                # File entity doesn't exist yet — run git ingest first.
                # Skip rather than fail; the relation will be added on
                # next python ingest after a git ingest lands.
                continue
            processed_file_ids.add(file_id)

            # Two-pass walk. First pass collects every symbol —
            # module-level defs, class methods, and inner functions
            # too if we walked them; for now we keep to two levels:
            # module + one nesting layer inside a class (methods).
            #
            # Symbol name conventions:
            #   module-level def foo   → 'foo'
            #   class Foo              → 'Foo'
            #   method Foo.bar         → 'Foo.bar'
            #
            # Same-file call resolution then handles three cases:
            #   bare foo()             → 'foo' (module-level)
            #   self.foo() (in method) → '<enclosing class>.foo'
            #   Class.foo()            → 'Class.foo' via attribute chain
            local_defs = {}  # name → (entity_id, eref, ast_node,
                             #          enclosing_class or None)

            def _register(name, node, kind_label, enclosing=None):
                nonlocal added_e, added_r
                eref = f"{r['slug']}:{r['file_path']}:{name}"
                label = f"{kind_label} {name} (line {node.lineno})"
                if self._upsert_entity('Symbol', eref, 'python',
                                       label=label):
                    added_e += 1
                sym_id = self._entity_id('Symbol', eref)
                if sym_id:
                    if self._upsert_relation(
                        file_id, 'defines', sym_id, 'python'
                    ):
                        added_r += 1
                    touched_relations.add((file_id, 'defines', sym_id))
                if sym_id:
                    local_defs[name] = (sym_id, eref, node, enclosing)

            local_class_bases = []  # (class_sym_id, [base_name, ...])
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, (ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                    _register(node.name, node, 'def')
                elif isinstance(node, ast.ClassDef):
                    _register(node.name, node, 'class')
                    # Base classes: capture bare Name bases for later
                    # same-file + cross-file inheritance resolution.
                    # ast.Attribute (module.Base) deferred — matches
                    # the same-cap as call resolution.
                    base_names = [
                        b.id for b in node.bases
                        if isinstance(b, ast.Name)
                    ]
                    if base_names:
                        class_sym_id = local_defs[node.name][0]
                        local_class_bases.append(
                            (class_sym_id, base_names)
                        )
                    # Methods: iterate the class body
                    for cnode in ast.iter_child_nodes(node):
                        if isinstance(cnode, (ast.FunctionDef,
                                              ast.AsyncFunctionDef)):
                            _register(
                                f"{node.name}.{cnode.name}",
                                cnode, 'method',
                                enclosing=node.name,
                            )

            # Register a synthetic __module__ symbol so module-scope
            # calls (top-level get_logger(__name__), decorators,
            # if __name__ == '__main__': main() blocks) get a
            # syntactic owner. Without this, ~60% of import edges
            # look "dead" because their sole caller is at module
            # scope. `enclosing='__module__'` is checked below to
            # (a) restrict the walk to non-def/class statements and
            # (b) skip the self.foo attribute path.
            module_eref = f"{r['slug']}:{r['file_path']}:__module__"
            if self._upsert_entity('Symbol', module_eref, 'python',
                                   label='module scope'):
                added_e += 1
            module_sym_id = self._entity_id('Symbol', module_eref)
            if module_sym_id:
                if self._upsert_relation(
                    file_id, 'defines', module_sym_id, 'python'
                ):
                    added_r += 1
                touched_relations.add(
                    (file_id, 'defines', module_sym_id)
                )
                local_defs['__module__'] = (
                    module_sym_id, module_eref, tree, '__module__'
                )

            def _iter_call_scope(def_node, enclosing):
                """Yield Call ast nodes owned by this symbol.

                For __module__: iterate module-scope non-def/class
                statements, PLUS the decorator_list of each skipped
                def/class (because decorators are invoked at
                module-load time). Bare-Name decorators (@classmethod)
                get wrapped in a synthetic Call so the resolver's
                existing sub.func inspection just works.

                For everything else: walk the entire body. Plus, if
                this is a ClassDef, also yield its methods'
                decorator_list — same reason as module scope: bare
                `@decorator` on class bodies is an ast.Name (not a
                Call), so `ast.walk` alone would miss it. (1.17)
                """
                if enclosing == '__module__':
                    for stmt in def_node.body:
                        if isinstance(stmt, (
                            ast.FunctionDef, ast.AsyncFunctionDef,
                            ast.ClassDef,
                        )):
                            # decorators are invoked from module scope
                            for dec in stmt.decorator_list:
                                if isinstance(dec, ast.Call):
                                    yield dec
                                elif isinstance(
                                    dec, (ast.Name, ast.Attribute)
                                ):
                                    # Wrap bare @decorator as a
                                    # synthetic Call so the downstream
                                    # resolver sees a uniform shape.
                                    yield ast.Call(
                                        func=dec, args=[], keywords=[]
                                    )
                            continue
                        for n in ast.walk(stmt):
                            if isinstance(n, ast.Call):
                                yield n
                else:
                    for n in ast.walk(def_node):
                        if isinstance(n, ast.Call):
                            yield n
                    # 1.17: for a class body, also yield bare-Name
                    # decorators of methods (ast.walk skips them
                    # because they're Name/Attribute, not Call).
                    if isinstance(def_node, ast.ClassDef):
                        for cnode in def_node.body:
                            if isinstance(cnode, (
                                ast.FunctionDef, ast.AsyncFunctionDef
                            )):
                                for dec in cnode.decorator_list:
                                    if isinstance(
                                        dec, (ast.Name, ast.Attribute)
                                    ):
                                        yield ast.Call(
                                            func=dec, args=[],
                                            keywords=[]
                                        )

            # 1.16 assignment tracker: scan every symbol's body for
            #   var = SomeClass(...)      # simple constructor bind
            # and remember `var → SomeClass`. Enables resolving
            # `svc.method()` where `svc = SomeClass()` earlier in
            # scope. Same-file only; only same-file classes tracked.
            # Two scopes: per-symbol locals AND module-scope globals
            # (visible to all symbols in this file).
            def _scan_assignments(scope_node):
                """Return {var_name: class_name} for `x = ClassName(...)`
                assignments within scope_node's direct statements."""
                m = {}
                body = (scope_node.body
                        if isinstance(scope_node, (
                            ast.Module, ast.FunctionDef,
                            ast.AsyncFunctionDef, ast.ClassDef))
                        else [])
                for stmt in body:
                    if isinstance(stmt, ast.Assign) \
                            and isinstance(stmt.value, ast.Call) \
                            and isinstance(stmt.value.func, ast.Name):
                        cls_name = stmt.value.func.id
                        for tgt in stmt.targets:
                            if isinstance(tgt, ast.Name):
                                m[tgt.id] = cls_name
                return m

            module_assigns = _scan_assignments(tree)

            # Second pass: for each locally-defined symbol, walk its
            # body for Call nodes and emit Symbol → calls → Symbol
            # for same-file matches. Attribute access is resolved for
            # self.foo() and Class.foo().
            for name, (sym_id, eref, def_node, enclosing) in \
                    local_defs.items():
                local_assigns = dict(module_assigns)
                if enclosing != '__module__':
                    local_assigns.update(_scan_assignments(def_node))
                for sub in _iter_call_scope(def_node, enclosing):
                    called = None
                    if isinstance(sub.func, ast.Name):
                        called = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        # Handle: self.foo, Class.foo, module.foo, etc.
                        func = sub.func
                        if isinstance(func.value, ast.Name):
                            root = func.value.id
                            attr = func.attr
                            if (root == 'self' and enclosing
                                    and enclosing != '__module__'):
                                # self.foo → <enclosing>.foo
                                called = f"{enclosing}.{attr}"
                            elif root in local_defs:
                                # Class.method or foo.attr where foo is
                                # a local def (rare but honest)
                                called = f"{root}.{attr}"
                            elif root in local_assigns:
                                # 1.16: svc = SomeClass(); svc.method()
                                # → SomeClass.method (same-file only)
                                cls = local_assigns[root]
                                if cls in local_defs:
                                    called = f"{cls}.{attr}"
                        # Deeper chains (a.b.c.foo) deferred.
                    if called and called in local_defs and called != name:
                        target_sym_id = local_defs[called][0]
                        if self._upsert_relation(
                            sym_id, 'calls', target_sym_id, 'python'
                        ):
                            added_r += 1
                        touched_relations.add(
                            (sym_id, 'calls', target_sym_id)
                        )

            # Annotation-scan pass: type hints are uses, not calls.
            # `def f(x: UserSpec) -> Provider: ...` uses UserSpec and
            # Provider without calling them. Emit Symbol → uses →
            # Symbol for same-file matches; cross-file variant runs
            # in the post-pass.
            def _iter_annotation_names(def_node, enclosing):
                """Yield bare Name / Attribute-root names that appear
                in type annotations owned by this symbol."""
                if enclosing == '__module__':
                    scan_roots = []
                    for stmt in def_node.body:
                        if isinstance(stmt, ast.AnnAssign) \
                                and stmt.annotation:
                            scan_roots.append(stmt.annotation)
                    for root in scan_roots:
                        for n in ast.walk(root):
                            if isinstance(n, ast.Name):
                                yield n.id
                            elif isinstance(n, ast.Attribute) \
                                    and isinstance(n.value, ast.Name):
                                yield n.value.id
                else:
                    if not hasattr(def_node, 'args'):
                        return
                    scan_roots = []
                    for a in list(getattr(def_node.args, 'args', [])) + \
                             list(getattr(def_node.args, 'kwonlyargs',
                                          [])):
                        if a.annotation:
                            scan_roots.append(a.annotation)
                    if getattr(def_node, 'returns', None):
                        scan_roots.append(def_node.returns)
                    for sub in ast.walk(def_node):
                        if isinstance(sub, ast.AnnAssign) \
                                and sub.annotation:
                            scan_roots.append(sub.annotation)
                    for root in scan_roots:
                        for n in ast.walk(root):
                            if isinstance(n, ast.Name):
                                yield n.id
                            elif isinstance(n, ast.Attribute) \
                                    and isinstance(n.value, ast.Name):
                                yield n.value.id

            for name, (sym_id, eref, def_node, enclosing) in \
                    local_defs.items():
                for anno_name in _iter_annotation_names(
                        def_node, enclosing):
                    if (anno_name in local_defs
                            and anno_name != name
                            and anno_name != '__module__'):
                        target_sym_id = local_defs[anno_name][0]
                        if self._upsert_relation(
                            sym_id, 'uses', target_sym_id, 'python'
                        ):
                            added_r += 1
                        touched_relations.add(
                            (sym_id, 'uses', target_sym_id)
                        )

            # Third pass: extract imports at module level and emit
            # File → imports → File relations. Also populates the
            # imports_map used by the cross-file call-resolution
            # post-pass.
            #
            # Match: foo.bar → foo/bar.py or foo/bar/__init__.py
            # (suffix match, same-project only).
            project_pyfiles = py_files_by_project.get(r['slug'], [])
            imports_map = {}  # imported_name → (slug, target_path, sym_name)

            def _resolve_module_to_path(mod_name):
                """foo.bar → foo/bar.py or foo/bar/__init__.py within
                this project's .py files, or None if no match.

                Path-segment-aware match: 'os' must not match
                'cli/commands/nixos.py'. We require the match to be
                either the whole path OR to be preceded by '/'.
                (Bug caught by the no_import_cycles doctor
                invariant on 2026-09-04: logger.py's 'import os' was
                resolving to nixos.py under a naive endswith.)

                Ambiguous match resolution (1.14 fix): if multiple
                files end with '/config.py' — e.g. both src/config.py
                and src/cli/commands/config.py — prefer the shortest
                path. `import config` from blob.py should resolve
                to src/config.py (top-level module), not the CLI
                subcommand that happens to share the leaf name."""
                parts = mod_name.split('.')
                cand_a = '/'.join(parts) + '.py'
                cand_b = '/'.join(parts) + '/__init__.py'
                exact = None
                candidates = []
                for pf in project_pyfiles:
                    if pf == cand_a or pf == cand_b:
                        exact = pf
                        break
                    if pf.endswith('/' + cand_a) or pf.endswith('/' + cand_b):
                        candidates.append(pf)
                if exact:
                    return exact
                if not candidates:
                    return None
                # Prefer the shortest path (fewest '/' separators),
                # then lexicographic for determinism.
                candidates.sort(key=lambda p: (p.count('/'), p))
                return candidates[0]

            def _resolve_relative_import(this_path, level, mod_name):
                """`from .foo import X` at level=1 in this_path:
                resolve foo relative to this_path's package.

                For this_path='src/repositories/__init__.py' at level=1:
                  parent package = 'src/repositories/'
                  mod='base' → 'src/repositories/base.py' or
                                'src/repositories/base/__init__.py'
                For this_path='src/foo.py' at level=1:
                  parent = 'src/'
                For level=2: strip one more directory.

                Returns the resolved path (matched against
                project_pyfiles) or None."""
                # Package containing this_path
                if this_path.endswith('/__init__.py'):
                    # __init__.py: its package IS its directory
                    pkg = this_path[:-len('/__init__.py')]
                else:
                    # regular module: its package is its parent dir
                    if '/' in this_path:
                        pkg = this_path.rsplit('/', 1)[0]
                    else:
                        pkg = ''
                # level=1 stays in pkg; level=2 goes up one; level=3 up two
                for _ in range(level - 1):
                    if '/' in pkg:
                        pkg = pkg.rsplit('/', 1)[0]
                    else:
                        pkg = ''
                        break
                base = pkg + '/' if pkg else ''
                parts = mod_name.split('.') if mod_name else []
                cand_a = base + '/'.join(parts) + '.py' if parts else None
                cand_b = base + '/'.join(parts) + '/__init__.py' \
                    if parts else base + '__init__.py'
                for pf in project_pyfiles:
                    if pf == cand_a or pf == cand_b:
                        return pf
                return None

            def _emit_import_file_edge(target_path):
                nonlocal added_r
                if not target_path:
                    return
                target_file_ref = f"{r['slug']}/{target_path}"
                target_file_id = self._entity_id('File', target_file_ref)
                if target_file_id and target_file_id != file_id:
                    if self._upsert_relation(
                        file_id, 'imports', target_file_id, 'python'
                    ):
                        added_r += 1
                    touched_relations.add(
                        (file_id, 'imports', target_file_id)
                    )

            for node in ast.iter_child_nodes(tree):
                if isinstance(node, ast.Import):
                    # `import foo.bar` — emit File→imports→File.
                    # Also (1.15) bind foo (or `bar` via asname) to
                    # the target file's __module__ in imports_map so
                    # references like `foo.CONST` and `foo.func()`
                    # resolve via the reference-scan pass.
                    for alias in node.names:
                        match_path = _resolve_module_to_path(alias.name)
                        _emit_import_file_edge(match_path)
                        if match_path:
                            # 1.15 binding: only bind for simple
                            # `import X` (no dots) or `import X as Y`.
                            # For dotted `import foo.bar`, `foo` binds
                            # to the *package* which is not necessarily
                            # the file at match_path — skip to avoid
                            # bad attribute-chain resolution.
                            if alias.asname:
                                bound = alias.asname
                            elif '.' not in alias.name:
                                bound = alias.name
                            else:
                                continue
                            imports_map[bound] = (
                                r['slug'], match_path, '__module__',
                            )
                elif isinstance(node, ast.ImportFrom):
                    # Absolute: `from foo.bar import X` (level=0)
                    # Relative: `from .bar import X` (level>=1) — new
                    #          in 1.12 so re-export chase works
                    #          through pkg/__init__.py.
                    if node.level == 0:
                        if not node.module:
                            continue
                        match_path = _resolve_module_to_path(node.module)
                    else:
                        match_path = _resolve_relative_import(
                            r['file_path'], node.level, node.module)
                    _emit_import_file_edge(match_path)
                    if match_path:
                        for alias in node.names:
                            imported_name = alias.asname or alias.name
                            imports_map[imported_name] = (
                                r['slug'], match_path, alias.name,
                            )
                            # 1.13: For __init__.py files, treat every
                            # import as an implicit re-export use.
                            # backup/__init__.py's `from .base import X`
                            # is EXACTLY a use of base.py — the __init__
                            # is a proxy for it. Without this, __init__
                            # files that do nothing but re-export show
                            # every import as dead.
                            # Deferred to the post-pass because we need
                            # target_defs populated (target Symbol id).

            # Same-file inheritance resolution: emit Symbol → inherits
            # → Symbol for base classes defined in this file.
            for class_sym_id, base_names in local_class_bases:
                for bn in base_names:
                    if bn in local_defs and bn != '__module__':
                        base_id = local_defs[bn][0]
                        if base_id and base_id != class_sym_id:
                            if self._upsert_relation(
                                class_sym_id, 'inherits', base_id, 'python'
                            ):
                                added_r += 1
                            touched_relations.add(
                                (class_sym_id, 'inherits', base_id)
                            )

            # Save state for the cross-file post-pass.
            all_defs_by_file[(r['slug'], r['file_path'])] = local_defs
            all_imports_by_file[(r['slug'], r['file_path'])] = imports_map
            file_trees_by_file[(r['slug'], r['file_path'])] = tree
            class_bases_by_file[(r['slug'], r['file_path'])] = \
                local_class_bases

        # Cross-file call resolution post-pass.
        # For each Symbol's body, walk Call nodes; if the callable is
        # a bare Name not in local_defs but present in imports_map,
        # look up the target Symbol in the imported file's local_defs.
        # Handles `from foo import bar; bar()` and
        # `from foo import bar as bz; bz()`.
        def _iter_call_scope_post(def_node, enclosing):
            """Same scope-aware walker as the same-file pass, with
            decorator awareness (@decorator counts as a module-scope
            invocation of the decorator name)."""
            if enclosing == '__module__':
                for stmt in def_node.body:
                    if isinstance(stmt, (
                        ast.FunctionDef, ast.AsyncFunctionDef,
                        ast.ClassDef,
                    )):
                        for dec in stmt.decorator_list:
                            if isinstance(dec, ast.Call):
                                yield dec
                            elif isinstance(
                                dec, (ast.Name, ast.Attribute)
                            ):
                                yield ast.Call(
                                    func=dec, args=[], keywords=[]
                                )
                        continue
                    for n in ast.walk(stmt):
                        if isinstance(n, ast.Call):
                            yield n
            else:
                for n in ast.walk(def_node):
                    if isinstance(n, ast.Call):
                        yield n
                # 1.17: same class-body bare-decorator handling as
                # the same-file walker.
                if isinstance(def_node, ast.ClassDef):
                    for cnode in def_node.body:
                        if isinstance(cnode, (
                            ast.FunctionDef, ast.AsyncFunctionDef
                        )):
                            for dec in cnode.decorator_list:
                                if isinstance(
                                    dec, (ast.Name, ast.Attribute)
                                ):
                                    yield ast.Call(
                                        func=dec, args=[], keywords=[]
                                    )

        def _chase_reexport(t_slug, t_path, t_name, depth=3,
                            intermediates=None):
            """Chase re-exports through __init__ shims.

            Common Python pattern: `repositories/__init__.py` does
            `from .base import BaseRepository`. A caller does
            `from repositories import BaseRepository` and uses it.
            The direct target lookup finds `repositories/__init__.py`
            but that file never *defines* BaseRepository, so the
            resolver misses the connection.

            Returns (final_slug, final_path, final_name, intermediates)
            where `intermediates` is a list of (slug, path) files
            we passed through — used by callers to also emit a
            file-level bridge (uses → __module__ of each stop) so
            dead-imports sees the target-file connection."""
            if intermediates is None:
                intermediates = []
            if depth <= 0:
                return None
            tf_defs = all_defs_by_file.get((t_slug, t_path), {})
            if t_name in tf_defs:
                return (t_slug, t_path, t_name, intermediates)
            tf_imports = all_imports_by_file.get((t_slug, t_path), {})
            if t_name in tf_imports:
                intermediates.append((t_slug, t_path))
                nx_slug, nx_path, nx_name = tf_imports[t_name]
                return _chase_reexport(nx_slug, nx_path, nx_name,
                                       depth - 1, intermediates)
            return None

        def _emit_reexport_bridges(from_sym_id, intermediates):
            """For each intermediate re-export file we chased through,
            emit `from_sym → uses → intermediate:__module__` so the
            dead-imports File-level bridge check sees the connection.
            (The actual calls/inherits/uses lands on the ultimate
            source file, not the intermediate one.)"""
            nonlocal added_r
            for (int_slug, int_path) in intermediates:
                int_module_ref = (f"{int_slug}:{int_path}:__module__")
                int_module_id = self._entity_id(
                    'Symbol', int_module_ref)
                if not int_module_id:
                    continue
                if self._upsert_relation(
                    from_sym_id, 'uses', int_module_id, 'python'
                ):
                    added_r += 1
                touched_relations.add(
                    (from_sym_id, 'uses', int_module_id)
                )

        for (slug, fp), tree in file_trees_by_file.items():
            local_defs = all_defs_by_file.get((slug, fp), {})
            imports_map = all_imports_by_file.get((slug, fp), {})
            if not local_defs or not imports_map:
                continue
            for name, (sym_id, eref, def_node, enclosing) in \
                    local_defs.items():
                for sub in _iter_call_scope_post(def_node, enclosing):
                    # Three call shapes we can cross-file resolve:
                    #   foo()             — bare Name; check imports_map[foo]
                    #   Cls.method()      — Attribute(Name(Cls), 'method')
                    #                       imports_map[Cls] → target file,
                    #                       look up 'Cls.method' there
                    #   Cls().method()    — same but wrapped in a Call ctor
                    called_name = None
                    imp_root = None       # imports_map key
                    method_attr = None    # for attribute-chain shapes
                    if isinstance(sub.func, ast.Name):
                        called_name = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        func = sub.func
                        # case 2: Cls.method()
                        if isinstance(func.value, ast.Name):
                            imp_root = func.value.id
                            method_attr = func.attr
                        # case 3: Cls().method()
                        elif isinstance(func.value, ast.Call) and \
                                isinstance(func.value.func, ast.Name):
                            imp_root = func.value.func.id
                            method_attr = func.attr
                    if not (called_name or (imp_root and method_attr)):
                        continue
                    if called_name and called_name in local_defs:
                        continue  # same-file already resolved
                    if imp_root and imp_root in local_defs:
                        continue  # local class attribute call

                    chase_ints = []
                    if called_name:
                        imp = imports_map.get(called_name)
                        if not imp:
                            continue
                        (target_slug, target_path,
                         target_symbol_name) = imp
                        chased = _chase_reexport(
                            target_slug, target_path,
                            target_symbol_name, intermediates=[])
                        if not chased:
                            continue
                        (target_slug, target_path,
                         target_symbol_name, chase_ints) = chased
                    else:
                        imp = imports_map.get(imp_root)
                        if not imp:
                            continue
                        target_slug, target_path, root_symbol_name = imp
                        chased = _chase_reexport(
                            target_slug, target_path, root_symbol_name,
                            intermediates=[])
                        if chased:
                            (target_slug, target_path,
                             root_symbol_name, chase_ints) = chased
                        target_symbol_name = f"{root_symbol_name}.{method_attr}"

                    target_defs = all_defs_by_file.get(
                        (target_slug, target_path)
                    )
                    if not target_defs:
                        continue
                    target = target_defs.get(target_symbol_name)
                    if not target:
                        continue
                    target_sym_id = target[0]
                    if self._upsert_relation(
                        sym_id, 'calls', target_sym_id, 'python'
                    ):
                        added_r += 1
                    touched_relations.add(
                        (sym_id, 'calls', target_sym_id)
                    )
                    _emit_reexport_bridges(sym_id, chase_ints)

        # Cross-file inheritance resolution.
        # For each ClassDef with base names, if a base isn't defined
        # locally but is imported, resolve it against the imported
        # file's local_defs and emit Symbol → inherits → Symbol.
        for (slug, fp), class_bases in class_bases_by_file.items():
            imports_map = all_imports_by_file.get((slug, fp), {})
            local_defs = all_defs_by_file.get((slug, fp), {})
            if not class_bases or not imports_map:
                continue
            for class_sym_id, base_names in class_bases:
                for bn in base_names:
                    if bn in local_defs:
                        continue  # same-file already handled
                    imp = imports_map.get(bn)
                    if not imp:
                        continue
                    target_slug, target_path, target_symbol_name = imp
                    chased = _chase_reexport(
                        target_slug, target_path, target_symbol_name,
                        intermediates=[])
                    if not chased:
                        continue
                    (target_slug, target_path,
                     target_symbol_name, chase_ints) = chased
                    target_defs = all_defs_by_file.get(
                        (target_slug, target_path)
                    )
                    if not target_defs:
                        continue
                    target = target_defs.get(target_symbol_name)
                    if not target:
                        continue
                    base_id = target[0]
                    if self._upsert_relation(
                        class_sym_id, 'inherits', base_id, 'python'
                    ):
                        added_r += 1
                    touched_relations.add(
                        (class_sym_id, 'inherits', base_id)
                    )
                    _emit_reexport_bridges(class_sym_id, chase_ints)

        # Cross-file annotation resolution.
        # For each Symbol, re-scan annotations; for names not in
        # local_defs but present in imports_map, emit Symbol → uses →
        # Symbol targeting the imported file's symbol. Same shape as
        # the calls post-pass, just walking annotations.
        def _iter_annotation_names_post(def_node, enclosing):
            if enclosing == '__module__':
                scan_roots = []
                for stmt in def_node.body:
                    if isinstance(stmt, ast.AnnAssign) \
                            and stmt.annotation:
                        scan_roots.append(stmt.annotation)
                for root in scan_roots:
                    for n in ast.walk(root):
                        if isinstance(n, ast.Name):
                            yield n.id
                        elif isinstance(n, ast.Attribute) \
                                and isinstance(n.value, ast.Name):
                            yield n.value.id
            else:
                if not hasattr(def_node, 'args'):
                    return
                scan_roots = []
                for a in list(getattr(def_node.args, 'args', [])) + \
                         list(getattr(def_node.args, 'kwonlyargs',
                                      [])):
                    if a.annotation:
                        scan_roots.append(a.annotation)
                if getattr(def_node, 'returns', None):
                    scan_roots.append(def_node.returns)
                for sub in ast.walk(def_node):
                    if isinstance(sub, ast.AnnAssign) \
                            and sub.annotation:
                        scan_roots.append(sub.annotation)
                for root in scan_roots:
                    for n in ast.walk(root):
                        if isinstance(n, ast.Name):
                            yield n.id
                        elif isinstance(n, ast.Attribute) \
                                and isinstance(n.value, ast.Name):
                            yield n.value.id

        for (slug, fp), tree in file_trees_by_file.items():
            local_defs = all_defs_by_file.get((slug, fp), {})
            imports_map = all_imports_by_file.get((slug, fp), {})
            if not local_defs or not imports_map:
                continue
            for name, (sym_id, eref, def_node, enclosing) in \
                    local_defs.items():
                for anno_name in _iter_annotation_names_post(
                        def_node, enclosing):
                    if anno_name in local_defs:
                        continue
                    imp = imports_map.get(anno_name)
                    if not imp:
                        continue
                    target_slug, target_path, target_symbol_name = imp
                    chased = _chase_reexport(
                        target_slug, target_path, target_symbol_name,
                        intermediates=[])
                    if not chased:
                        continue
                    (target_slug, target_path,
                     target_symbol_name, chase_ints) = chased
                    target_defs = all_defs_by_file.get(
                        (target_slug, target_path)
                    )
                    if not target_defs:
                        continue
                    target = target_defs.get(target_symbol_name)
                    if not target:
                        continue
                    target_sym_id = target[0]
                    if self._upsert_relation(
                        sym_id, 'uses', target_sym_id, 'python'
                    ):
                        added_r += 1
                    touched_relations.add(
                        (sym_id, 'uses', target_sym_id)
                    )
                    _emit_reexport_bridges(sym_id, chase_ints)

        # 1.14 reference-scan pass. For each symbol's body, look at
        # every bare Name and Attribute-root Name. If the name is in
        # imports_map, emit Symbol -> uses -> Symbol (or file-level
        # __module__ if the target isn't a defined name we can
        # resolve). Handles `from db_utils import DB_PATH` where
        # DB_PATH is a constant that gets referenced but never
        # called — previously invisible to dead-imports.
        for (slug, fp), tree in file_trees_by_file.items():
            local_defs = all_defs_by_file.get((slug, fp), {})
            imports_map = all_imports_by_file.get((slug, fp), {})
            if not local_defs or not imports_map:
                continue
            for name, (sym_id, eref, def_node, enclosing) in \
                    local_defs.items():
                # Extract nodes owned by this symbol (module-scope-aware)
                if enclosing == '__module__':
                    scan_stmts = []
                    for stmt in def_node.body:
                        if isinstance(stmt, (
                            ast.FunctionDef, ast.AsyncFunctionDef,
                            ast.ClassDef,
                        )):
                            continue
                        scan_stmts.append(stmt)
                else:
                    scan_stmts = [def_node]
                seen_names_here = set()
                for stmt in scan_stmts:
                    for n in ast.walk(stmt):
                        ref = None
                        if isinstance(n, ast.Name):
                            ref = n.id
                        elif isinstance(n, ast.Attribute) and \
                                isinstance(n.value, ast.Name):
                            ref = n.value.id
                        if not ref or ref in local_defs:
                            continue
                        if ref not in imports_map:
                            continue
                        if ref in seen_names_here:
                            continue
                        seen_names_here.add(ref)
                        t_slug, t_path, t_sym = imports_map[ref]
                        chased = _chase_reexport(
                            t_slug, t_path, t_sym, intermediates=[])
                        if chased:
                            (t_slug, t_path, t_sym, chase_ints) = chased
                        else:
                            chase_ints = []
                        target_defs = all_defs_by_file.get(
                            (t_slug, t_path), {})
                        target = target_defs.get(t_sym)
                        # If target isn't a resolved Symbol (e.g. a
                        # module-level constant that has no Symbol),
                        # fall back to a use of __module__.
                        if target:
                            target_sym_id = target[0]
                        else:
                            mod_ref = f"{t_slug}:{t_path}:__module__"
                            target_sym_id = self._entity_id(
                                'Symbol', mod_ref)
                            if not target_sym_id:
                                continue
                        if target_sym_id == sym_id:
                            continue
                        if self._upsert_relation(
                            sym_id, 'uses', target_sym_id, 'python'
                        ):
                            added_r += 1
                        touched_relations.add(
                            (sym_id, 'uses', target_sym_id)
                        )
                        _emit_reexport_bridges(sym_id, chase_ints)

        # 1.13 __init__.py re-export pass. For every __init__.py
        # file with resolved imports, emit
        #   <init>:__module__ → uses → <target>:<imported_symbol>
        # so that dead-imports doesn't flag purely-composing shims
        # (backup/__init__.py, agent/__init__.py, cli/__init__.py)
        # as importing dead code.
        for (slug, fp), imports_map in all_imports_by_file.items():
            if not fp.endswith('__init__.py'):
                continue
            init_module_ref = f"{slug}:{fp}:__module__"
            init_module_id = self._entity_id('Symbol', init_module_ref)
            if not init_module_id:
                continue
            for imp_name, (t_slug, t_path, t_sym) in imports_map.items():
                target_defs = all_defs_by_file.get((t_slug, t_path), {})
                target = target_defs.get(t_sym)
                if not target:
                    # Chase through further re-exports for chains
                    chased = _chase_reexport(
                        t_slug, t_path, t_sym, intermediates=[])
                    if not chased:
                        continue
                    (t_slug, t_path, t_sym, _) = chased
                    target_defs = all_defs_by_file.get(
                        (t_slug, t_path), {})
                    target = target_defs.get(t_sym)
                    if not target:
                        continue
                target_sym_id = target[0]
                if target_sym_id == init_module_id:
                    continue
                if self._upsert_relation(
                    init_module_id, 'uses', target_sym_id, 'python'
                ):
                    added_r += 1
                touched_relations.add(
                    (init_module_id, 'uses', target_sym_id)
                )

        # Pruning: delete python-authority relations from processed
        # Files (and their Symbols) whose tuples weren't touched this
        # run. Catches stale artifacts from prior ingest bugs — e.g.
        # a phantom logger.py → nixos.py 'imports' edge from an early
        # buggy suffix-match implementation.
        pruned = 0
        if processed_file_ids:
            from db_utils import query_all, execute
            # Collect symbol ids in processed files (for calls pruning).
            processed_sym_ids = set()
            file_id_list = list(processed_file_ids)
            # SQLite has a parameter limit; batch if it gets huge.
            for i in range(0, len(file_id_list), 500):
                batch = file_id_list[i:i+500]
                placeholders = ','.join('?' for _ in batch)
                sym_rows = query_all(
                    f"""SELECT DISTINCT r.to_entity_id AS sid
                          FROM relations r
                         WHERE r.from_entity_id IN ({placeholders})
                           AND r.kind = 'defines'
                           AND r.source_authority = 'python'""",
                    tuple(batch),
                )
                processed_sym_ids.update(row['sid'] for row in sym_rows)
            # Now for each processed file + symbol, find its current
            # python-authority relations and drop untouched ones.
            all_from_ids = processed_file_ids | processed_sym_ids
            for i in range(0, len(all_from_ids), 500):
                batch = list(all_from_ids)[i:i+500]
                placeholders = ','.join('?' for _ in batch)
                cur_relations = query_all(
                    f"""SELECT r.id, r.from_entity_id, r.kind,
                              r.to_entity_id
                         FROM relations r
                        WHERE r.from_entity_id IN ({placeholders})
                          AND r.source_authority = 'python'""",
                    tuple(batch),
                )
                for r_row in cur_relations:
                    tup = (r_row['from_entity_id'], r_row['kind'],
                           r_row['to_entity_id'])
                    if tup not in touched_relations:
                        execute(
                            "DELETE FROM relations WHERE id = ?",
                            (r_row['id'],),
                        )
                        pruned += 1

        prune_suffix = f", {pruned} pruned" if pruned else ""
        print(f"✓ ingest python: +{added_e} symbols, +{added_r} relations, "
              f"{skipped} unparseable{prune_suffix}")
        self._last_counts = {'e': added_e, 'r': added_r, 'x': skipped}
        return 0

    def _ingest_scip(self, args) -> int:
        """Ingest a SCIP index (Sourcegraph Source Code Index Protocol)
        into the entity graph. First non-Python source authority — bridges
        the code-intelligence surface to TypeScript, and via other SCIP
        emitters (scip-go, scip-java, ...) to any language with an indexer.

        v1.2: two-pass adapter.
          Pass 1 emits File→defines→Symbol (mirrors python's discipline:
            per-file __module__ synthetic, colon-delimited external_ref).
            Also builds scip_sym → sym_id AND scip_sym → target_file_id
            maps for cross-file resolution in pass 2.
          Pass 2 walks Document.occurrences[]. For each occurrence with
            symbol_roles bit 1 (Import) set, emits File→imports→File
            from the doc's File to the target's File. For all other
            non-Definition occurrences, emits Symbol→uses→Symbol —
            target resolved via the global map (or per-file lookup for
            `local N` scoped symbols), source = innermost def whose
            enclosing_range contains the ref (defaults to the file's
            __module__ when no def encloses).

        We emit `uses` for non-Definition occurrences and `imports`
        when the Import bit is present. Not `calls` or `inherits` —
        scip-typescript@0.4.0's symbol_roles doesn't distinguish call
        sites from other reads reliably, so a single generic edge kind
        is honest. The dead-imports doctor accepts `uses` as a bridge
        kind alongside `calls`/`inherits`, and the new `imports` edges
        make dead-imports work for TS the same way it works for python.

        Labels get trailing SCIP descriptor cruft (`.`, `()`, `().`)
        stripped for display — but external_refs keep the cruft as-is
        to preserve idempotency across ingest runs. Migrating erefs
        would require a rename dance every runtime updates the display
        format.

        Requires:
            --project SLUG        templedb project to index

        Optional:
            --subdir PATH         index only this subdir (relative to
                                  project root). Needed when a monorepo
                                  has multiple package.json roots and
                                  scip-typescript must run inside one.
            --scip-index PATH     use an existing index.scip file and
                                  skip running scip-typescript. Debug
                                  and re-ingest scenarios.

        Preconditions (adapter does NOT install these):
            - `scip-typescript` and `scip` binaries on PATH
              (packaged in system_config; see docs/SCIP_INGEST_DESIGN.md
              once written).
            - Project checkout at ~/.config/templedb/checkouts/<slug>/
              (`templedb project checkout <slug>` populates it).
            - node_modules present in the subdir being indexed —
              scip-typescript needs it. Run `pnpm install` (or npm)
              first. Adapter does not do this because the right
              command varies per project.

        Prunes File→defines→Symbol edges with source_authority='scip-
        typescript' for processed files whose tuples weren't touched
        this run — mirrors the python adapter's post-pass. Scope-safe:
        only touches SCIP-authored rows, never python's.

        Does NOT re-upsert File entities (git ingest owns them). Files
        emitted by scip-typescript but not tracked by templedb (e.g.
        generated .d.ts stubs, node_modules leaks) are counted as
        skipped and ignored.
        """
        import hashlib
        import json
        import subprocess
        from pathlib import Path
        from db_utils import query_all, execute

        slug = getattr(args, 'project', None)
        if not slug:
            logger.error(
                "ingest scip requires --project SLUG "
                "(e.g. templedb ingest scip --project bza --subdir frontend)"
            )
            return 1
        subdir = getattr(args, 'subdir', None) or None
        existing_index = getattr(args, 'scip_index', None)
        authority = 'scip-typescript'

        added_e = added_r = skipped = pruned = 0
        touched_relations = set()  # (from_id, kind, to_id)
        processed_file_ids = set()

        # --- 1+2. Obtain an index. The checkout is only ever needed as
        # the indexer's working tree, so a caller who already has an
        # index.scip must not be required to materialize one -- that
        # requirement is what used to send people at `project checkout`
        # with the parent directory, whose --force recursively unlinks
        # every other project's sources (see checkout.py).
        if existing_index:
            scip_path = Path(existing_index).expanduser().resolve()
            if not scip_path.exists():
                logger.error(f"--scip-index does not exist: {scip_path}")
                return 1
        else:
            checkout_dir = (
                Path.home() / '.config' / 'templedb' / 'checkouts' / slug
            )
            if not checkout_dir.exists():
                logger.error(
                    f"No checkout at {checkout_dir}. "
                    f"Run: templedb project checkout {slug} {checkout_dir}"
                )
                logger.info(
                    "  (or pass --scip-index PATH to ingest an index you "
                    "already built, which needs no checkout)"
                )
                return 1
            index_root = checkout_dir / subdir if subdir else checkout_dir
            if not index_root.exists():
                logger.error(f"Subdir does not exist: {index_root}")
                return 1
            scip_path = index_root / 'index.scip'
            try:
                subprocess.run(
                    ['scip-typescript', 'index', '--cwd', str(index_root)],
                    check=True, capture_output=True, text=True,
                )
            except FileNotFoundError:
                logger.error(
                    "scip-typescript not on PATH. Package it in "
                    "system_config (see docs/SCIP_INGEST_DESIGN.md), "
                    "or pass --scip-index PATH to skip re-indexing."
                )
                return 1
            except subprocess.CalledProcessError as e:
                logger.error(
                    f"scip-typescript failed (exit {e.returncode}). "
                    f"stderr: {e.stderr[:2000]}"
                )
                return 1
            if not scip_path.exists():
                logger.error(
                    f"scip-typescript succeeded but no index.scip at "
                    f"{scip_path}. Check indexer output."
                )
                return 1

        # --- 3. Convert the binary proto to JSON via the `scip` reader.
        try:
            result = subprocess.run(
                ['scip', 'print', '--json', str(scip_path)],
                check=True, capture_output=True, text=True,
            )
        except FileNotFoundError:
            logger.error(
                "`scip` CLI not on PATH. Install `scip` from nixpkgs."
            )
            return 1
        except subprocess.CalledProcessError as e:
            logger.error(
                f"scip print failed (exit {e.returncode}). "
                f"stderr: {e.stderr[:2000]}"
            )
            return 1

        try:
            index = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            logger.error(f"`scip print --json` output not JSON: {e}")
            return 1

        # --- 4. Two-pass walk of documents.
        #   Pass 1: emit File→defines→Symbol + __module__ (mirrors v1.0
        #           shape), and build scip_symbol → entity_id lookup
        #           tables (one global, one per-file for `local N`).
        #   Pass 2: walk Document.occurrences[], emit Symbol→uses→Symbol.
        # SCIP JSON shape (from scip.proto, snake_case via `scip print --json`):
        #   Index.documents[*].{ relative_path, symbols[], occurrences[] }
        #   SymbolInformation.{ symbol, display_name, kind, ... }
        #   Occurrence.{ range, symbol, symbol_roles, enclosing_range }
        # symbol_roles bit 0 = Definition. All other occurrences are refs.
        # `relative_path` is relative to the indexer's cwd (index_root
        # above); we prepend subdir to reach the project-relative path
        # used by File.external_ref = "{slug}/{project_relative}".
        subdir_prefix = f"{subdir.rstrip('/')}/" if subdir else ""

        # Global scip_symbol → sym_id. Populated from every doc's
        # Symbol[] in pass 1. Used in pass 2 to resolve cross-file
        # references. `local N` symbols are per-file scoped — kept
        # in per-doc dicts (see doc_ctx).
        scip_sym_to_sym_id = {}
        # Global scip_symbol → File entity id. Same lifecycle as above
        # but tracks the File that defines each symbol, so v1.2's
        # File→imports→File emission can resolve Import-role occurrences
        # to their target File without a reverse walk.
        scip_sym_to_file_id = {}
        # Per-doc context for pass 2:
        #   (doc, file_id, project_relative, module_sym_id, file_defs,
        #    local_sym_to_id)
        # file_defs = [(scip_sym, def_range, enclosing_range, sym_id), ...]
        doc_ctx = []

        # SCIP ranges are 3-element [line, start_col, end_col] (single-
        # line) or 4-element [start_line, start_col, end_line, end_col].
        # Normalize to 4-tuple for containment tests.
        def _norm_range(r):
            if not r:
                return None
            if len(r) == 3:
                return (r[0], r[1], r[0], r[2])
            return (r[0], r[1], r[2], r[3])

        def _range_contains(outer, inner):
            o = _norm_range(outer)
            i = _norm_range(inner)
            if not o or not i:
                return False
            if (o[0], o[1]) > (i[0], i[1]):
                return False
            if (i[2], i[3]) > (o[2], o[3]):
                return False
            return True

        def _find_enclosing_sym_id(file_defs, ref_range):
            """Innermost def whose enclosing_range contains ref_range.
            Innermost = smallest span. Returns sym_id or None."""
            if not ref_range:
                return None
            best_id = None
            best_size = None
            for (_, _, enclosing, sym_id) in file_defs:
                if not _range_contains(enclosing, ref_range):
                    continue
                n = _norm_range(enclosing)
                # Approximate size: line_diff * BIG + col_diff.
                size = (n[2] - n[0]) * 100000 + (n[3] - n[1])
                if best_size is None or size < best_size:
                    best_id = sym_id
                    best_size = size
            return best_id

        # --- Pass 1: definitions + cross-file lookup ---
        for doc in index.get('documents', []):
            rel_path = doc.get('relative_path')
            if not rel_path:
                skipped += 1
                continue
            project_relative = f"{subdir_prefix}{rel_path}"
            file_ref = f"{slug}/{project_relative}"
            file_id = self._entity_id('File', file_ref)
            if not file_id:
                # File exists in the checkout but templedb doesn't track
                # it — .d.ts stubs, ignored dirs, or files added after
                # the last `templedb sync`. Silent skip is fine here.
                skipped += 1
                continue
            processed_file_ids.add(file_id)

            # __module__ synthetic — same convention as python ingest.
            # Fallback source symbol in pass 2 when a reference isn't
            # inside any function/class body.
            module_eref = f"{slug}:{project_relative}:__module__"
            if self._upsert_entity(
                'Symbol', module_eref, authority, label='module scope'
            ):
                added_e += 1
            module_sym_id = self._entity_id('Symbol', module_eref)
            if module_sym_id:
                if self._upsert_relation(
                    file_id, 'defines', module_sym_id, authority
                ):
                    added_r += 1
                touched_relations.add(
                    (file_id, 'defines', module_sym_id)
                )

            seen_erefs_this_file = set()
            # `local N` symbols never appear in another file's
            # occurrences, so tracked here instead of the global map.
            local_sym_to_id = {}

            for sym in doc.get('symbols', []):
                scip_sym = sym.get('symbol')
                if not scip_sym:
                    continue
                display = sym.get('display_name') or scip_sym.rsplit('/', 1)[-1]
                eref = f"{slug}:{project_relative}:{display}"
                # Overloaded names in the same file collide on display.
                # Disambiguate with a stable 8-char hash of the SCIP
                # symbol string. Keeps the primary eref clean while
                # making collisions distinguishable and idempotent.
                if eref in seen_erefs_this_file:
                    h = hashlib.sha1(scip_sym.encode()).hexdigest()[:8]
                    eref = f"{slug}:{project_relative}:{display}#{h}"
                seen_erefs_this_file.add(eref)

                # Strip SCIP descriptor cruft for display only. Erefs
                # keep the raw display to remain idempotent across runs.
                label_display = display.rstrip('.').rstrip(')').rstrip('(')
                label = f"scip {label_display}" if label_display else "scip (anonymous)"
                if self._upsert_entity(
                    'Symbol', eref, authority, label=label
                ):
                    added_e += 1
                sym_id = self._entity_id('Symbol', eref)
                if sym_id:
                    if self._upsert_relation(
                        file_id, 'defines', sym_id, authority
                    ):
                        added_r += 1
                    touched_relations.add((file_id, 'defines', sym_id))
                    # Track for pass 2 target resolution.
                    if scip_sym.startswith('local '):
                        local_sym_to_id[scip_sym] = sym_id
                    else:
                        scip_sym_to_sym_id[scip_sym] = sym_id
                        # v1.2: also record which File defines this
                        # symbol so Import-role occurrences can resolve
                        # to the target File without a reverse walk.
                        scip_sym_to_file_id[scip_sym] = file_id

            # Build file_defs from Definition occurrences (need
            # enclosing_range for pass 2's containment test).
            file_defs = []
            for occ in doc.get('occurrences', []):
                roles = occ.get('symbol_roles', 0)
                if not (roles & 1):
                    continue
                occ_sym = occ.get('symbol')
                if not occ_sym:
                    continue
                occ_sym_id = (
                    local_sym_to_id.get(occ_sym)
                    or scip_sym_to_sym_id.get(occ_sym)
                )
                if not occ_sym_id:
                    continue
                # Some defs have no enclosing_range (top-level consts,
                # module-scope decorators). Fall back to the def's own
                # range so it can at least contain itself.
                enclosing = occ.get('enclosing_range') or occ.get('range')
                file_defs.append(
                    (occ_sym, occ.get('range'), enclosing, occ_sym_id)
                )

            doc_ctx.append((
                doc, file_id, project_relative,
                module_sym_id, file_defs, local_sym_to_id,
            ))

        # --- Pass 2: emit File→imports→File and Symbol→uses→Symbol ---
        # For each doc's occurrences:
        #   symbol_roles bit 0 (Definition, value 1) — already handled
        #     in pass 1 via Document.symbols[].
        #   All other non-Definition occurrences — emit
        #     Symbol(enclosing def or __module__) → uses → Symbol(target).
        # In addition, ANY cross-file reference (target defined in
        # another File in this index) implies a File→imports→File edge.
        # scip-typescript@0.4.0 doesn't populate the Import role bit —
        # it emits symbol_roles=0 for every reference — so we can't use
        # that as a filter. Instead we infer: if a file references a
        # symbol whose definition lives in another file, that's a
        # static dependency, which is what dead-imports doctor needs.
        # This is a superset of pure `import` statements (also catches
        # inline uses like `foo.bar` where foo is imported), but for
        # dead-imports purposes that's the desired semantics.
        for (doc, file_id, project_relative, module_sym_id,
             file_defs, local_sym_to_id) in doc_ctx:
            # target_file_id -> whether ANY reference to it survives type
            # erasure. Collected across the whole document before
            # emitting, because the old code emitted on the first
            # cross-file reference and then deduped: if that first
            # reference happened to be a type and a later one was a
            # constructor call, the file would have been mislabelled
            # type-only for good. Order of occurrences is not something
            # to depend on.
            import_targets = {}
            for occ in doc.get('occurrences', []):
                roles = occ.get('symbol_roles', 0)
                if roles & 1:
                    continue  # definitions already handled in pass 1
                target_scip = occ.get('symbol')
                if not target_scip:
                    continue

                # v1.2: infer File→imports→File edge from any cross-file
                # reference. Locals never cross files; skip. Only fire
                # if we resolved the target to a File in this index.
                if not target_scip.startswith('local '):
                    target_file_id = scip_sym_to_file_id.get(target_scip)
                    if target_file_id and target_file_id != file_id:
                        import_targets[target_file_id] = (
                            import_targets.get(target_file_id, False)
                            or self._scip_ref_is_runtime(target_scip)
                        )

            # The edge is still emitted for type-only imports -- the
            # dead-imports doctor needs to see them or it would report a
            # live `import type` as unused. It is annotated instead, and
            # the cycle check skips annotated edges.
                # Resolve target — locals are file-scoped, globals via
                # the cross-file map.
                if target_scip.startswith('local '):
                    target_id = local_sym_to_id.get(target_scip)
                else:
                    target_id = scip_sym_to_sym_id.get(target_scip)
                if not target_id:
                    # External to the index (npm dep, DOM lib, etc.) or
                    # forward ref before its file processed. Silent skip.
                    continue

                # Find the innermost defining symbol whose enclosing_range
                # contains this reference. Falls back to file's __module__
                # for module-scope refs (imports, top-level statements).
                source_id = _find_enclosing_sym_id(
                    file_defs, occ.get('range')
                ) or module_sym_id
                if not source_id or source_id == target_id:
                    continue

                if self._upsert_relation(
                    source_id, 'uses', target_id, authority
                ):
                    added_r += 1
                touched_relations.add((source_id, 'uses', target_id))

            # Emitted after the occurrence loop, not inside it, so that
            # a later runtime reference can upgrade an edge first seen
            # as type-only. Must stay outside: `uses` above is per
            # occurrence and depends on `occ`.
            # A file with no module syntax cannot import anything, so
            # every inferred edge FROM it is wrong. Checked once per
            # document rather than per target. See
            # `_scip_file_is_module`.
            #
            # `file_id` in this loop is a graph entity id. The gate reads
            # file content, which is keyed by project_files.id -- passing
            # the entity id found no content, and no content means
            # "assume a module", so the gate never fired.
            if import_targets and not self._scip_file_is_module(
                    self._project_file_id(slug, project_relative)):
                logger.debug(
                    "scip: %s has no module syntax; dropping %d inferred "
                    "imports edge(s) — script-scope references are not "
                    "imports", doc.get('relative_path'), len(import_targets))
                import_targets = {}

            for target_file_id, is_runtime in import_targets.items():
                attrs = None if is_runtime else {'type_only': True}
                if self._upsert_relation(
                    file_id, 'imports', target_file_id, authority,
                    attributes=attrs,
                ):
                    added_r += 1
                touched_relations.add(
                    (file_id, 'imports', target_file_id)
                )

        # --- 5. Prune stale scip-authority edges (defines, uses, imports).
        # Two-pass, mirrors python adapter's discipline:
        #   1. Find every Symbol we defined this run (via defines edges
        #      from processed Files).
        #   2. Delete any defines/uses/imports edge from a processed File
        #      or Symbol whose (from, kind, to) tuple wasn't touched.
        # The heading said "defines + uses" while the query below has
        # always covered 'imports' too. That matters now: it is what
        # makes dropping an inferred imports edge in pass 4 actually
        # REMOVE the stale row rather than merely stop refreshing it.
        # Scoped to source_authority='scip-typescript' — cannot touch
        # python-authored edges on shared entities.
        if processed_file_ids:
            file_id_list = list(processed_file_ids)
            processed_sym_ids = set()
            for i in range(0, len(file_id_list), 500):
                batch = file_id_list[i:i+500]
                placeholders = ','.join('?' for _ in batch)
                sym_rows = query_all(
                    f"""SELECT DISTINCT r.to_entity_id AS sid
                          FROM relations r
                         WHERE r.from_entity_id IN ({placeholders})
                           AND r.kind = 'defines'
                           AND r.source_authority = ?""",
                    tuple(batch) + (authority,),
                )
                processed_sym_ids.update(row['sid'] for row in sym_rows)
            all_from_ids = list(processed_file_ids | processed_sym_ids)
            for i in range(0, len(all_from_ids), 500):
                batch = all_from_ids[i:i+500]
                placeholders = ','.join('?' for _ in batch)
                cur_relations = query_all(
                    f"""SELECT r.id, r.from_entity_id, r.kind,
                              r.to_entity_id
                         FROM relations r
                        WHERE r.from_entity_id IN ({placeholders})
                          AND r.kind IN ('defines', 'uses', 'imports')
                          AND r.source_authority = ?""",
                    tuple(batch) + (authority,),
                )
                for r_row in cur_relations:
                    tup = (
                        r_row['from_entity_id'],
                        r_row['kind'],
                        r_row['to_entity_id'],
                    )
                    if tup not in touched_relations:
                        execute(
                            "DELETE FROM relations WHERE id = ?",
                            (r_row['id'],),
                        )
                        pruned += 1

        prune_suffix = f", {pruned} pruned" if pruned else ""
        print(
            f"✓ ingest scip: +{added_e} symbols, +{added_r} relations, "
            f"{skipped} untracked{prune_suffix}"
        )
        self._last_counts = {'e': added_e, 'r': added_r, 'x': skipped}
        return 0

    def _ingest_mirrors(self, args) -> int:
        """Ingest File → :mirrored-at → MirrorLocation relations.

        For each active project_files row, probe the standard mirror
        locations on disk (checkout, edit-workspace) and record a
        MirrorLocation entity + a :mirrored-at relation carrying the
        current filesystem hash + rule name in attributes_json.

        Skips locations that don't exist on disk (not every project has
        an edit-workspace open; missing != drifted).

        Design: reports/2026-09-19-2012-declarative-reframe-*.html §5.
        Minimum viable — only checkout + edit-workspace kinds. Later
        iterations add home-manager-overlay and symlink kinds.
        """
        import hashlib as _hashlib
        import json as _json
        from pathlib import Path as _Path
        from db_utils import query_all, query_one, execute

        added_e = 0
        added_r = 0
        refreshed = 0

        # Rules — declared, not hardcoded per-loop. Adding a new
        # mirror kind is one entry here.
        rules = [
            ('checkout',
             _Path.home() / '.config/templedb/checkouts',
             'materialize'),
            ('edit-workspace',
             _Path.home() / '.config/templedb/edit-workspaces',
             'edit-workspace'),
        ]

        files = query_all(
            """SELECT pf.id AS file_id, pf.file_path,
                      p.slug AS slug, fc.content_hash AS db_hash
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
            LEFT JOIN file_contents fc
                   ON fc.file_id = pf.id AND fc.is_current = 1
                WHERE pf.status = 'active'"""
        )

        for row in files:
            file_eref = f"{row['slug']}:{row['file_path']}"
            # File entity should already exist from the git ingest.
            file_ent = query_one(
                "SELECT id FROM entities WHERE kind='File' AND external_ref=?",
                (file_eref,),
            )
            if not file_ent:
                # Fresh file the git ingest hasn't seen yet — create
                # the File entity so the relation has somewhere to
                # point. Non-authoritative; git ingest will refresh.
                if self._upsert_entity(
                    'File', file_eref, 'templedb',
                    label=row['file_path'],
                ):
                    added_e += 1
                file_ent = query_one(
                    "SELECT id FROM entities WHERE kind='File' "
                    "AND external_ref=?",
                    (file_eref,),
                )
                if not file_ent:
                    continue

            for rule_name, root, derivation_rule in rules:
                disk_path = root / row['slug'] / row['file_path']
                if not disk_path.exists() or not disk_path.is_file():
                    continue
                try:
                    fs_hash = _hashlib.sha256(
                        disk_path.read_bytes()
                    ).hexdigest()
                except OSError:
                    continue

                loc_eref = f"{rule_name}:{row['slug']}:{row['file_path']}"
                loc_label = f"{rule_name} · {row['slug']}/{row['file_path']}"
                if self._upsert_entity(
                    'MirrorLocation', loc_eref, 'machine',
                    label=loc_label,
                ):
                    added_e += 1

                loc_ent = query_one(
                    "SELECT id FROM entities WHERE kind='MirrorLocation' "
                    "AND external_ref=?",
                    (loc_eref,),
                )
                if not loc_ent:
                    continue

                # Upsert relation with attributes_json carrying the
                # current hash + drift status.
                attrs = _json.dumps({
                    'rule': derivation_rule,
                    'fs_hash': fs_hash,
                    'db_hash': row['db_hash'],
                    'drift': (row['db_hash'] is not None
                              and fs_hash != row['db_hash']),
                    'root': str(root),
                })
                existing = query_one(
                    """SELECT id FROM relations
                        WHERE from_entity_id=? AND kind=?
                          AND to_entity_id=?""",
                    (file_ent['id'], 'mirrored-at', loc_ent['id']),
                )
                if existing:
                    execute(
                        """UPDATE relations
                              SET observed_at = datetime('now'),
                                  attributes_json = ?
                            WHERE id = ?""",
                        (attrs, existing['id']),
                    )
                    refreshed += 1
                else:
                    execute(
                        """INSERT INTO relations
                               (from_entity_id, kind, to_entity_id,
                                source_authority, attributes_json,
                                sync_scope)
                             VALUES (?, ?, ?, ?, ?, ?)""",
                        (file_ent['id'], 'mirrored-at', loc_ent['id'],
                         'machine', attrs, 'machine-local'),
                    )
                    added_r += 1

        print(f"  MirrorLocation entities: +{added_e}")
        print(f"  mirrored-at relations:   +{added_r} new, "
              f"{refreshed} refreshed")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_deploy(self, args) -> int:
        """Ingest deployment_history as first-class Deployment span.

        Deployment is a junction with its own identity + lifecycle
        (status: in_progress / success / failed / rolled_back) plus
        timestamps, per the schema-report's Phase 3 promotion queue.
        We don't need a migration because deployment_history already
        carries all this — just wire it into the entity graph.

        Emits:
          Deployment entities (kind='Deployment',
              external_ref=deployment_history.id as string,
              source_authority='templedb')
          Deployment → targets → Machine (via target_name)
          Deployment → from-commit → Commit (fuzzy match on commit_hash)
        """
        from db_utils import query_all
        added_e, added_r = 0, 0

        deployments = query_all(
            """SELECT id, project_id, target_name, deployment_type,
                      commit_hash, status, started_at, completed_at,
                      duration_ms, deployed_by
                 FROM deployment_history"""
        )
        for d in deployments:
            eref = str(d['id'])
            # Nice compact label: 'zMothership2 deploy (success)'
            status_marker = {
                'success': '✓', 'failed': '✗',
                'rolled_back': '↩', 'in_progress': '⋯',
            }.get(d['status'], '?')
            label = (f"{d['target_name']} {d['deployment_type']} "
                     f"{status_marker}")
            if self._upsert_entity('Deployment', eref, 'templedb',
                                   label=label):
                added_e += 1

        # Deployment → targets → Machine
        for d in deployments:
            from_id = self._entity_id('Deployment', str(d['id']))
            to_id = self._entity_id('Machine', d['target_name'])
            if from_id and to_id:
                if self._upsert_relation(from_id, 'targets',
                                         to_id, 'templedb'):
                    added_r += 1

        # Deployment → from-commit → Commit (fuzzy match)
        for d in deployments:
            if not d['commit_hash']:
                continue
            from_id = self._entity_id('Deployment', str(d['id']))
            if not from_id:
                continue
            commit_rows = query_all(
                """SELECT external_ref FROM entities
                    WHERE kind = 'Commit'
                      AND (external_ref LIKE '%/' || ?
                           OR LOWER(external_ref) LIKE '%/' || LOWER(?))
                    LIMIT 1""",
                (d['commit_hash'], d['commit_hash']),
            )
            if commit_rows:
                to_id = self._entity_id(
                    'Commit', commit_rows[0]['external_ref']
                )
                if to_id:
                    if self._upsert_relation(
                        from_id, 'from-commit', to_id, 'templedb'
                    ):
                        added_r += 1

        print(f"✓ ingest deploy: +{added_e} entities, "
              f"+{added_r} relations")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_git(self, args) -> int:
        """Ingest git-authority entities: File, Commit + contains edges.

        Reads from project_files and vcs_commits. Derives Commit
        -> contains -> File relations from vcs_file_states."""
        from db_utils import query_all
        added_e, added_r = 0, 0

        # Files
        files = query_all(
            """SELECT pf.id, pf.file_path, p.slug
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                WHERE pf.status = 'active'"""
        )
        for f in files:
            eref = f"{f['slug']}/{f['file_path']}"
            if self._upsert_entity('File', eref, 'git', label=f['file_path']):
                added_e += 1

        # Commits
        commits = query_all(
            """SELECT c.id, c.commit_hash, c.commit_message,
                      p.slug
                 FROM vcs_commits c
                 JOIN vcs_branches b ON b.id = c.branch_id
                 JOIN projects p     ON p.id = b.project_id"""
        )
        for c in commits:
            eref = f"{c['slug']}/{c['commit_hash']}"
            summary = (c['commit_message'] or '').split('\n', 1)[0][:80]
            if self._upsert_entity('Commit', eref, 'git', label=summary):
                added_e += 1

        # Q4 dual-write: backfill Commit.attributes_json from the two
        # sidecar tables vcs_commit_parents and vcs_commit_metadata.
        # Both are still the write-of-record; this is stage 1 of the
        # expand/read-migrate/contract pattern proposed in the parallel-
        # session Q4 answer. New consumers can read attributes_json
        # instead of joining sidecar tables.
        import json
        sidecar_data = {}
        parents = query_all(
            """SELECT cp.commit_id,
                      parent.commit_hash AS parent_hash,
                      cp.parent_order
                 FROM vcs_commit_parents cp
                 JOIN vcs_commits parent
                   ON parent.id = cp.parent_commit_id
                ORDER BY cp.commit_id, cp.parent_order"""
        )
        for p in parents:
            sd = sidecar_data.setdefault(p['commit_id'], {})
            sd.setdefault('parents', []).append(p['parent_hash'])

        metadata = query_all(
            """SELECT commit_id, intent, change_type, scope,
                      is_breaking, breaking_change_description
                 FROM vcs_commit_metadata"""
        )
        for m in metadata:
            sd = sidecar_data.setdefault(m['commit_id'], {})
            meta = {}
            if m['intent']:      meta['intent'] = m['intent']
            if m['change_type']: meta['change_type'] = m['change_type']
            if m['scope']:       meta['scope'] = m['scope']
            if m['is_breaking']:
                meta['is_breaking'] = bool(m['is_breaking'])
                if m['breaking_change_description']:
                    meta['breaking_change_description'] = \
                        m['breaking_change_description']
            if meta:
                sd['metadata'] = meta

        if sidecar_data:
            # We keep a commit_id → external_ref map for the update pass
            commit_id_to_ref = {
                c['id']: f"{c['slug']}/{c['commit_hash']}" for c in commits
            }
            from db_utils import execute
            for cid, attrs in sidecar_data.items():
                ref = commit_id_to_ref.get(cid)
                if not ref:
                    continue
                # Only update if it changes anything — the archive
                # trigger doesn't fire on attributes_json changes
                # (trigger watches label/source_authority only),
                # so unconditional updates would be silent.
                execute(
                    """UPDATE entities
                          SET attributes_json = ?
                        WHERE kind = 'Commit' AND external_ref = ?""",
                    (json.dumps(attrs, sort_keys=True), ref),
                )

        # Commit -> contains -> File edges via vcs_file_states
        contains = query_all(
            """SELECT DISTINCT
                      p.slug || '/' || c.commit_hash AS commit_ref,
                      p.slug || '/' || pf.file_path  AS file_ref
                 FROM vcs_file_states vfs
                 JOIN vcs_commits c   ON c.id = vfs.commit_id
                 JOIN project_files pf ON pf.id = vfs.file_id
                 JOIN vcs_branches b  ON b.id = c.branch_id
                 JOIN projects p      ON p.id = b.project_id"""
        )
        for row in contains:
            from_id = self._entity_id('Commit', row['commit_ref'])
            to_id = self._entity_id('File', row['file_ref'])
            if from_id and to_id:
                if self._upsert_relation(from_id, 'contains', to_id, 'git'):
                    added_r += 1

        print(f"✓ ingest git: +{added_e} entities, +{added_r} relations")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_agent(self, args) -> int:
        """Ingest agent-runtime authority: AgentSession + owns edges to
        their EditIntents (populated by _ingest_intent)."""
        from db_utils import query_all
        added_e, added_r = 0, 0

        sessions = query_all(
            """SELECT s.id, s.session_uuid, s.title, s.status, p.slug
                 FROM agent_sessions s
                 LEFT JOIN projects p ON p.id = s.project_id"""
        )
        for s in sessions:
            eref = str(s['session_uuid'])
            label = s['title'] or f"session {s['id']}"
            if self._upsert_entity('AgentSession', eref,
                                   'agent-runtime', label=label):
                added_e += 1

        # AgentSession -> proposed -> EditIntent
        # (EditIntent entities must exist — run intent ingest first
        # or as part of --all)
        proposals = query_all(
            """SELECT s.session_uuid AS suid, i.id AS iid
                 FROM edit_intents i
                 JOIN agent_sessions s ON s.id = i.session_id"""
        )
        for row in proposals:
            from_id = self._entity_id('AgentSession', row['suid'])
            to_id = self._entity_id('EditIntent', str(row['iid']))
            if from_id and to_id:
                if self._upsert_relation(from_id, 'proposed',
                                         to_id, 'agent-runtime'):
                    added_r += 1

        # ToolCall entities (Phase 3 span extracted from agent_events
        # via migration 094). Each tool_calls row becomes a ToolCall
        # entity; the AgentSession that ran it gets a `invoked` edge.
        # See docs/ENTITY_GRAPH_DESIGN.md — ToolCall is a first-class
        # span AgentRun ← ToolCall → Tool.
        tool_calls = query_all(
            """SELECT tc.id, tc.tool_name, tc.status,
                      s.session_uuid AS suid
                 FROM tool_calls tc
                 JOIN agent_runs ar ON ar.id = tc.run_id
                 JOIN agent_sessions s ON s.id = ar.session_id"""
        )
        for tc in tool_calls:
            eref = str(tc['id'])
            label = f"{tc['tool_name']} ({tc['status']})"
            if self._upsert_entity('ToolCall', eref,
                                   'agent-runtime', label=label):
                added_e += 1

        # AgentSession → invoked → ToolCall
        for tc in tool_calls:
            from_id = self._entity_id('AgentSession', tc['suid'])
            to_id = self._entity_id('ToolCall', str(tc['id']))
            if from_id and to_id:
                if self._upsert_relation(from_id, 'invoked',
                                         to_id, 'agent-runtime'):
                    added_r += 1

        # ---- Session: the vcs_sessions row as a first-class entity ----
        #
        # Sessions are load-bearing for staging, checkout ownership,
        # commit scoping and dev-mode tree selection, and until now the
        # graph had no node for one. AgentSession existed; the thing
        # that actually owns a tree and scopes a commit did not. So
        # "what did session 1044 do" was four ad-hoc joins every time,
        # and the question comes up constantly when two agents share a
        # host.
        #
        # Two edges, each a real FK:
        #   Session -opened->   Checkout   (checkouts.session_id)
        #   Session -proposed-> EditIntent (edit_intents.session_id)
        #
        # Deliberately NOT Session -committed-> Commit, despite
        # vcs_commits.session_id existing and looking like exactly that
        # FK. It is not provenance, it is visibility: a non-NULL
        # session_id marks a commit as private to that session, and
        # publish_session_head sets it back to NULL once the commit
        # becomes shared. Only 7 of 1,126 commits carry one at any
        # moment, and an edge built on it would delete itself on
        # publish — the graph would quietly lose the link precisely
        # when the work became real.
        #
        # The relationship is still answerable, and honestly:
        #   Session -proposed-> EditIntent -applied-to-> Commit
        # which is 614 live edges since migration 127 started writing
        # applied_commit_id. Two hops that are always true beat one hop
        # that evaporates.
        #
        # Also NOT Session -ran-> AgentSession. vcs_sessions and
        # agent_sessions have no FK between them — different subsystems
        # that never agreed on an identifier — so the only way to link
        # them is guessing from host and time overlap. Manufacturing
        # provenance is the one thing this graph must not do. Closing
        # it means giving the agent runtime a vcs session id, not
        # inferring one here.
        # Checkout entities first — the Session edges below point at
        # them, and _entity_id silently returns None for a kind that
        # does not exist yet, which would drop the edge without saying
        # so.
        for ck in query_all(
                """SELECT c.id, c.checkout_path, c.kind, c.is_active,
                          p.slug
                     FROM checkouts c
                     JOIN projects p ON p.id = c.project_id"""):
            label = (f"{ck['slug']}: {ck['kind']} "
                     f"{'' if ck['is_active'] else '(inactive) '}"
                     f"{ck['checkout_path']}")
            if self._upsert_entity('Checkout', str(ck['id']),
                                   'templedb', label=label):
                added_e += 1

        sess = query_all(
            """SELECT id, name, author, host, started_at, ended_at
                 FROM vcs_sessions"""
        )
        for s in sess:
            eref = str(s['id'])
            state = 'active' if not s['ended_at'] else 'ended'
            label = (f"{s['name'] or 'session'} #{s['id']} "
                     f"({s['author'] or '?'}@{s['host'] or '?'}, {state})")
            if self._upsert_entity('Session', eref, 'templedb', label=label):
                added_e += 1

        for rel, sql, to_kind in (
            ('opened',
             "SELECT session_id AS sid, id AS tid FROM checkouts "
             "WHERE session_id IS NOT NULL", 'Checkout'),
            ('proposed',
             "SELECT session_id AS sid, id AS tid FROM edit_intents "
             "WHERE session_id IS NOT NULL", 'EditIntent'),
        ):
            for row in query_all(sql):
                from_id = self._entity_id('Session', str(row['sid']))
                to_id = self._entity_id(to_kind, str(row['tid']))
                if from_id and to_id:
                    if self._upsert_relation(from_id, rel, to_id, 'templedb'):
                        added_r += 1

        print(f"✓ ingest agent: +{added_e} entities, +{added_r} relations")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_intent(self, args) -> int:
        """Ingest EditIntent entities. Adds `applied-to -> Commit`
        edges when applied_commit_id is set."""
        from db_utils import query_all
        added_e, added_r = 0, 0

        intents = query_all(
            """SELECT i.id, i.status, i.file_path,
                      i.applied_commit_id,
                      p.slug AS project_slug
                 FROM edit_intents i
                 JOIN projects p ON p.id = i.project_id"""
        )
        for it in intents:
            label = f"{it['project_slug']}/{it['file_path']} ({it['status']})"
            if self._upsert_entity('EditIntent', str(it['id']),
                                   'templedb', label=label):
                added_e += 1

        # EditIntent -> applied-to -> Commit
        for it in intents:
            if it['applied_commit_id']:
                commit_row = self._commit_ref_from_id(
                    it['applied_commit_id'])
                if commit_row:
                    from_id = self._entity_id('EditIntent', str(it['id']))
                    to_id = self._entity_id('Commit', commit_row)
                    if from_id and to_id:
                        if self._upsert_relation(from_id, 'applied-to',
                                                 to_id, 'templedb'):
                            added_r += 1

        print(f"✓ ingest intent: +{added_e} entities, +{added_r} relations")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_nix(self, args) -> int:
        """Ingest nix-authority entities: StorePath, Derivation, AstBuild
        + their relations.

        Reads three existing tables:
          nix_store_paths — populated by earlier nix-store scans
          ast_builds      — first-class span (Commit ← Build → StorePath)
                            per docs/ENTITY_GRAPH_DESIGN.md

        Emits:
          StorePath entities (kind='StorePath', external_ref=store_path)
          Derivation entities (kind='Derivation', external_ref=deriver
                                store path when present)
          AstBuild entities (kind='AstBuild',
                             external_ref='{host}/{output_hash}')

        Relations:
          StorePath → built-by → Derivation (from nix_store_paths.deriver)
          AstBuild → produces → StorePath (from ast_builds.output_path)
          AstBuild → built-for-host → the host is stored on the entity
                                       label, not a relation

        Note: ast_builds does NOT currently carry a commit_hash column,
        so we can't emit AstBuild → built-from → Commit yet. That would
        need a schema change (add commit_hash to ast_builds, or join
        via config_nodes → commit). Deferred to a follow-up.
        """
        from db_utils import query_all
        added_e, added_r = 0, 0

        # 1. StorePath entities from nix_store_paths.
        paths = query_all(
            """SELECT store_path, store_hash, name, deriver, is_valid,
                      nar_size, closure_size, last_seen_at
                 FROM nix_store_paths
                WHERE is_valid = 1"""
        )
        for p in paths:
            label = f"{p['name']} ({p['store_hash'][:8]})"
            if self._upsert_entity('StorePath', p['store_path'],
                                   'nix', label=label):
                added_e += 1

        # 2. Derivation entities from unique nix_store_paths.deriver.
        derivers = query_all(
            """SELECT DISTINCT deriver
                 FROM nix_store_paths
                WHERE deriver IS NOT NULL
                  AND is_valid = 1"""
        )
        for d in derivers:
            drv = d['deriver']
            # Derivation label: strip /nix/store/<hash>- prefix
            label = drv.split('/')[-1] if '/' in drv else drv
            if self._upsert_entity('Derivation', drv, 'nix', label=label):
                added_e += 1

        # 3. StorePath → built-by → Derivation relations
        deriver_pairs = query_all(
            """SELECT store_path, deriver
                 FROM nix_store_paths
                WHERE deriver IS NOT NULL AND is_valid = 1"""
        )
        for row in deriver_pairs:
            sp_id = self._entity_id('StorePath', row['store_path'])
            drv_id = self._entity_id('Derivation', row['deriver'])
            if sp_id and drv_id:
                if self._upsert_relation(sp_id, 'built-by', drv_id, 'nix'):
                    added_r += 1

        # 4. AstBuild entities (first-class span).
        builds = query_all(
            """SELECT id, output_hash, host_name, output_path,
                      nix_buildable, generated_at
                 FROM ast_builds"""
        )
        for b in builds:
            eref = f"{b['host_name']}/{b['output_hash']}"
            buildable = ('' if b['nix_buildable'] is None
                        else ' ✓' if b['nix_buildable']
                        else ' ✗')
            label = (f"{b['host_name']} "
                     f"({b['output_hash'][:12]}){buildable}")
            if self._upsert_entity('AstBuild', eref, 'nix',
                                   label=label):
                added_e += 1

        # 5. AstBuild → produces → StorePath relations
        for b in builds:
            eref = f"{b['host_name']}/{b['output_hash']}"
            from_id = self._entity_id('AstBuild', eref)
            to_id = self._entity_id('StorePath', b['output_path'])
            if from_id and to_id:
                if self._upsert_relation(from_id, 'produces',
                                         to_id, 'nix'):
                    added_r += 1

        # NOT YET: AstBuild → built-from → Commit
        #
        # I tried bridging via nix_generations
        # (Generation.toplevel_path == AstBuild.output_path,
        # then use Generation.commit_hash) but the data doesn't
        # support it: ast_builds.output_path is the local emit
        # directory (~/.config/templedb/ast-builds/<host>/<hash>),
        # not the nix-store system closure. Different concept.
        #
        # To wire this properly requires either:
        #   (a) adding a commit_hash column to ast_builds and
        #       populating at emit time in ast_build_service, OR
        #   (b) storing commit_hash inside manifest_json and joining
        #       through that.
        #
        # Deferred to a follow-up. The path exists via 3 hops
        # (AstBuild → produces → StorePath ← installs ← Generation
        # → built-from → Commit) so nothing is unreachable.

        # 6a. Machine entities from fleet_machines (source_authority=
        #     templedb, since fleet is our own config).
        machines = query_all(
            """SELECT machine_name, machine_uuid, target_host,
                      system_type
                 FROM fleet_machines"""
        )
        for m in machines:
            eref = m['machine_name']
            label = (f"{m['machine_name']}"
                     f" ({m['target_host']})" if m['target_host']
                     else m['machine_name'])
            if self._upsert_entity('Machine', eref, 'templedb',
                                   label=label):
                added_e += 1

        # 6b. Machine entities from nix_generations.machine_name for
        #     any hosts not in fleet_machines. These are NixOS host
        #     names observed via generation records — source_authority
        #     is 'nix' (the nix-generation scan told us they exist).
        #     Covers zMothership2, zStation, etc. — configured but
        #     not registered as fleet targets.
        observed_hosts = query_all(
            """SELECT DISTINCT machine_name FROM nix_generations"""
        )
        for h in observed_hosts:
            if self._entity_id('Machine', h['machine_name']):
                continue  # already covered by fleet_machines path
            if self._upsert_entity('Machine', h['machine_name'], 'nix',
                                   label=f"{h['machine_name']} "
                                         f"(via nix generations)"):
                added_e += 1

        # 7. Generation entities from nix_generations.
        #    Rich span: Machine ← Generation → Commit + StorePath
        gens = query_all(
            """SELECT id, machine_name, generation_number,
                      commit_hash, toplevel_path,
                      switched_at, switch_success
                 FROM nix_generations"""
        )
        for g in gens:
            eref = f"{g['machine_name']}/gen-{g['generation_number']}"
            marker = '' if g['switch_success'] else ' ✗'
            label = (f"{g['machine_name']} gen "
                     f"{g['generation_number']}{marker}")
            if self._upsert_entity('Generation', eref, 'nix',
                                   label=label):
                added_e += 1

        # 8. Machine → ran → Generation
        for g in gens:
            from_id = self._entity_id('Machine', g['machine_name'])
            to_id = self._entity_id(
                'Generation',
                f"{g['machine_name']}/gen-{g['generation_number']}"
            )
            if from_id and to_id:
                if self._upsert_relation(from_id, 'ran', to_id, 'nix'):
                    added_r += 1

        # 9. Generation → built-from → Commit (when commit_hash known
        #    and a matching Commit entity exists).
        for g in gens:
            if not g['commit_hash']:
                continue
            from_id = self._entity_id(
                'Generation',
                f"{g['machine_name']}/gen-{g['generation_number']}"
            )
            if not from_id:
                continue
            # Match commit_hash against Commit entities. External_ref
            # is 'project_slug/hash', so we need a fuzzy match.
            commit_rows = query_all(
                """SELECT external_ref FROM entities
                    WHERE kind = 'Commit'
                      AND (external_ref LIKE '%/' || ?
                           OR LOWER(external_ref) LIKE '%/' || LOWER(?))
                    LIMIT 1""",
                (g['commit_hash'], g['commit_hash']),
            )
            if commit_rows:
                to_id = self._entity_id(
                    'Commit', commit_rows[0]['external_ref']
                )
                if to_id:
                    if self._upsert_relation(
                        from_id, 'built-from', to_id, 'nix'
                    ):
                        added_r += 1

        # 10. Generation → installs → StorePath (via toplevel_path)
        for g in gens:
            if not g['toplevel_path']:
                continue
            from_id = self._entity_id(
                'Generation',
                f"{g['machine_name']}/gen-{g['generation_number']}"
            )
            to_id = self._entity_id('StorePath', g['toplevel_path'])
            if from_id and to_id:
                if self._upsert_relation(from_id, 'installs',
                                         to_id, 'nix'):
                    added_r += 1

        print(f"✓ ingest nix: +{added_e} entities, +{added_r} relations")
        self._last_counts = {'e': added_e, 'r': added_r}
        return 0

    def _ingest_reports(self, args) -> int:
        """Ingest Report entities + auto-detect Report ↔ Commit spans.

        Reads the `reports` table, scans each body for commit hash
        prefixes ([0-9a-f]{7,40}), and records a report_implementations
        row with confidence='auto-detected' for each prefix that matches
        exactly one commit. Existing rows are never changed, so human
        decisions ('confirmed', 'verified', 'rejected') stand.

        This used to walk reports/*.html in project_files. Once reports
        moved into their own table those rows were all deleted, and the
        adapter reported success every hour while reading nothing.

        A report migrated from a file keeps its old path as external_ref,
        because existing entities and links are keyed on it. Newer
        reports have no path and use `<project>/<slug>`, the form
        `reports list` prints and `report link` stores.
        """
        from bisect import bisect_left
        from db_utils import query_all, query_one, execute
        added_e = 0
        added_r = 0
        added_impls = 0

        reports = query_all(
            """SELECT r.id, r.title, r.body, p.slug AS project_slug,
                      COALESCE(r.legacy_path,
                               p.slug || '/' || r.slug) AS ref
                 FROM reports r
                 JOIN projects p ON p.id = r.project_id
                ORDER BY r.id"""
        )

        # Sorted, so a prefix lookup is a bisect, not a scan of
        # vcs_commits for every hex-looking word in every report.
        commits = sorted(
            (c['commit_hash'].lower(), c['commit_hash'])
            for c in query_all("SELECT commit_hash FROM vcs_commits")
        )

        def unique_commit(prefix):
            i = bisect_left(commits, (prefix,))
            hits = [h for low, h in commits[i:i + 2]
                    if low.startswith(prefix)]
            return hits[0] if len(hits) == 1 else None

        hex_re = re.compile(r'\b([0-9a-fA-F]{7,40})\b')

        for r in reports:
            if self._upsert_entity('Report', r['ref'], 'author',
                                   label=r['title']):
                added_e += 1

            for candidate in sorted({m.lower() for m in
                                     hex_re.findall(r['body'] or '')}):
                commit_hash = unique_commit(candidate)
                if not commit_hash:
                    continue
                # By report_id as well as path: `report link` stores
                # whichever form of the path the user typed.
                if query_one(
                    """SELECT id FROM report_implementations
                        WHERE commit_hash = ?
                          AND (report_id = ? OR report_path = ?)""",
                    (commit_hash, r['id'], r['ref']),
                ):
                    continue
                execute(
                    """INSERT INTO report_implementations
                           (report_path, project_slug, commit_hash,
                            confidence, report_id)
                         VALUES (?, ?, ?, 'auto-detected', ?)""",
                    (r['ref'], r['project_slug'], commit_hash, r['id']),
                )
                added_impls += 1

        # Project every standing link, not only those found above. Links
        # made by `report link`, or detected before their Commit entity
        # existed, otherwise never get an edge.
        for link in query_all(
            """SELECT DISTINCT COALESCE(r.legacy_path,
                                        rp.slug || '/' || r.slug) AS ref,
                      cp.slug || '/' || c.commit_hash AS commit_ref
                 FROM report_implementations ri
                 JOIN reports r      ON r.id = ri.report_id
                 JOIN projects rp    ON rp.id = r.project_id
                 JOIN vcs_commits c  ON c.commit_hash = ri.commit_hash
                 JOIN vcs_branches b ON b.id = c.branch_id
                 JOIN projects cp    ON cp.id = b.project_id
                WHERE ri.confidence != 'rejected'"""
        ):
            if entity_projection.link(
                self._entity_id('Report', link['ref']), 'motivated',
                self._entity_id('Commit', link['commit_ref']), 'author',
            ).inserted:
                added_r += 1

        print(f"✓ ingest reports: +{added_e} entities, "
              f"+{added_r} relations, "
              f"+{added_impls} auto-detected impl link(s)")
        self._last_counts = {'e': added_e, 'r': added_r, 'x': added_impls}
        return 0

    # ==== REPORT LINKS ========================================================

    def _resolve_report(self, report_path: str):
        """Resolve a report_path to its `reports` row and owning project.

        Three accepted forms, because three are in the data. The
        `<project>/<slug>` form is what `reports list` prints and what
        every row written since reports moved into the table carries. A
        bare slug is what people type. `reports/<date>-<name>.html` is the
        historical path from when reports were files on disk, and it is
        still the `report_path` on the rows migration 143 backfilled, so
        dropping it would make this helper unable to re-resolve the very
        rows that prove the column can be populated.

        Returns None rather than raising; the callers turn that into a
        refusal, since the alternative is a NULL `report_id`.
        """
        from db_utils import query_one
        return query_one(
            """SELECT r.id, r.slug, p.slug AS owner_slug
                 FROM reports r
                 JOIN projects p ON p.id = r.project_id
                WHERE p.slug || '/' || r.slug = ?
                   OR r.slug = ?
                   OR r.legacy_path = ?
                LIMIT 1""",
            (report_path, report_path, report_path),
        )

    def report_link(self, args) -> int:
        """Manually record a Report ↔ Commit link at confidence='confirmed'."""
        from db_utils import query_one, execute
        # Resolve the commit hash (accept prefixes).
        matches = query_one(
            """SELECT c.commit_hash, p.slug
                 FROM vcs_commits c
                 JOIN vcs_branches b ON b.id = c.branch_id
                 JOIN projects p     ON p.id = b.project_id
                WHERE LOWER(c.commit_hash) LIKE LOWER(?) || '%'
                LIMIT 1""",
            (args.commit,),
        )
        if not matches:
            logger.error(f"No commit matches {args.commit!r}")
            return 1
        commit_hash = matches['commit_hash']

        # RESOLVE THE REPORT RATHER THAN LEAVE report_id NULL.
        #
        # `report_impls_reference_valid_reports` joins on `report_id`, and
        # BOTH writers in this file used to omit the column -- so every
        # link made after migration 143 backfilled it landed as an instant
        # violation of that check. Rows #88-#91 (2026-12-07) were the first
        # four, and every one of them pointed at a report that existed the
        # whole time: the data was fine, the writer was not. The check's own
        # docstring records "87 of 87 populated, measured 2026-11-21", which
        # was true of the backfill and never true of anything written after.
        #
        # Refusing beats inserting. A row with a NULL report_id is not a
        # link to be repaired later, it is a doctor failure the moment it
        # is written, and the backfill migration cannot invent the answer
        # for a report_path that resolves to nothing.
        #
        # `project_slug` now comes from the REPORT's owner, not the
        # commit's. The check compares it against `reports.project_id` and
        # this used to copy `matches['slug']`, the project owning the
        # COMMIT -- which diverges the moment a report in one project cites
        # a commit in another, producing the second half of the same
        # check's complaint.
        report = self._resolve_report(args.report_path)
        if not report:
            logger.error(
                f"No report matches {args.report_path!r} - refusing to "
                f"write a link whose report_id would be NULL, which "
                f"report_impls_reference_valid_reports flags on the next "
                f"run. `templedb reports list` prints the slugs.")
            return 1
        slug = report['owner_slug']

        # Upsert with confidence='confirmed', preserve prior link's note.
        existing = query_one(
            """SELECT id FROM report_implementations
                WHERE report_path = ? AND commit_hash = ?""",
            (args.report_path, commit_hash),
        )
        import os
        author = os.environ.get('TEMPLEDB_AUTHOR') \
            or os.environ.get('USER') or None
        if existing:
            execute(
                """UPDATE report_implementations
                      SET confidence = 'confirmed',
                          note = COALESCE(?, note),
                          linked_by = ?,
                          linked_at = datetime('now'),
                          report_id = ?,
                          project_slug = ?
                    WHERE id = ?""",
                (args.message, author, report['id'], slug,
                 existing['id']),
            )
            print(f"✓ Link updated to confirmed: {args.report_path} ↔ "
                  f"{commit_hash[:12]}")
        else:
            execute(
                """INSERT INTO report_implementations
                       (report_path, project_slug, commit_hash,
                        confidence, note, linked_by, report_id)
                     VALUES (?, ?, ?, 'confirmed', ?, ?, ?)""",
                (args.report_path, slug, commit_hash,
                 args.message, author, report['id']),
            )
            print(f"✓ Link created (confirmed): {args.report_path} ↔ "
                  f"{commit_hash[:12]}")
        return 0

    def report_links(self, args) -> int:
        """Show Report ↔ Commit links. Filter by --report, --commit,
        or --confidence."""
        from db_utils import query_all
        clauses = []
        params = []
        if args.report:
            clauses.append("report_path LIKE ?")
            params.append(f"%{args.report}%")
        if args.commit:
            clauses.append("commit_hash LIKE ? || '%'")
            params.append(args.commit.lower())
        if args.confidence:
            clauses.append("confidence = ?")
            params.append(args.confidence)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = query_all(
            f"""SELECT id, report_path, commit_hash, confidence,
                       note, linked_by, linked_at
                  FROM report_implementations
                  {where}
                 ORDER BY linked_at DESC
                 LIMIT ?""",
            tuple(params) + (int(args.limit),),
        )
        if not rows:
            print("(no matching report links)")
            return 0
        confidence_glyph = {
            'auto-detected': '?',
            'confirmed':     '✓',
            'verified':      '✓✓',
            'rejected':      '✗',
        }
        for r in rows:
            g = confidence_glyph.get(r['confidence'], '?')
            note = f" — {r['note']}" if r['note'] else ""
            report_stem = r['report_path'].removeprefix('reports/')
            print(f"  {g:<3} #{r['id']:<4} "
                  f"{report_stem}  ↔  {r['commit_hash'][:12]}"
                  f"  ({r['confidence']}){note}")
        return 0

    def report_confirm(self, args) -> int:
        """Promote an auto-detected link to confirmed."""
        from db_utils import query_one, execute
        row = query_one(
            "SELECT confidence FROM report_implementations WHERE id=?",
            (int(args.id),),
        )
        if not row:
            logger.error(f"Report link #{args.id} not found")
            return 1
        if row['confidence'] == 'confirmed':
            print(f"Link #{args.id} already confirmed")
            return 0
        import os
        author = os.environ.get('TEMPLEDB_AUTHOR') \
            or os.environ.get('USER') or None
        execute(
            """UPDATE report_implementations
                  SET confidence = 'confirmed',
                      linked_by = COALESCE(linked_by, ?),
                      linked_at = datetime('now')
                WHERE id = ?""",
            (author, int(args.id)),
        )
        print(f"✓ Link #{args.id} confirmed")
        return 0

    def report_reject(self, args) -> int:
        """Mark a link rejected (auto-detection was wrong)."""
        from db_utils import query_one, execute
        row = query_one(
            "SELECT confidence FROM report_implementations WHERE id=?",
            (int(args.id),),
        )
        if not row:
            logger.error(f"Report link #{args.id} not found")
            return 1
        execute(
            """UPDATE report_implementations
                  SET confidence = 'rejected',
                      linked_at = datetime('now')
                WHERE id = ?""",
            (int(args.id),),
        )
        print(f"✗ Link #{args.id} rejected")
        return 0

    # ==== GRAPH ===============================================================

    def graph_explore(self, args) -> int:
        """Walk outbound relations from `<kind>/<external_ref>` one hop.

        Prints the entity + each outgoing edge with target entity."""
        from db_utils import query_one, query_all
        kind, sep, ref = args.entity.partition('/')
        if not sep:
            logger.error(
                "Expected `<kind>/<ref>` (e.g. `Commit/templedb/abc123`)"
            )
            return 1
        # ref may itself contain slashes (project/path). Everything
        # after the first slash is the external_ref.
        entity = query_one(
            """SELECT * FROM entities
                WHERE kind = ? AND external_ref = ? LIMIT 1""",
            (kind, ref),
        )
        if not entity:
            logger.error(f"Entity not found: {kind}/{ref}")
            return 2

        print(f"● {kind}/{ref}")
        print(f"  label:            {entity['label'] or '(none)'}")
        print(f"  source_authority: {entity['source_authority']}")
        print(f"  observed_at:      {entity['observed_at']}")

        outbound = query_all(
            """SELECT r.kind, r.source_authority, r.observed_at,
                      e2.kind AS to_kind, e2.external_ref AS to_ref,
                      e2.label AS to_label
                 FROM relations r
                 JOIN entities e2 ON e2.id = r.to_entity_id
                WHERE r.from_entity_id = ?
                ORDER BY r.kind""",
            (entity['id'],),
        )
        if outbound:
            print()
            print(f"  outbound ({len(outbound)}):")
            for r in outbound:
                label = f" — {r['to_label']}" if r['to_label'] else ""
                print(f"    -[{r['kind']}]→ {r['to_kind']}/"
                      f"{r['to_ref']}{label}")

        inbound = query_all(
            """SELECT r.kind, e1.kind AS from_kind,
                      e1.external_ref AS from_ref, e1.label AS from_label
                 FROM relations r
                 JOIN entities e1 ON e1.id = r.from_entity_id
                WHERE r.to_entity_id = ?
                ORDER BY r.kind""",
            (entity['id'],),
        )
        if inbound:
            print()
            print(f"  inbound ({len(inbound)}):")
            for r in inbound:
                label = f" — {r['from_label']}" if r['from_label'] else ""
                print(f"    {r['from_kind']}/{r['from_ref']}{label} "
                      f"-[{r['kind']}]→")
        return 0

    def graph_trace(self, args) -> int:
        """Recursive BFS from a starting entity, printing a path tree.

        Turns the entity graph into a queryable substrate: the 5-hop
        provenance query the plan has been building toward is now
        one command.

        Args:
          entity:     <kind>/<external_ref> to start from
          depth:      max hops (default 3)
          direction:  out (outbound edges only, default), in, or both
          via:        comma-separated relation kinds to follow;
                      empty = all
          limit:      per-node fan-out cap (avoid StorePath explosions)
        """
        from db_utils import query_one, query_all

        kind, sep, ref = args.entity.partition('/')
        if not sep:
            logger.error(
                "Expected `<kind>/<ref>` "
                "(e.g. `Machine/zMothership2`)"
            )
            return 1
        start = query_one(
            """SELECT id FROM entities
                WHERE kind = ? AND external_ref = ?""",
            (kind, ref),
        )
        if not start:
            logger.error(f"Entity not found: {kind}/{ref}")
            return 2

        via = None
        if args.via:
            via = {v.strip() for v in args.via.split(',') if v.strip()}
        direction = args.direction or 'out'
        depth = int(args.depth)
        fanout_limit = int(args.limit)

        visited = {start['id']}
        # Queue of (entity_id, path_prefix). path_prefix is a list of
        # ("kind/ref", "→ relkind →" | "← relkind ←") strings.
        queue = [(start['id'], [f"● {kind}/{ref}"])]
        print(queue[0][1][0])

        current_depth = 0
        any_truncated = False
        while queue and current_depth < depth:
            next_queue = []
            for eid, prefix in queue:
                edges, truncated = self._fetch_edges(
                    eid, direction, via, fanout_limit,
                )
                any_truncated = any_truncated or truncated
                for e in edges:
                    peer_id = e['peer_id']
                    if peer_id in visited:
                        continue
                    visited.add(peer_id)
                    if e['dir'] == 'out':
                        arrow = f"─[{e['relkind']}]→"
                    else:
                        arrow = f"←[{e['relkind']}]─"
                    label_bit = f" — {e['peer_label']}" \
                        if e['peer_label'] else ""
                    indent = "  " * (current_depth + 1)
                    print(f"{indent}{arrow} {e['peer_kind']}/"
                          f"{e['peer_ref']}{label_bit}")
                    next_queue.append((peer_id, prefix + [arrow]))
            queue = next_queue
            current_depth += 1
        # Say so when the cap bit. The cap itself is defensible here --
        # the fan-out *is* the output, and a StorePath node with 1,301
        # edges would bury the answer -- but a short list that looks
        # complete is not. Omitting this is how `entity paths` came to
        # report "no path" across an edge that existed.
        if any_truncated:
            print()
            print(f"  (fan-out capped at {fanout_limit} per node and "
                  f"direction; some edges not shown — raise with "
                  f"--limit N)")
        return 0

    def _fetch_edges(self, entity_id, direction, via, limit):
        """Fetch one hop from entity_id, filtered by via if provided.

        Returns `(rows, truncated)`. `limit` caps the fan-out per
        direction; `None` means no cap, and then `truncated` is always
        False.

        The ORDER BY is load-bearing rather than cosmetic. A bare LIMIT
        with no ORDER BY leaves the choice of rows to the query
        planner, so `entity trace Machine/zMothership2` could print a
        different ten of that machine's 156 `ran` edges on two
        consecutive runs. Ordering by (relation kind, peer kind, peer
        ref) makes a truncated slice reproducible, and is applied
        whether or not a cap is in force so that a capped read is a
        prefix of the uncapped one.

        Truncation is detected by asking for one row beyond the cap and
        discarding it. That distinguishes "exactly `limit` edges exist"
        from "more than `limit` exist" -- two cases a bare LIMIT
        renders identical, which is why the old cap could drop edges
        without saying so.
        """
        from db_utils import query_all
        rows = []
        truncated = False
        if limit is None:
            limit_sql, limit_params = "", ()
        else:
            limit_sql, limit_params = "\n                     LIMIT ?", (limit + 1,)

        # The outbound and inbound reads differ only in which column
        # anchors the entity and which one the peer joins through.
        for want, peer_col, anchor_col in (
                ('out', 'r.to_entity_id', 'r.from_entity_id'),
                ('in', 'r.from_entity_id', 'r.to_entity_id')):
            if direction not in (want, 'both'):
                continue
            where = f"{anchor_col} = ?"
            if via:
                placeholders = ','.join('?' for _ in via)
                where += f" AND r.kind IN ({placeholders})"
            params = [entity_id] + list(via) if via else [entity_id]
            got = query_all(
                f"""SELECT r.kind AS relkind,
                           e.id AS peer_id, e.kind AS peer_kind,
                           e.external_ref AS peer_ref,
                           e.label AS peer_label
                      FROM relations r
                      JOIN entities e ON e.id = {peer_col}
                     WHERE {where}
                     ORDER BY r.kind, e.kind, e.external_ref{limit_sql}""",
                tuple(params) + limit_params,
            )
            if limit is not None and len(got) > limit:
                truncated = True
                got = got[:limit]
            for r in got:
                rows.append({**dict(r), 'dir': want})
        return rows, truncated

    def graph_forget(self, args) -> int:
        """Delete an entity and its relations, KEEPING its archive rows.

        Relations cascade via FK. observations_archive rows are left
        alone and the removal is recorded in entity_deletions instead —
        see migration 124, which reversed the old behaviour after 12,428
        scip Symbols vanished on 2026-10-02 and the surviving archive
        rows were the only thing that made the loss identifiable. The
        code below has always done this (it counts the rows and reports
        "archive row(s) kept"); this docstring described the pre-124
        behaviour until 2026-10-10, which is worth not restoring.

        Safety guards:
          - Refuses without --force for kinds that are source-of-truth
            authoritative (Commit, Deployment, Machine, Report,
            EditIntent) — those should be corrected in the source
            table, not via graph forget.
          - --dry-run prints what would go without acting.

        With --authority, removes every entity under one source
        authority in a single recorded operation. That mode exists
        because its absence was load-bearing: this command took one
        entity at a time, so the 2026-10-02 removal of 12,428
        scip-typescript Symbols could not realistically go through the
        CLI, went through raw SQL instead, and left no trace -- dating
        it later took a bisect over six nightly backups. A bulk path
        that records is the only way the audit table is reachable for
        the operations people actually perform.
        """
        from db_utils import query_one, query_all, execute

        if getattr(args, 'authority', None):
            return self._forget_by_authority(args)

        if not getattr(args, 'entity', None):
            logger.error(
                "Give an entity (`<kind>/<ref>`) or --authority NAME"
            )
            return 1
        kind, sep, ref = args.entity.partition('/')
        if not sep:
            logger.error(
                "Expected `<kind>/<ref>` "
                "(e.g. `Symbol/foo:bar.py:baz`)"
            )
            return 1
        row = query_one(
            "SELECT id, label, source_authority FROM entities "
            "WHERE kind=? AND external_ref=?",
            (kind, ref),
        )
        if not row:
            logger.error(f"Entity not found: {kind}/{ref}")
            return 2

        AUTHORITATIVE = {'Commit', 'Deployment', 'Machine',
                         'Report', 'EditIntent'}
        if kind in AUTHORITATIVE and not args.force:
            logger.error(
                f"Refusing to forget {kind} entity without --force. "
                f"This kind is authoritative for its source table; "
                f"correct at the source, not in the graph."
            )
            return 3

        eid = row['id']
        n_out = query_one(
            "SELECT COUNT(*) AS n FROM relations WHERE from_entity_id=?",
            (eid,),
        )['n']
        n_in = query_one(
            "SELECT COUNT(*) AS n FROM relations WHERE to_entity_id=?",
            (eid,),
        )['n']
        n_arch = query_one(
            "SELECT COUNT(*) AS n FROM observations_archive WHERE entity_id=?",
            (eid,),
        )['n']

        summary = (f"{kind}/{ref} — label {row['label']!r}, "
                   f"{n_out} outbound, {n_in} inbound, "
                   f"{n_arch} archive rows")

        if args.dry_run:
            print(f"Would delete: {summary}")
            return 0

        # Record BEFORE deleting, while the row is still readable. The
        # archive is deliberately left in place: it is the only durable
        # trace that the entity existed, so clearing it alongside the
        # entity destroys the evidence exactly when it becomes the sole
        # record (migration 124).
        execute(
            """INSERT INTO entity_deletions
                 (entity_id, entity_kind, entity_ref, label,
                  source_authority, deleted_via, reason, relations_removed)
               VALUES (?, ?, ?, ?, ?, 'graph_forget', ?, ?)""",
            (eid, kind, ref, row['label'],
             row['source_authority'] or 'unknown',
             getattr(args, 'reason', None) or 'graph forget (no reason given)',
             n_out + n_in),
        )
        # relations CASCADE via FK
        execute("DELETE FROM entities WHERE id=?", (eid,))
        print(f"✓ Forgot: {summary}")
        print(f"  recorded in entity_deletions; {n_arch} archive row(s) kept")
        return 0

    def _forget_by_authority(self, args) -> int:
        """Bulk half of `entity forget`: remove one authority's entities.

        Dry-run by default, like prune-orphans and for the same reason:
        the operations this enables are large, and the first run of an
        unfamiliar bulk delete should show rather than act.

        --reason is mandatory here even though it is optional for a
        single entity. A bulk removal is exactly the event someone will
        later be trying to explain, and 'no reason given' across 12,000
        rows is barely better than the silence this replaces.
        """
        from db_utils import query_all, query_one, execute

        authority = args.authority
        kind = getattr(args, 'kind', None)
        reason = getattr(args, 'reason', None)
        if not reason:
            logger.error(
                "--reason is required with --authority: a bulk removal "
                "is what someone will later need explained."
            )
            return 1

        params = [authority]
        where = "source_authority = ?"
        if kind:
            where += " AND kind = ?"
            params.append(kind)

        rows = query_all(
            f"SELECT id, kind, external_ref, label FROM entities "
            f"WHERE {where}", tuple(params)
        )
        if not rows:
            print(f"No entities with source_authority={authority!r}"
                  + (f" and kind={kind!r}" if kind else ""))
            return 0

        AUTHORITATIVE = {'Commit', 'Deployment', 'Machine',
                         'Report', 'EditIntent'}
        hit = sorted({r['kind'] for r in rows} & AUTHORITATIVE)
        if hit and not args.force:
            logger.error(
                f"Refusing without --force: would remove authoritative "
                f"kind(s) {', '.join(hit)}. Correct those at the source "
                f"table, not in the graph."
            )
            return 3

        n_rel = query_one(
            f"""SELECT COUNT(*) AS n FROM relations
                 WHERE from_entity_id IN (SELECT id FROM entities WHERE {where})
                    OR to_entity_id   IN (SELECT id FROM entities WHERE {where})""",
            tuple(params) * 2,
        )['n']

        by_kind = {}
        for r in rows:
            by_kind[r['kind']] = by_kind.get(r['kind'], 0) + 1
        summary = ', '.join(f"{k}×{v}" for k, v in sorted(by_kind.items()))
        print(f"authority {authority!r}: {len(rows)} entit(ies) "
              f"({summary}), {n_rel} relation(s) cascade")
        for r in rows[:10]:
            print(f"    {r['kind']}/{r['external_ref']}")
        if len(rows) > 10:
            print(f"    ... and {len(rows) - 10} more")

        if not args.apply:
            print(f"\nDry run. Re-run with --apply to remove, recording "
                  f"{len(rows)} row(s) in entity_deletions.")
            return 0

        execute(
            f"""INSERT INTO entity_deletions
                  (entity_id, entity_kind, entity_ref, label,
                   source_authority, deleted_via, reason, relations_removed)
                SELECT e.id, e.kind, e.external_ref, e.label,
                       e.source_authority, 'forget_authority', ?,
                       (SELECT COUNT(*) FROM relations r
                         WHERE r.from_entity_id = e.id
                            OR r.to_entity_id = e.id)
                  FROM entities e WHERE {where}""",
            (reason, *params),
        )
        # relations CASCADE via FK; observations_archive is KEPT (mig 124)
        execute(f"DELETE FROM entities WHERE {where}", tuple(params))
        print(f"\n✓ Removed {len(rows)} entit(ies) and {n_rel} relation(s); "
              f"recorded in entity_deletions. Archive rows kept.")
        return 0

    def graph_observations_gc(self, args) -> int:
        """Delete observations_archive rows older than the cutoff.

        Per-kind retention (Symbol 90d, ToolCall 90d, Commit forever)
        deferred to a follow-up when we have data on how the archive
        actually grows. For now: one global cutoff.

        Suggested defaults:
          - Manual sweep: --older-than-days 90 (matches the schema
            report's ToolCall retention proposal).
          - Regular sweep (systemd): --older-than-days 90 daily.

        Kinds to keep forever per the schema report:
          Commit, Deployment, Report, Decision, Machine, Session.
        For now we don't preserve those — the archive holds
        *observations* (changes), not the current state. Commit
        entities themselves live in entities table which never
        gets touched by this GC.

        **Authority changes are never pruned, at any age.** A row where
        prior_source_authority differs from source_authority is the only
        record that two adapters collided over one external_ref and the
        second overwrote the first's claim — the thing
        `authority_claims_are_stable` reads, and the thing
        `graph observations` says it can answer ("was this entity ever
        attributed to a different authority?"). There is exactly one such
        row in 38,701 (Machine/zMothership2, 2026-10-07), so the
        retention costs nothing and its absence cost the only evidence
        that the hazard is real. The suggested 90-day default would have
        erased it 23 days from the day this was written.

        Each sweep writes an `archive_sweeps` row. `entity_deletions`
        already makes this argument for entities -- "a gap in this table
        next to a drop in counts therefore means 'not deleted through
        the CLI'" -- and an unlogged DELETE here left a gap in an
        append-only history indistinguishable from an absence of events."""
        from db_utils import execute, query_one
        cutoff_days = int(args.older_than_days)
        pre = query_one(
            "SELECT COUNT(*) AS n FROM observations_archive"
        )['n']
        # One predicate, used by both the dry run and the delete, so the
        # two can never disagree about what would go.
        where = ("""WHERE observed_at < datetime('now', ?)
                      AND prior_source_authority IS source_authority""")
        if args.dry_run:
            row = query_one(
                f"SELECT COUNT(*) AS n FROM observations_archive {where}",
                (f"-{cutoff_days} days",),
            )
            kept = query_one(
                """SELECT COUNT(*) AS n FROM observations_archive
                    WHERE observed_at < datetime('now', ?)
                      AND prior_source_authority IS NOT source_authority""",
                (f"-{cutoff_days} days",),
            )['n']
            print(f"Would delete {row['n']} rows "
                  f"(of {pre} total) older than {cutoff_days} days")
            if kept:
                print(f"  keeping {kept} authority-change row(s) regardless "
                      f"of age — they are the only record of an adapter "
                      f"collision")
            return 0
        execute(
            f"DELETE FROM observations_archive {where}",
            (f"-{cutoff_days} days",),
        )
        post = query_one(
            "SELECT COUNT(*) AS n FROM observations_archive"
        )['n']
        deleted = pre - post
        try:
            execute(
                """INSERT INTO archive_sweeps
                       (cutoff_days, rows_before, rows_removed, rows_after)
                     VALUES (?, ?, ?, ?)""",
                (cutoff_days, pre, deleted, post),
            )
        except Exception as e:
            # Losing the accounting is bad but losing it silently is the
            # bug; a sweep that cannot be accounted for must say so.
            logger.warning("archive sweep removed %d rows but could not be "
                           "recorded in archive_sweeps: %s", deleted, e)
        print(f"✓ Deleted {deleted} rows from observations_archive "
              f"(pre {pre} → post {post})")
        return 0

    def graph_observations(self, args) -> int:
        """Show observations_archive history for one entity.

        Every time an entity's label or source_authority changed,
        the archive captured the pre-update state. This surface
        answers 'when did the label change' and 'was this entity
        ever attributed to a different authority?'
        """
        from db_utils import query_all
        kind, sep, ref = args.entity.partition('/')
        if not sep:
            logger.error(
                "Expected `<kind>/<ref>` "
                "(e.g. `Machine/zMothership2`)"
            )
            return 1
        rows = query_all(
            """SELECT id, observed_at,
                      label, prior_label,
                      source_authority, prior_source_authority
                 FROM observations_archive
                WHERE entity_kind = ? AND entity_ref = ?
                ORDER BY observed_at DESC
                LIMIT ?""",
            (kind, ref, int(args.limit)),
        )
        if not rows:
            print(f"(no archived observations for {kind}/{ref})")
            print("  This means the entity hasn't been mutated since "
                  "migration 097 landed, or doesn't exist.")
            return 0
        print(f"Observation history for {kind}/{ref}:")
        for r in rows:
            label_change = ""
            if r['prior_label'] != r['label']:
                label_change = f" label: {r['prior_label']!r} → {r['label']!r}"
            auth_change = ""
            if r['prior_source_authority'] != r['source_authority']:
                auth_change = (f" authority: "
                               f"{r['prior_source_authority']!r} → "
                               f"{r['source_authority']!r}")
            print(f"  #{r['id']:<5} {r['observed_at']}"
                  f"{label_change}{auth_change}")
        return 0

    def graph_search(self, args) -> int:
        """Case-insensitive substring search across entity
        label + external_ref.

        Examples:
          templedb entity search 'auth cookie'   # find commits about auth
          templedb entity search zMothership --kind Machine
        """
        from db_utils import query_all, like_escape
        # The query is a literal, not a pattern. Without escaping, `_`
        # means "any character" to LIKE: `entity search deploy_` matched
        # 858 rows against a ground truth of 256, pulling in names like
        # SafeDeploymentQueries where `deploym` satisfied `deploy_`, and
        # nothing in the output marked the difference. Underscores are
        # the normal case for anyone searching Python identifiers or
        # Nix store paths. See db_utils.like_escape.
        clauses = ["(LOWER(label) LIKE ? ESCAPE '\\' "
                   "OR LOWER(external_ref) LIKE ? ESCAPE '\\')"]
        pattern = f"%{like_escape(args.query.lower())}%"
        params = [pattern, pattern]
        if args.kind:
            clauses.append("kind = ?")
            params.append(args.kind)
        where = " AND ".join(clauses)
        # The tie-break is required for the paging to mean anything.
        # `entities` holds 55,196 rows across only 47 distinct
        # observed_at values -- ingest stamps a whole batch with one
        # second, and the largest timestamp covers 11,093 rows. With
        # `ORDER BY observed_at DESC` alone, any query matching more
        # than --limit left the choice of which rows you saw to the
        # query planner, so two identical runs could answer
        # differently and the first page was not the newest N in any
        # meaningful sense.
        rows = query_all(
            f"""SELECT kind, external_ref, label, source_authority,
                       observed_at
                  FROM entities
                 WHERE {where}
                 ORDER BY observed_at DESC, kind, external_ref
                 LIMIT ?""",
            tuple(params) + (int(args.limit),),
        )
        if not rows:
            print(f"(no entities match {args.query!r}"
                  f"{f' in kind={args.kind}' if args.kind else ''})")
            return 0
        for r in rows:
            label = f" — {r['label']}" if r['label'] else ""
            print(f"  {r['kind']:<14} {r['external_ref']:<50} "
                  f"{r['source_authority']:<12}{label}")
        return 0

    def graph_paths(self, args) -> int:
        """Find the shortest path between two entities.

        BFS from source, tracking parent pointers. Reports the
        shortest path if found, otherwise 'no path within depth N'.

        Uses undirected traversal by default — walks both outbound
        and inbound edges — because 'how is X related to Y' rarely
        cares about direction. Restrict with --direction if you
        want strict outbound-only.
        """
        from db_utils import query_one, query_all
        from_kind, sep, from_ref = args.from_entity.partition('/')
        if not sep:
            logger.error("--from must be <kind>/<ref>")
            return 1
        to_kind, sep, to_ref = args.to_entity.partition('/')
        if not sep:
            logger.error("--to must be <kind>/<ref>")
            return 1
        from_row = query_one(
            "SELECT id FROM entities WHERE kind=? AND external_ref=?",
            (from_kind, from_ref),
        )
        to_row = query_one(
            "SELECT id FROM entities WHERE kind=? AND external_ref=?",
            (to_kind, to_ref),
        )
        if not from_row:
            logger.error(f"Source not found: {from_kind}/{from_ref}")
            return 2
        if not to_row:
            logger.error(f"Target not found: {to_kind}/{to_ref}")
            return 2
        src_id, tgt_id = from_row['id'], to_row['id']
        if src_id == tgt_id:
            print(f"● {from_kind}/{from_ref}  (source == target)")
            return 0

        via = None
        if args.via:
            via = {v.strip() for v in args.via.split(',') if v.strip()}
        max_depth = int(args.max_depth)
        direction = args.direction or 'both'

        # BFS. queue holds entity_ids; parent[id] = (prev_id, edge_kind, arrow_char)
        from collections import deque
        parent = {src_id: None}
        queue = deque([(src_id, 0)])
        found = False
        while queue:
            cur, depth = queue.popleft()
            if cur == tgt_id:
                found = True
                break
            if depth >= max_depth:
                continue
            # Uncapped, deliberately. This BFS used to fetch a
            # hardcoded 100 neighbours per node, so a node with more
            # edges than that contributed an arbitrary hundred and the
            # rest were simply absent from the graph being searched.
            # 122 entities exceed 100 edges and the largest has 1,301,
            # so the cap turned a yes into a no: `entity paths` printed
            # "no path" between two entities joined by a direct
            # `invoked` edge, while the same relation on the same node
            # was found when it happened to fall inside the first
            # hundred. A cap is defensible where the fan-out is the
            # output, as in `trace`; it is not when the whole answer is
            # a single yes or no.
            #
            # Cost is bounded without it: `parent` admits each entity
            # once, so the search is linear in `relations` (64k rows),
            # and the uncapped worst case -- no path at max depth --
            # measures well under a second.
            edges, _ = self._fetch_edges(cur, direction, via, None)
            for e in edges:
                nxt = e['peer_id']
                if nxt in parent:
                    continue
                arrow = ('→' if e['dir'] == 'out' else '←')
                parent[nxt] = (cur, e['relkind'], arrow)
                queue.append((nxt, depth + 1))

        if not found:
            print(f"(no path within depth {max_depth} between "
                  f"{from_kind}/{from_ref} and {to_kind}/{to_ref})")
            return 3

        # Reconstruct the path from target back to source
        chain = []
        node = tgt_id
        while parent.get(node) is not None:
            prev, relkind, arrow = parent[node]
            chain.append((node, relkind, arrow))
            node = prev
        chain.reverse()

        # Print with entity labels for readability
        def label(eid):
            row = query_one(
                "SELECT kind, external_ref, label FROM entities WHERE id=?",
                (eid,),
            )
            if not row:
                return f"?/? ({eid})"
            lbl = f" — {row['label']}" if row['label'] else ""
            return f"{row['kind']}/{row['external_ref']}{lbl}"

        print(f"● {label(src_id)}")
        for i, (eid, relkind, arrow) in enumerate(chain):
            indent = "  " * (i + 1)
            print(f"{indent}{arrow}[{relkind}] {label(eid)}")
        print()
        print(f"  Path length: {len(chain)} hops")
        return 0

    def graph_dead_imports(self, args) -> int:
        """List File→imports→File edges where no Symbol in the source
        file `calls` any Symbol in the target file.

        Investigation tool, not a doctor invariant — side-effect imports
        (plugin registration, monkeypatching) legitimately have no call
        edges and should not fire warnings automatically. Use this to
        eyeball a project for candidates.
        """
        from db_utils import query_all
        slug = getattr(args, 'slug', None)
        limit = int(getattr(args, 'limit', 50))
        # File→imports→File pairs. Left-join calls-through-symbols
        # to see if ANY symbol call bridges the two files. Zero call
        # count == candidate dead import.
        rows = query_all(
            """
            WITH imports AS (
              SELECT
                fe.external_ref  AS from_ref,
                fe.id            AS from_id,
                te.external_ref  AS to_ref,
                te.id            AS to_id
              FROM relations r
              JOIN entities fe ON fe.id = r.from_entity_id
              JOIN entities te ON te.id = r.to_entity_id
              WHERE r.kind = 'imports'
                AND fe.kind = 'File'
                AND te.kind = 'File'
                AND (? IS NULL OR fe.external_ref LIKE ? || '/%')
            ),
            calls AS (
              SELECT
                imp.from_ref, imp.to_ref
              FROM imports imp
              LEFT JOIN relations dr_from
                ON dr_from.from_entity_id = imp.from_id
                AND dr_from.kind = 'defines'
              LEFT JOIN entities fsym
                ON fsym.id = dr_from.to_entity_id
                AND fsym.kind = 'Symbol'
              LEFT JOIN relations cr
                ON cr.from_entity_id = fsym.id
                AND cr.kind IN ('calls', 'inherits', 'uses')
              LEFT JOIN entities tsym
                ON tsym.id = cr.to_entity_id
                AND tsym.kind = 'Symbol'
              LEFT JOIN relations dr_to
                ON dr_to.from_entity_id = imp.to_id
                AND dr_to.kind = 'defines'
                AND dr_to.to_entity_id  = tsym.id
              GROUP BY imp.from_ref, imp.to_ref
              HAVING SUM(CASE WHEN dr_to.id IS NOT NULL
                              THEN 1 ELSE 0 END) = 0
            )
            SELECT from_ref, to_ref FROM calls
            ORDER BY from_ref, to_ref
            LIMIT ?
            """,
            (slug, slug, limit),
        )
        if not rows:
            scope = f" for '{slug}'" if slug else ""
            print(f"No candidate dead imports found{scope}.")
            return 0
        print(f"Found {len(rows)} candidate dead import(s):")
        print()
        cur = None
        for row in rows:
            if row['from_ref'] != cur:
                cur = row['from_ref']
                print(f"● {cur}")
            print(f"    imports (no call resolved) → {row['to_ref']}")
        print()
        print("Note: side-effect imports (plugin/monkeypatch) may be legit.")
        return 0

    def graph_stats(self, args) -> int:
        """Compact summary of the graph."""
        from db_utils import query_all, query_one
        n_entities = query_one(
            "SELECT COUNT(*) AS n FROM entities"
        )['n']
        n_relations = query_one(
            "SELECT COUNT(*) AS n FROM relations"
        )['n']
        by_kind = query_all(
            """SELECT kind, COUNT(*) AS n
                 FROM entities GROUP BY kind ORDER BY n DESC"""
        )
        by_rel = query_all(
            """SELECT kind, COUNT(*) AS n
                 FROM relations GROUP BY kind ORDER BY n DESC"""
        )
        print(f"entities:  {n_entities}")
        for r in by_kind:
            print(f"  {r['kind']:<20} {r['n']}")
        print()
        print(f"relations: {n_relations}")
        for r in by_rel:
            print(f"  {r['kind']:<20} {r['n']}")
        return 0

    # ==== DOCTOR ==============================================================

    def doctor_entities(self, args) -> int:
        """Run commuting-diagram invariant checks.

        See docs/ENTITY_GRAPH_DESIGN.md — each check names an invariant
        we expect to hold, and reports when it doesn't. Read-only:
        never mutates the graph, just reports drift.
        """
        checks = self._checks()
        if args.check:
            checks = [c for c in checks if c[0] == args.check]
            if not checks:
                logger.error(f"Unknown check: {args.check}")
                return 1
        return self._run_checks(checks)

    # The roster, as data. Split out of doctor_entities so `summary` can
    # ask which checks EXIST without running any of them.
    #
    # Before this, summary derived its roster from
    # `SELECT ... FROM invariant_checks GROUP BY check_name`, i.e. from
    # what had ever been recorded rather than from what exists. A renamed
    # check therefore lingered forever: commit_hash_case_is_unambiguous
    # was replaced by commit_hash_is_canonical, and its last result ('ok',
    # 2026-10-06) kept being counted as a passing invariant and — because
    # the pane dates itself by its oldest per-check result — kept the
    # "stalest 67d ago" warning permanently lit.
    #
    # Deliberately NOT paired with a `recorded_checks_still_exist`
    # invariant. Retiring a check is a legitimate act, not drift, and an
    # invariant that goes red the moment someone renames one would be a
    # permanent red for a non-problem — the exact anti-pattern
    # file_states_have_recoverable_content was baselined to escape.
    # Making the roster authoritative is a structural fix; a check would
    # only be a recurring reminder to clean up after it.
    def _checks(self):
        return [
            ('edit_intent_applied_to_valid_commit',
             self._check_intent_applied_valid),
            ('every_edit_intent_has_entity',
             self._check_intents_have_entities),
            ('every_commit_has_entity',
             self._check_commits_have_entities),
            ('relations_reference_valid_entities',
             self._check_relations_valid_endpoints),
            ('report_impls_reference_valid_reports',
             self._check_report_impls_valid_report),
            ('report_impls_reference_valid_commits',
             self._check_report_impls_valid_commit),
            ('every_tool_call_has_entity',
             self._check_tool_calls_have_entities),
            ('every_generation_with_commit_has_relation',
             self._check_generations_have_built_from),
            ('every_deployment_has_entity',
             self._check_deployments_have_entities),
            ('fleet_machines_reconciled_within_7_days',
             self._check_reconcile_freshness),
            ('entity_counts_match_source_tables',
             self._check_entity_counts_match_sources),
            ('every_entity_has_sync_scope',
             self._check_entities_have_sync_scope),
            ('machine_local_kinds_never_fleet_scope',
             self._check_machine_local_scope_boundary),
            ('no_import_cycles',
             self._check_no_import_cycles),
            ('hygiene_no_untracked_dead_growth',
             self._check_hygiene_no_regression),
            ('no_expired_active_sessions',
             self._check_no_expired_active_sessions),
            ('deploy_stages_have_no_stale_runs',
             self._check_no_stale_deploy_stage_runs),
            ('working_state_references_valid_files',
             self._check_working_state_files_exist),
            ('promoted_findings_are_reconciled',
             self._check_promoted_findings_are_reconciled),
            ('foreign_keys_hold',
             self._check_foreign_keys_hold),
            ('checkout_matches_db',
             self._check_checkout_matches_db),
            ('checkout_roles_are_unambiguous',
             self._check_checkout_roles_unambiguous),
            ('nix_path_references_are_tracked',
             self._check_nix_path_references_are_tracked),
            ('exec_targets_are_executable',
             self._check_exec_targets_are_executable),
            ('wal_within_size_budget',
             self._check_wal_within_size_budget),
            ('offsite_backup_is_recent',
             self._check_offsite_backup_is_recent),
            ('local_backups_within_budget',
             self._check_local_backups_within_budget),
            ('crsqlite_extension_loads',
             self._check_crsqlite_extension_loads),
            ('no_new_unmaintained_columns',
             self._check_no_new_unmaintained_columns),
            ('deployed_build_matches_db',
             self._check_deployed_build_matches_db),
            # The other two layers a committed fix has to cross before it
            # is actually running. deployed_build_matches_db compares the
            # DB against whatever ~/.nix-profile resolves to; these ask
            # whether that link is the one the live system wants, and
            # whether anything long-lived is still executing an older
            # one. All three can disagree at once, and each has a
            # different remedy — see their docstrings.
            ('profile_matches_system_closure',
             self._check_profile_matches_system_closure),
            ('long_lived_processes_match_installed_build',
             self._check_long_lived_processes_match_installed_build),
            ('checkout_files_are_mode_locked',
             self._check_checkout_files_are_mode_locked),
            ('ingested_authorities_not_emptied',
             self._check_ingested_authorities_not_emptied),
            ('commit_hash_is_canonical',
             self._check_commit_hash_is_canonical),
            ('cli_help_is_populated',
             self._check_cli_help_is_populated),
            ('help_groups_cover_all_commands',
             self._check_help_groups_cover_all_commands),
            ('generated_file_matches_generator',
             self._check_generated_file_matches_generator),
            ('blob_refcount_is_accurate',
             self._check_blob_refcount_is_accurate),
            ('blob_orphans_within_budget',
             self._check_blob_orphans_within_budget),
            ('views_are_runnable',
             self._check_views_are_runnable),
            ('no_long_uncommitted_content',
             self._check_no_long_uncommitted_content),
            ('baseline_rows_still_describe_reality',
             self._check_baseline_rows_still_describe_reality),
            ('file_states_have_recoverable_content',
             self._check_file_states_have_recoverable_content),
            ('active_files_have_current_content',
             self._check_active_files_have_current_content),
            ('authority_claims_are_stable',
             self._check_authority_claims_are_stable),
            ('machines_with_generations_are_registered',
             self._check_machines_with_generations_are_registered),
            ('generation_log_covers_profile_links',
             self._check_generation_log_covers_profile_links),
            ('no_undefined_names',
             self._check_no_undefined_names),
            # ── transition invariants ────────────────────────────────
            #
            # The three below all watch the same shape of bug: a row
            # whose columns are individually valid and jointly
            # impossible, because something changed one region of its
            # state and left another asserting the old world. See the
            # report "Transition bugs, not state bugs".
            ('health_verdict_describes_current_address',
             self._check_health_verdict_describes_current_address),
            ('read_handoffs_are_acked',
             self._check_read_handoffs_are_acked),
            ('active_sessions_have_live_processes',
             self._check_active_sessions_have_live_processes),
            # ── revision-scope invariants ────────────────────────────
            #
            # Three ways an observation gets attached to a revision it
            # did not observe. Migration 107 split "a session's private
            # tip" from "the shared branch head"; nothing checked that
            # the split held, and it did not.
            ('branch_heads_are_published',
             self._check_branch_heads_are_published),
            ('session_bases_are_not_self_owned',
             self._check_session_bases_are_not_self_owned),
            ('commit_project_matches_branch_project',
             self._check_commit_project_matches_branch_project),
            ('test_claims_rest_on_verified_runs',
             self._check_test_claims_rest_on_verified_runs),
        ]

    # Names only. `summary` needs the roster without constructing the
    # bound methods or touching the database.
    @property
    def CHECK_NAMES(self):
        return [name for name, _fn in self._checks()]

    def _run_checks(self, checks) -> int:
        import time
        # Scope for the claims these runs assert. Resolved once, before
        # the loop: every check in this pass observed the same revision,
        # and re-resolving per check would let HEAD move underneath a
        # single doctor run and scatter one run's claims across two
        # commits.
        claim_scope = self._claim_scope()
        problems = []
        for name, fn in checks:
            t0 = time.monotonic()
            try:
                issues = fn()
                status = 'ok' if not issues else 'violated'
                note = None
            except Exception as e:
                issues = []
                status = 'error'
                note = str(e)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            marker = {'ok': '✓', 'violated': '✗',
                      'error': '!'}.get(status, '?')
            summary = ('OK' if status == 'ok'
                       else f'{len(issues)} issue(s)'
                       if status == 'violated'
                       else f'error: {note}')
            print(f"  {marker} {name:<40} {summary}")
            for issue in issues[:5]:
                print(f"      - {issue}")
            if len(issues) > 5:
                print(f"      ... and {len(issues) - 5} more")
            self._record_check_result(name, status, issues, note,
                                      elapsed_ms, claim_scope)
            problems.extend(issues)
        return 0 if not problems else 1

    def _record_check_result(self, name, status, issues, note, elapsed_ms,
                             claim_scope):
        """Persist one check result. Returns invariant_checks.id or None.

        Extracted from `_run_checks` so that `templedb verify` — which
        decides *which* checks to run but must record a run it does make
        exactly as doctor would — has a seam rather than a copy. A
        second implementation of this would be the defect
        `claims_service`'s hand-copied `_upsert_entity` already was:
        both paths assert claims, and two assertion paths drift.

        Everything here is best-effort. Doctor is diagnostic; a recording
        failure must never change what it reports or its exit status.
        """
        import json
        from db_utils import execute
        # Persist to invariant_checks (migration 092).
        check_row_id = None
        try:
            check_row_id = execute(
                """INSERT INTO invariant_checks
                       (check_name, duration_ms, status,
                        issue_count, sample_issues_json)
                     VALUES (?, ?, ?, ?, ?)""",
                (name, elapsed_ms, status, len(issues),
                 json.dumps(issues[:20]) if issues else note),
            )
        except Exception as e:
            # Non-fatal — doctor is diagnostic, not required.
            logger.debug(f"invariant_checks record failed: {e}")
        if status == 'ok':
            self._assert_invariant_claim(claim_scope, name, check_row_id)
        elif status == 'violated':
            # A claim asserted while this check was passing survives
            # it failing, because both are scoped to the same commit
            # and HEAD moves far more slowly than doctor runs. Give
            # the claim its defeater rather than leaving it standing.
            # 'error' is deliberately excluded: a check that could
            # not run is not contrary evidence, the same reasoning
            # _reconcile_invariant uses for refusing to settle on it.
            self._undercut_invariant_claim(claim_scope, name,
                                           check_row_id, issues)
        self._reconcile_invariant(name, status, issues, check_row_id)
        return check_row_id

    @staticmethod
    def _reconcile_invariant(name, status, issues, check_row_id):
        """Keep this check's reconciliation episode in step with the result.

        invariant_checks records that the check ran; this records what is
        being done about it. Three transitions, all idempotent so an
        hourly doctor run neither duplicates episodes nor overwrites
        resolution work:

          violated -> observe()  opens an episode the first time, and
                      afterwards only bumps the observation counters —
                      unless the state has moved away from what an
                      acceptance was granted against, which re-opens it.
          ok       -> settle()   the authorities agree again.
          error    -> left alone. A check that could not run is not
                      evidence that the discrepancy is gone, and
                      settling on it would silently close real work.
        """
        try:
            from services import reconciliation_service as svc
            if status == 'violated':
                svc.observe(
                    'invariant', name,
                    title=f"{len(issues)} issue(s) from doctor entities",
                    authority_a='invariant', authority_b='database',
                    observed=issues[:20], item_count=len(issues),
                    source_kind='invariant_checks', source_id=check_row_id)
            elif status == 'ok':
                svc.settle('invariant', name,
                           note='doctor entities reports the invariant holds')
        except Exception as e:
            # Diagnostic path: a failure to record must not change the
            # exit status of doctor itself. Warning, not debug — a
            # reconciliation that silently fails to open is invisible
            # work, which is the thing this table exists to prevent.
            logger.warning("Could not record reconciliation for %s: %s",
                           name, e)

    # Project whose revision a doctor run is about. The invariants
    # describe templedb's own database, so that is the thing a claim
    # from this command is scoped to.
    CLAIM_PROJECT_SLUG = 'templedb'

    def _claim_scope(self):
        """(project_id, commit_id) for claims asserted by this run, or None.

        assert_claim deliberately refuses to resolve HEAD itself — a
        service that guessed the revision would manufacture exactly the
        unearned scope the design exists to prevent. So the resolution
        happens here, where "which revision did these checks observe"
        is actually known.

        None when there is no HEAD to name (a project with no commits),
        which correctly means no claims rather than claims about
        nothing.
        """
        try:
            from db_utils import query_one
            row = query_one(
                """SELECT p.id AS project_id, c.id AS commit_id
                     FROM projects p
                     JOIN vcs_branches b
                       ON b.project_id = p.id AND b.is_default = 1
                     JOIN vcs_commits c ON c.id = b.head_commit_id
                    WHERE p.slug = ?""", (self.CLAIM_PROJECT_SLUG,))
            if not row:
                return None
            return row['project_id'], row['commit_id']
        except Exception as e:
            logger.debug(f"claim scope unresolved: {e}")
            return None

    @staticmethod
    def _invariant_evidence_hash(status, issue_count, issues, note):
        """Fingerprint of what this check actually observed.

        `claim_evidence.evidence_hash` is declared as "captured at
        assertion time … a mismatch means the evidence moved under the
        claim", and every one of the 11,698 rows written before this was
        NULL. That is not free: phase 2's first honest answer for a claim
        with no fingerprint is `unverifiable`, so the cost of leaving it
        empty compounds with every claim asserted. An InvariantCheck row
        has no content hash of its own, so hash the verdict — status,
        count, and the sampled issues — which is exactly the thing a
        re-check must still agree with.
        """
        # Both imported locally: entity.py has no module-level `json`
        # (only posixpath, re, sys, Path), and the first version of this
        # method relied on one. It raised NameError, the best-effort
        # `except Exception` in _assert_invariant_claim swallowed it, and
        # claims silently stopped being asserted at all — the same
        # shape of failure this whole changeset is about, committed
        # while writing the fix for it. Caught by the regression test.
        import hashlib
        import json as _json
        payload = _json.dumps(
            {"status": status, "issue_count": int(issue_count),
             "issues": issues[:20] if issues else None, "note": note},
            sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _assert_invariant_claim(self, scope, check_name, check_row_id,
                                issue_count=0, note=None):
        """Record 'invariant <name> holds' at the observed revision.

        Only on 'ok': a claim is a positive proposition the system will
        stand behind, so there is no "the invariant fails" claim to
        make. What a violated run produces instead is an `undercuts`
        edge on whatever claim already exists at this revision — see
        `_undercut_invariant_claim`. The pair is what makes "the absence
        of a claim for a revision is meaningful" true; on its own this
        method only made it *sound* true, because the claim it wrote
        while the check passed outlived the check failing at the same
        commit.

        Best-effort throughout. Doctor is diagnostic; a claims failure
        must never change what it reports.
        """
        if not scope:
            return
        project_id, commit_id = scope
        try:
            from services import claims_service
            if not claims_service.ready():
                return
            evidence = ([{"kind": "InvariantCheck",
                          "ref": str(check_row_id),
                          "hash": self._invariant_evidence_hash(
                              'ok', issue_count, None, note)}]
                        if check_row_id else [])
            claims_service.assert_claim(
                project_id=project_id,
                commit_id=commit_id,
                statement=f"invariant {check_name} holds",
                warrant_kind='doctor-invariant',
                warrant_gloss=(
                    "the named check in `templedb doctor entities` returned "
                    "no issues against this revision"),
                asserted_by='doctor',
                evidence=evidence,
            )
        except Exception as e:
            # Warning, not debug, for the reason _reconcile_invariant
            # gives for the same choice: a claims path that silently
            # stops recording is invisible work. Proven the hard way
            # while writing this changeset — the first version of
            # _invariant_evidence_hash raised NameError on a missing
            # `json` import, this handler swallowed it at debug level,
            # and doctor went on reporting ✓ for every check while
            # asserting nothing at all. Doctor's exit status is still
            # unaffected; only the volume of the complaint changed.
            logger.warning("claim assertion skipped for %s: %s",
                           check_name, e)

    def _undercut_invariant_claim(self, scope, check_name, check_row_id,
                                  issues):
        """Attach this violated run to the claim that says it holds.

        No-ops when no such claim exists, which is the common case: most
        violated checks never passed at this revision in the first
        place. The case it exists for is the one that was wrong —
        ok at 17:12, violated at 18:15, same commit, claim untouched.
        """
        if not scope or not check_row_id:
            return
        project_id, commit_id = scope
        try:
            from services import claims_service
            if not claims_service.ready():
                return
            claims_service.undercut_claim(
                project_id=project_id,
                commit_id=commit_id,
                statement=f"invariant {check_name} holds",
                evidence=[{"kind": "InvariantCheck",
                           "ref": str(check_row_id),
                           "hash": self._invariant_evidence_hash(
                               'violated', len(issues), issues, None)}],
            )
        except Exception as e:
            # Louder than its sibling earns: failing to attach a
            # defeater leaves a claim asserting something the system has
            # just observed to be false, which is worse than never
            # having asserted it.
            logger.warning("claim undercut skipped for %s: %s",
                           check_name, e)

    def doctor_history(self, args) -> int:
        """Print the recent history of invariant check results.

        Handy for 'when did this drift first appear?' questions.
        Filter by --check to see one invariant over time."""
        from db_utils import query_all
        clauses = []
        params = []
        if args.check:
            clauses.append("check_name = ?")
            params.append(args.check)
        if args.violated_only:
            clauses.append("status != 'ok'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # id DESC is the tiebreaker, and it is load-bearing. ran_at has
        # second granularity and a doctor run inserts one row per check
        # in well under a second, so a full pass leaves ~46 rows sharing
        # a timestamp. `ORDER BY ran_at DESC LIMIT 20` then returns an
        # arbitrary 20 of those ties — SQLite does not promise an order
        # among equal keys — so the newest run was reported as a random
        # subset of itself, and which subset moved with physical row
        # layout. That is the wrong answer for the one question this
        # command exists to answer ("when did this drift first appear?"),
        # and it made test_doctor_history_prints pass or fail depending
        # on what ran before it. id is monotonic per insert, so within a
        # tied second it recovers the actual order the checks ran in.
        rows = query_all(
            f"""SELECT id, check_name, ran_at, duration_ms, status,
                       issue_count, sample_issues_json
                  FROM invariant_checks
                  {where}
                 ORDER BY ran_at DESC, id DESC
                 LIMIT ?""",
            tuple(params) + (int(args.limit),),
        )
        if not rows:
            print("(no invariant check history yet — run "
                  "`templedb doctor entities` first)")
            return 0
        marker = {'ok': '✓', 'violated': '✗', 'error': '!'}
        for r in rows:
            m = marker.get(r['status'], '?')
            summary = ('OK' if r['status'] == 'ok'
                       else f"{r['issue_count']} issue(s)"
                       if r['status'] == 'violated'
                       else 'error')
            print(f"  {m} #{r['id']:<5} {r['ran_at']}  "
                  f"{r['check_name']:<40} {summary}")
        return 0

    # Budget for _check_blob_orphans_within_budget. Module-level
    # constant rather than a magic number in the query so that raising
    # it is a visible edit. 50 MB is roughly 7% of the current file —
    # big enough to absorb a week of in-flight `file set` churn, small
    # enough that a real leak crosses it within days.
    BLOB_ORPHAN_BUDGET_BYTES = 50 * 1024 * 1024

    def _check_blob_refcount_is_accurate(self):
        """Invariant: content_blobs.reference_count equals the number of
        file_contents rows pointing at that blob.

        It did not, for the whole life of the column. Two triggers
        maintain it -- increment on INSERT, decrement on DELETE of
        file_contents -- and there was no UPDATE trigger, while
        file_contents holds exactly one row per file and is therefore
        updated in place on every `file set`. On 2026-10-06 the
        declared counts summed to 4,263 against 2,051 real rows, wrong
        on 2,073 of 12,512 blobs.

        That mattered because reference_count is the obvious gate for a
        blob collector, and a counter that over-reports by 2x makes the
        collector either useless or dangerous. Migration 127 adds the
        UPDATE trigger and backfills; this check is what stops the
        third trigger hole from going unnoticed for another year.

        Reports in aggregate plus a handful of examples: a systematic
        trigger failure produces thousands of wrong rows, and listing
        them is noise rather than evidence.
        """
        from db_utils import query_all, query_one
        row = query_one(
            """SELECT COUNT(*) AS wrong
                 FROM content_blobs cb
                WHERE cb.reference_count <> (
                      SELECT COUNT(*) FROM file_contents fc
                       WHERE fc.content_hash = cb.hash_sha256)"""
        ) or {}
        wrong = row.get('wrong', 0)
        if not wrong:
            return []
        samples = query_all(
            """SELECT cb.hash_sha256, cb.reference_count AS declared,
                      (SELECT COUNT(*) FROM file_contents fc
                        WHERE fc.content_hash = cb.hash_sha256) AS actual
                 FROM content_blobs cb
                WHERE cb.reference_count <> (
                      SELECT COUNT(*) FROM file_contents fc
                       WHERE fc.content_hash = cb.hash_sha256)
                LIMIT 5"""
        )
        detail = [
            f"{wrong:,} blob(s) have a reference_count that disagrees with "
            f"file_contents. A trigger is missing or a write path bypasses "
            f"them; re-run migration 127's backfill after fixing it"
        ]
        detail += [f"  {s['hash_sha256'][:12]} declared={s['declared']} "
                   f"actual={s['actual']}" for s in samples]
        return detail

    def _check_blob_orphans_within_budget(self):
        """Invariant: unreachable content_blobs stay under a size budget.

        `file set` writes a blob and repoints file_contents in place;
        the displaced blob survives only if a commit captured it in
        vcs_file_states. Every uncommitted intermediate write therefore
        strands one immediately, and nothing ever collected them. On
        2026-10-06 that was 8,741 blobs holding 378 MB -- 77% of all
        blob bytes and 54% of the entire 700 MB database -- accumulated
        silently because no counter, view or check reported it. The
        three blob views that do exist all describe the tiered-storage
        design that was never implemented, so `storage blob status`
        showed a healthy single-tier install while half the file was
        garbage.

        Deliberately recomputed by anti-join rather than read from
        reference_count: the counter only knows about file_contents,
        and sixteen other columns pin a hash.

        The referent set is IMPORTED from BlobCommands rather than
        re-spelled here. It used to be a second copy of the list, kept
        honest by tests/test_blob_gc.py::test_doctor_check_agrees_with_gc
        -- which earned its keep on 2026-12-06 by catching this check
        still counting nine referents after the collector grew to
        seventeen. A check that under-counts referents reports a budget
        the gc cannot reclaim; one that over-counts stays green over
        content the gc is about to delete. Importing removes the
        failure mode instead of testing for it.
        """
        from db_utils import query_one, query_all
        from cli.commands.blob import BlobCommands
        referents = BlobCommands.BLOB_REFERENTS
        present = {r['name'] for r in query_all(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        clauses = " AND ".join(
            f"NOT EXISTS (SELECT 1 FROM {t} WHERE {t}.{c} = cb.hash_sha256)"
            for t, c in referents if t in present)
        row = query_one(
            f"""SELECT COUNT(*) AS n,
                       COALESCE(SUM(cb.file_size_bytes), 0) AS bytes
                  FROM content_blobs cb WHERE {clauses}""") or {}
        n, nbytes = row.get('n', 0), row.get('bytes', 0)
        if nbytes <= self.BLOB_ORPHAN_BUDGET_BYTES:
            return []
        try:
            import os
            from config import DB_PATH
            share = f", {nbytes / os.path.getsize(DB_PATH) * 100:.0f}% of the file"
        except Exception:
            share = ""
        return [f"{n:,} unreferenced blob(s) holding "
                f"{nbytes / 1e6:.0f} MB{share} "
                f"(budget {self.BLOB_ORPHAN_BUDGET_BYTES / 1e6:.0f} MB). "
                f"`templedb storage blob gc` to preview, "
                f"`--apply` to reclaim"]

    # Grace period for _check_no_long_uncommitted_content. `file set`
    # landing content without a commit is normal and often deliberate
    # mid-task; 14 days is long past "mid-task" and well short of the
    # three months these had actually been sitting.
    UNCOMMITTED_GRACE_DAYS = 14

    def _check_no_long_uncommitted_content(self):
        """Invariant: current content is not indefinitely ahead of HEAD.

        `file set` writes file_contents without creating a commit. That
        is documented and intended -- it is what makes a scripted
        multi-step edit possible -- but nothing ever said "this has been
        uncommitted since July".

        Found 2026-10-07 while chasing what I had assumed was a scanner
        false positive: ROADMAP.md held a -662/+28 rewrite that CLAUDE.md
        already described as existing, uncommitted since 2026-07-18, and
        docs/ENTITY_GRAPH_DESIGN.md likewise since 09-03. A sweep then
        found 78 files across five projects in the same state, the
        oldest from 07-15. All of them had been materialized and pushed,
        so the public mirrors carried content templedb's own history had
        no row for -- the DB and the world agreed, and only the VCS
        disagreed with both.

        Compares against the file's last committed hash, not against
        file_contents: 'modified' in a VCS means 'differs from HEAD'.
        Confusing the two is exactly the mistake that made this look
        like a false positive for a day.

        Excludes rows whose last committed hash is the literal string
        'DELETED'. That is a sentinel the commit path writes when it
        has no content hash to record, and comparing real content
        against it always differs -- so the first version of this
        check reported 78 files when only 3 were genuinely ahead of
        HEAD, a 25x over-count. The sentinel rows are a separate and
        worse problem, reported by file_states_have_recoverable_content.
        """
        from db_utils import query_all
        rows = query_all(
            f"""WITH head AS (
                  SELECT v.file_id, v.content_hash,
                         ROW_NUMBER() OVER (
                             PARTITION BY v.file_id
                             ORDER BY c.commit_timestamp DESC, c.id DESC) rn
                    FROM vcs_file_states v
                    JOIN vcs_commits c ON c.id = v.commit_id)
                SELECT p.slug, COUNT(*) AS n,
                       MIN(fc.updated_at) AS oldest
                  FROM file_contents fc
                  JOIN project_files pf ON pf.id = fc.file_id
                  JOIN projects p ON p.id = pf.project_id
                  LEFT JOIN head h ON h.file_id = pf.id AND h.rn = 1
                 WHERE fc.is_current = 1
                   AND pf.status = 'active'
                   AND h.content_hash IS NOT NULL
                   AND h.content_hash <> 'DELETED'
                   AND h.content_hash <> fc.content_hash
                   AND fc.updated_at < datetime('now', '-{int(self.UNCOMMITTED_GRACE_DAYS)} days')
                 GROUP BY p.slug
                 ORDER BY n DESC""")
        return [
            f"{r['slug']}: {r['n']} file(s) ahead of HEAD, oldest "
            f"{r['oldest'][:10]} — content is in the DB (and in any mirror "
            f"published since) but has no commit. "
            f"`templedb vcs status {r['slug']}` to see them"
            for r in rows]

    def _check_baseline_rows_still_describe_reality(self):
        """Invariant: every unmaintained_columns_baseline row is still true.

        The baseline is a ratchet: a row in it tells
        no_new_unmaintained_columns to stop reporting that column. That
        works exactly as long as the row stays accurate -- and nothing
        re-checked. A column that starts being written keeps its row,
        and the ratchet goes on suppressing it, so the one mechanism
        that is supposed to make dead columns visible quietly hides a
        live one instead.

        Not hypothetical. edit_intents.base_revision was recorded as
        `constant` on 2026-10-03 and fixed on 10-04; the stale row
        survived, and on 10-06 I read it and asserted in a written
        report that the column was dead on all 978 rows. It was dead on
        888 and alive on 93. A row claiming `all_null` for a column
        that now has values is the same failure in the other direction.

        Checks the recorded *shape*, which is why migration 123 stores
        it rather than just the column name.
        """
        from db_utils import query_all, query_one
        issues = []
        tables = {r['name'] for r in query_all(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for row in query_all(
                "SELECT table_name, column_name, shape, reason "
                "FROM unmaintained_columns_baseline ORDER BY table_name"):
            t, c, shape = row['table_name'], row['column_name'], row['shape']
            if t not in tables:
                issues.append(
                    f"{t}.{c}: baseline names a table that no longer exists "
                    f"— drop the row")
                continue
            cols = {r['name'] for r in query_all(f'PRAGMA table_info("{t}")')}
            if c not in cols:
                issues.append(
                    f"{t}.{c}: baseline names a column that no longer exists "
                    f"— drop the row")
                continue
            try:
                if shape == 'all_null':
                    n = (query_one(
                        f'SELECT COUNT(*) AS n FROM "{t}" '
                        f'WHERE "{c}" IS NOT NULL') or {}).get('n', 0)
                    if n:
                        issues.append(
                            f"{t}.{c}: baseline says all_null but {n:,} row(s) "
                            f"have a value — the column is maintained now, so "
                            f"the ratchet is suppressing a live column")
                elif shape == 'constant':
                    n = (query_one(
                        f'SELECT COUNT(DISTINCT "{c}") AS n FROM "{t}"')
                        or {}).get('n', 0)
                    if n > 1:
                        issues.append(
                            f"{t}.{c}: baseline says constant but the column "
                            f"holds {n:,} distinct values — drop the row so "
                            f"no_new_unmaintained_columns can see it again")
            except Exception as e:
                issues.append(f"{t}.{c}: could not re-check ({e})")
        return issues

    # When the commit path stopped writing the 'DELETED' sentinel for a
    # non-deleted state. Rows from commits before this are the known,
    # unrepairable backlog; a row from after it means a write path is
    # still bypassing the guard. Dated from the 2026-10-07 investigation
    # that found the 124 rows and closed the path -- every row in the
    # backlog is 2026-09-05 or older, which is the margin saying the
    # fix held.
    CONTENT_SENTINEL_FIXED_AT = '2026-10-07'

    def _check_file_states_have_recoverable_content(self):
        """Invariant: a non-deleted file state names content we still have.

        `vcs_file_states.content_hash` is written as the literal string
        'DELETED' whenever the commit path has no hash to record --
        `ws_hash = file['content_hash'] or 'DELETED'` in
        cli/commands/vcs.py, and `new_hash or 'DELETED'` in
        VCSRepository.record_file_change. For an actual deletion that
        is a reasonable sentinel. For 'added', 'modified' or
        'unmodified' it is silent history loss: the commit claims the
        file had content and the record of what that content was is
        gone, unrecoverably, because no blob was ever stored.

        Found 2026-10-07: 124 such rows (83 added, 33 modified, 8
        unmodified). They also mislead everything downstream --
        `source_snapshots` returns 501 rows pointing at a fabricated
        content_blobs entry keyed 'DELETED' that claims 8,059 bytes and
        holds neither text nor blob, and the first version of
        no_long_uncommitted_content read them as 75 uncommitted files.

        Existing rows cannot be repaired; the bytes were never kept.
        This check is a ratchet against growth, and the commit path now
        refuses rather than writing the sentinel for a non-deleted
        state.

        Which means it must only fire on rows the *fixed* path could have
        written. It did not: it counted every historical row on every
        run, so it sat permanently red on 102 unrepairable rows from
        Jun-Sep 2026 and advised "this must not grow" with no record of
        what it had grown from. A check that is always red reports
        nothing -- growth from 102 to 103 looks exactly like the steady
        state, which is the one event it exists to catch. It is also
        unactionable by its own admission ("Not repairable"), so the
        historical half was pure noise crowding out live findings.

        The ratchet is the commit date, not a count. A count baseline
        goes stale in the wrong direction: these rows disappear when
        their commits are pruned (124 on 2026-10-07, 102 by 2026-11-28),
        so a baseline of 124 would have silently tolerated 22 new ones.
        A date cannot drift -- anything from a commit after the fix
        landed is a real regression, however many old rows come and go.
        """
        from db_utils import query_all

        rows = query_all(
            """SELECT change_type, COUNT(*) AS n,
                      MIN(c.commit_timestamp) AS oldest,
                      MAX(c.commit_timestamp) AS newest,
                      SUM(CASE WHEN c.commit_timestamp >= ?
                               THEN 1 ELSE 0 END) AS since_fix
                 FROM vcs_file_states v
                 JOIN vcs_commits c ON c.id = v.commit_id
                WHERE v.change_type <> 'deleted'
                  AND (v.content_hash = 'DELETED'
                       OR v.content_hash IS NULL)
                GROUP BY change_type ORDER BY n DESC""",
            (self.CONTENT_SENTINEL_FIXED_AT,))

        issues = []
        for r in rows:
            if not (r['since_fix'] or 0):
                continue
            issues.append(
                f"{r['since_fix']} '{r['change_type']}' file state(s) "
                f"committed since {self.CONTENT_SENTINEL_FIXED_AT[:10]} "
                f"have no recoverable content hash — the commit recorded "
                f"that the file had content and the content is gone, "
                f"unrecoverably. The commit path is supposed to refuse "
                f"this now, so a row here means a write path is bypassing "
                f"it. ({r['n']} total including the unrepairable "
                f"{r['oldest'][:10]}..{r['newest'][:10]} backlog)")
        return issues

    def _check_active_files_have_current_content(self):
        """Invariant: an active project_files row has content behind it.

        A path-only row — `status='active'` with no `is_current`
        file_contents row — is the index asserting a file exists with
        nothing behind it, and every consumer disagrees about what that
        means. get_files_for_project INNER JOINs file_contents when
        include_content=True and LEFT JOINs when False, so the
        materializer silently omits the path from every workspace it
        writes while commit's scanner finds it absent from disk and
        calls it a deletion. woofs_projects lost 8 files that way on
        2026-10-07; commit.py now skips such paths instead.

        Why this check and not that skip: the skip makes the row
        harmless, not absent. It stays in `file ls`, it inflates the
        denominator of commit's mass-deletion guard, and it is counted
        by nothing — classify_edit_tree and _warn_if_behind both INNER
        JOIN file_contents, so a path-only row is invisible to the two
        functions that decide whether a tree is safe to commit from.
        commit.py's comment named THIS as the reporter and pointed at
        file_states_have_recoverable_content, which checks a different
        table (vcs_file_states sentinels) and would never have fired.
        The coverage was asserted in a comment and did not exist.

        Measured 2026-10-13: 10 rows. templedb's
        src/cli/commands/workitem.py was dropped by commit 43b437da
        ("whose tables migration 070 removed") and its content rows went
        with it while status stayed 'active' — so the fix for a deleted
        file is `status='deleted'`, which tombstones the path, not
        deleting the content and leaving the index claiming it. The nine
        in woofs_projects are a second mechanism: .env files and
        playwright artifacts the scanner indexed and whose content was
        deliberately never stored.

        Repairable, unlike the sentinel rows: nothing was lost, the
        index is just wrong about a file's state.

        Scoped to files the DB has committed at least once, which is
        what makes this a defect rather than a phase. The importer
        indexes an untracked file it scans into project_files without a
        file_contents row — content lands at commit — so between a
        `vcs status --refresh` and the next commit, a brand-new file is
        legitimately an active row with no content. Requiring a
        non-deleted vcs_file_states row excludes that window while still
        catching both ways the rows are actually made: a resurrected
        tombstone (whose earlier 'added'/'modified' states remain) and a
        commit whose file_contents write silently matched nothing.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT p.slug, COUNT(*) AS n,
                      MIN(pf.file_path) AS example
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                WHERE pf.status = 'active'
                  AND NOT EXISTS (
                      SELECT 1 FROM file_contents fc
                       WHERE fc.file_id = pf.id AND fc.is_current = 1)
                  AND EXISTS (
                      SELECT 1 FROM vcs_file_states v
                       WHERE v.file_id = pf.id
                         AND v.change_type <> 'deleted')
                GROUP BY p.slug ORDER BY n DESC""")
        return [
            f"{r['slug']}: {r['n']} active file row(s) have no current "
            f"content (e.g. {r['example']}) — the materializer skips them "
            f"and commit's scanner reads them as deletions. Set "
            f"status='deleted' if the file is gone, or store its content"
            for r in rows]

    def _check_branch_heads_are_published(self):
        """Invariant: a branch head names a commit in the published view.

        Migration 107 defines the published view as
        `vcs_commits WHERE session_id IS NULL` and specifies publish as
        the only thing that advances the shared head. The
        `update_branch_head_on_commit` trigger does not know that: it
        fires AFTER INSERT ON vcs_commits unconditionally, with no
        ancestry test and no session test, so a session's first private
        commit installs itself as the shared head immediately.

        Measured 2026-12-13: 208 of 2,224 commits were still private,
        and two projects' branch head was a private commit of a session
        that had ended months earlier — templedb-backup-service (session
        917, ended 2026-09-25) and armat-sur (session 1338, ended
        2026-11-21), the latter with no published commits at all. Its
        published view is empty and it still has a HEAD.

        A session that dies mid-work therefore leaves its tip installed
        as everyone's HEAD, and nothing noticed: checkout-gc judges
        trees, `vcs session gc` judges sessions, and no invariant judged
        this. Reports rather than repairs, because the two remedies
        (publish the tip, or end-and-reconcile the session) differ in
        what they assert about work nobody has looked at in two months.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT p.slug, b.branch_name,
                      substr(c.commit_hash, 1, 12) AS hash,
                      c.commit_timestamp,
                      s.id AS sid, s.name AS sname, s.ended_at
                 FROM vcs_branches b
                 JOIN projects    p ON p.id = b.project_id
                 JOIN vcs_commits c ON c.id = b.head_commit_id
                 LEFT JOIN vcs_sessions s ON s.id = c.session_id
                WHERE c.session_id IS NOT NULL
                ORDER BY c.commit_timestamp""")
        return [
            f"{r['slug']}/{r['branch_name']}: head {r['hash']} "
            f"({r['commit_timestamp'][:10]}) is still owned by session "
            f"#{r['sid']} ({r['sname']}"
            f"{', ended ' + r['ended_at'][:10] if r['ended_at'] else ', active'})"
            f" — it is not in the published view, so other sessions are "
            f"building on work that was never published. Publish it "
            f"(`templedb publish run {r['slug']}`) or reconcile the session"
            for r in rows]

    def _check_session_bases_are_not_self_owned(self):
        """Invariant: a session's fork point is not its own commit.

        `vcs_session_heads.base_commit_id` is specified as "the shared
        HEAD it forked from" and is the only record of what a session's
        work was built on. For agent/intent — originator authorities, so
        nothing upstream holds the fact — losing it loses it for good.

        It was written wrong on every row until 2026-12-13.
        `commit.py` seeded it from `vcs_branches.head_commit_id` AFTER
        calling create_commit, by which point
        update_branch_head_on_commit had already moved that head to the
        commit just made, so the "shared HEAD at session start" recorded
        was the session's own first commit. 103 of 109 rows carry that
        value; the 6 that read clean do so only because a later publish
        cleared the base commit's session_id.

        The second consequence is the one that cost work:
        publish_session_head's CAS is `WHERE head_commit_id IS
        <base_commit_id>`, so for a multi-commit session it matched
        nothing and publish reported 'diverged' — blaming a race — when
        no other session had touched the branch. That is the
        stranded-commits failure reconcile_session_head was written to
        work around, and the root cause was the base, not a race.

        Rows written before the fix stay wrong; migration 155 does not
        backfill them, because the honest reconstruction (the first
        commit's parent, via vcs_commit_parents) is only available for
        sessions that published, and guessing the rest would manufacture
        exactly the unearned provenance this check exists to catch.
        """
        from db_utils import query_all, query_one
        # The listing is capped, the count is not. Reporting only the
        # capped rows made the check understate itself: it printed
        # "20 issue(s)" against 109 real ones, which reads as a measured
        # total rather than a page of one. A bounded sample is fine; a
        # bounded sample presented as the whole is the same defect this
        # check exists to catch.
        total = (query_one(
            """SELECT COUNT(*) AS n
                 FROM vcs_session_heads sh
                 JOIN vcs_commits bc ON bc.id = sh.base_commit_id
                WHERE bc.session_id = sh.session_id""") or {}).get('n', 0)
        rows = query_all(
            """SELECT sh.id, sh.session_id, s.name AS sname,
                      p.slug, b.branch_name, sh.updated_at
                 FROM vcs_session_heads sh
                 JOIN vcs_commits  bc ON bc.id = sh.base_commit_id
                 JOIN vcs_branches b  ON b.id  = sh.branch_id
                 JOIN projects     p  ON p.id  = b.project_id
                 LEFT JOIN vcs_sessions s ON s.id = sh.session_id
                WHERE bc.session_id = sh.session_id
                ORDER BY sh.updated_at DESC
                LIMIT 20""")
        out = [
            f"vcs_session_heads #{r['id']} ({r['slug']}/{r['branch_name']}, "
            f"session #{r['session_id']} {r['sname'] or ''}): base_commit_id "
            f"names a commit this session made, so the fork point was never "
            f"recorded — publish will report a false divergence if the "
            f"session has more than one commit"
            for r in rows]
        if total > len(rows):
            out.append(
                f"({total} rows violate this invariant; the {len(rows)} most "
                f"recently updated are listed above. Migrations 161 and 162 "
                f"backfill every row whose fork point is derivable from the "
                f"first commit's parent; the remainder had their session "
                f"link cleared by publish and cannot be recovered.)")
        return out

    def _check_commit_project_matches_branch_project(self):
        """Invariant: a commit's project agrees with its branch's project.

        `vcs_commits` carries both `project_id` and `branch_id`, and
        `vcs_branches` carries `project_id` too, so the project of a
        commit is derivable two ways. Nothing enforced that they agree.

        Not hypothetical bookkeeping: claims_service resolves a commit's
        slug through vcs_branches while coverage() resolves it through
        vcs_commits.project_id, and the comment at `_mirror_to_graph`
        says explicitly that joining the other way "would build a
        different ref on any project where the two disagree, and
        silently duplicate the entity". The code anticipates the
        divergence and routes around it; this asserts it does not
        happen, so the workaround can eventually go.

        Clean as of 2026-12-13 across 2,224 commits.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT substr(c.commit_hash, 1, 12) AS hash,
                      pc.slug AS commit_project, pb.slug AS branch_project
                 FROM vcs_commits  c
                 JOIN vcs_branches b  ON b.id  = c.branch_id
                 JOIN projects     pc ON pc.id = c.project_id
                 JOIN projects     pb ON pb.id = b.project_id
                WHERE c.project_id <> b.project_id
                LIMIT 20""")
        return [
            f"commit {r['hash']} says project {r['commit_project']} but its "
            f"branch belongs to {r['branch_project']} — the two ways of "
            f"deriving a commit's project disagree, so a Commit entity can "
            f"be built under two different external_refs"
            for r in rows]

    def _check_authority_claims_are_stable(self):
        """Invariant: no entity's source_authority has been overwritten
        by a second adapter since the last acknowledged flip.

        Replaces `symbol_refs_are_authority_disjoint`, which could not
        fail. That check was:

            SELECT external_ref, COUNT(DISTINCT source_authority)
              FROM entities WHERE kind = 'Symbol'
             GROUP BY external_ref
            HAVING COUNT(DISTINCT source_authority) > 1

        `entities` is UNIQUE(kind, external_ref), so there is at most
        one row per group and therefore exactly one source_authority per
        group. The HAVING clause is unsatisfiable. It returned `ok` on
        every run it ever had, independent of the state of the world,
        and asserted a HEAD-covering claim each time.

        Its own docstring described the real failure mode correctly --
        "whichever ingests second wins and silently relabels the other's
        node" -- which shows up as ONE row whose authority changed, not
        as two rows. The query looked for the wrong shape. This is the
        right shape, and the place that records it is
        `observations_archive`, whose trigger captures
        prior_source_authority on every such update.

        Widened past Symbol, because Symbol is not where it happened.
        Three kinds have more than one writer: Symbol (python +
        scip-typescript), Machine (`templedb` at the fleet adapter,
        `nix` at the generation adapter) and Commit (git ingest plus
        claims_service's scope mirror). The single authority flip in the
        graph's whole history is Machine/zMothership2 on 2026-10-07,
        nix -> templedb, and nothing watched Machine.

        Baselined rather than absolute, the same way
        file_states_have_recoverable_content learned to be: an
        already-understood flip must stop being reported or the check
        becomes a permanent red nobody reads. Acknowledge one by
        inserting its archive id into
        `acknowledged_authority_flips`.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT oa.id, oa.entity_kind, oa.entity_ref,
                      oa.prior_source_authority AS was,
                      oa.source_authority       AS now_,
                      oa.observed_at
                 FROM observations_archive oa
                WHERE oa.prior_source_authority IS NOT oa.source_authority
                  AND oa.prior_source_authority IS NOT NULL
                  AND oa.id NOT IN (SELECT archive_id
                                      FROM acknowledged_authority_flips)
                ORDER BY oa.observed_at DESC
                LIMIT 20""")
        return [
            f"{r['entity_kind']}/{r['entity_ref']} was relabelled "
            f"{r['was']} -> {r['now_']} at {r['observed_at']} — two adapters "
            f"write this kind into one UNIQUE(kind, external_ref) namespace "
            f"and the second overwrote the first's claim. Fix the ref "
            f"encoding or retire an adapter; acknowledge with "
            f"`INSERT INTO acknowledged_authority_flips (archive_id, note) "
            f"VALUES ({r['id']}, '...')`"
            for r in rows]

    def _check_symbol_refs_are_authority_disjoint_RETIRED(self):
        """Retained only as the explanation of why it was replaced.

        Not in the `checks` list. See
        `_check_authority_claims_are_stable`.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT external_ref, COUNT(DISTINCT source_authority) AS n,
                      GROUP_CONCAT(DISTINCT source_authority) AS auths
                 FROM entities WHERE kind = 'Symbol'
                GROUP BY external_ref
                HAVING COUNT(DISTINCT source_authority) > 1
                LIMIT 20""")
        return [f"Symbol/{r['external_ref']} is claimed by {r['n']} "
                f"authorities ({r['auths']}) — one is silently "
                f"overwriting the other on each ingest"
                for r in rows]

    def _check_machines_with_generations_are_registered(self):
        """Invariant: a machine we have generations for is in the registry.

        Two authorities describe machines and they disagree. The
        `templedb` authority has `fleet_machines` — bza-localhost,
        localhost, vultr-woofs, web1, zMothership3 — every one of which
        `summary` reports as "never deployed via templedb". The `nix`
        authority has 156 nix_generations, all from **zMothership2**,
        which is absent from the registry entirely.

        So the registry lists exactly the machines that have done
        nothing, and omits the one doing everything. The graph papered
        over it: Machine/zMothership2 exists with
        source_authority='nix' because the nix adapter synthesised it
        from generations, sitting alongside five 'templedb' Machines
        from the registry. Two charts, no agreement, nothing noticing.

        This is also why migration 130's
        nix_generations.machine_id backfill matched 0 of 156 rows. The
        backfill is correct — it joins on machine_name — and there is
        simply no registry row to join to. Fixing the FK means
        registering the host, which is a decision about the user's
        fleet rather than a repair, so it is reported rather than
        performed.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT DISTINCT g.machine_name, COUNT(*) AS n
                 FROM nix_generations g
                WHERE g.machine_name IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM fleet_machines m
                                   WHERE m.machine_name = g.machine_name)
                GROUP BY g.machine_name ORDER BY n DESC""")
        return [
            f"{r['machine_name']}: {r['n']} nix generation(s) but no "
            f"fleet_machines row — nix_generations.machine_id stays NULL "
            f"for all of them, and Machine/{r['machine_name']} exists in "
            f"the graph only because the nix adapter synthesised it"
            for r in rows]

    def _check_generation_log_covers_profile_links(self):
        """Invariant: every system generation still on disk is logged.

        `record_generation` is called from SystemService's switch path
        inside `except Exception as e: logger.warning(...)`. When it
        fails it therefore fails *quietly* -- one warning line in the
        several hundred lines of nix build output a switch produces --
        and nothing downstream notices that the generation log has
        simply stopped growing. Every consumer (`provenance machine`,
        machines_with_generations_are_registered, the nix adapter)
        reads the table and sees a shorter history, not a broken one.

        That is not hypothetical, which is why this check exists.
        Migration 130 dropped fleet_deployments while leaving
        nix_generations.deployment_id's REFERENCES clause pointing at
        it. SQLite accepts such a schema but enforces FK targets at DML
        time, so every INSERT raised "no such table:
        main.fleet_deployments". The log stopped at generation 323
        while /nix/var/nix/profiles/system pointed at 325, and the only
        reason anyone found out was a person happening to read build
        output. Migration 133 fixed the column; this is the check that
        would have caught it on the next doctor run instead.

        Compared against all the profile symlinks rather than only the
        current one, so a hole in the middle is caught and not just a
        log that has fallen behind.

        Two deliberate asymmetries keep it quiet when it should be:

        - One-directional. Nix garbage-collects old profile links, so
          the DB legitimately holds generations no longer on disk.
          Only on-disk-but-absent-from-the-DB is a problem.
        - Floored at the first generation this machine has a row for.
          Links older than anything templedb ever recorded predate it
          watching, and are not evidence of a failure.

        Local host only: /nix/var/nix/profiles describes this machine.
        The equivalent question for a remote one is what
        `reconcile machine <name>` asks.
        """
        import os
        import re
        from pathlib import Path
        from db_utils import query_all

        profiles = Path('/nix/var/nix/profiles')
        if not profiles.is_dir():
            return []          # not a nix-profiles host; nothing to assert

        on_disk = {}
        for link in profiles.glob('system-*-link'):
            m = re.fullmatch(r'system-(\d+)-link', link.name)
            if m:
                on_disk[int(m.group(1))] = link
        if not on_disk:
            return []

        machine = os.uname().nodename
        rows = query_all(
            """SELECT generation_number FROM nix_generations
                WHERE machine_name = ?""", (machine,))
        known = {r['generation_number'] for r in rows}
        if not known:
            # No rows at all for this host is a different fault, and
            # machines_with_generations_are_registered is the check
            # that speaks to it. Saying "all 18 generations missing"
            # here would just be the same finding twice.
            return []

        floor = min(known)
        missing = sorted(g for g in on_disk if g not in known and g >= floor)
        if not missing:
            return []

        live = None
        current = profiles / 'system'
        if current.is_symlink():
            m = re.fullmatch(r'system-(\d+)-link',
                             os.path.basename(os.readlink(current)))
            if m:
                live = int(m.group(1))

        return [
            f"{machine}: generation {g}"
            f"{' (the live one)' if g == live else ''} is on disk at "
            f"{on_disk[g]} but has no nix_generations row — "
            f"record_generation failed silently for it, the way it did "
            f"between migrations 130 and 133"
            for g in missing]

    def _check_views_are_runnable(self):
        """Invariant: every view in sqlite_master can actually be queried.

        SQLite validates a view body at query time only -- never at
        CREATE VIEW, never at schema load, never at integrity_check. A
        view whose underlying table is dropped stays in sqlite_master
        looking perfectly healthy and fails only when someone selects
        from it.

        That is how `related_readmes` survived: migration 121 dropped
        the readme tables in a cleanup and left the view that reads
        readme_topics behind, where it sat broken through six further
        migrations until a manual schema audit tried to query it. With
        47 views and a habit of retiring tables by replacing them with
        views over their successors (commit_files, env_vars_view,
        project_env_vars_view), this is a recurring shape rather than a
        one-off.

        EXPLAIN rather than SELECT: it resolves every name and compiles
        the statement without reading a single row, so the check costs
        microseconds per view and cannot be slow on a big table.
        """
        from db_utils import query_all, get_connection
        views = query_all(
            "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name")
        conn = get_connection()
        issues = []
        for v in views:
            name = v['name']
            try:
                conn.execute(f'EXPLAIN SELECT * FROM "{name}" LIMIT 0')
            except Exception as e:
                issues.append(
                    f"view {name} does not compile: {e}. Either restore what "
                    f"it reads or DROP VIEW it — a view that cannot run is "
                    f"indistinguishable from a working one in sqlite_master")
        return issues

    # Names the interpreter supplies that symtable still reports as free.
    _IMPLICIT_NAMES = frozenset({
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__debug__",
        # bound by the compiler in any method that uses zero-arg super()
        "__class__",
        # injected into class bodies
        "__module__", "__qualname__",
        # PEP 649 (Python 3.14). Annotations are no longer evaluated at
        # definition time; the compiler synthesises an `__annotate__`
        # function per annotated scope and supplies these two names to
        # it. `symtable` reports them as free in that synthetic scope,
        # because nothing in the source binds them -- nothing in the
        # source WROTE the scope.
        #
        # Measured 2026-12-14: this invariant is green on the installed
        # build (python3.13.15) and reports 3,520 issues under the dev
        # shell (python3.14.10), every one of them one of these two
        # names, across every annotated file in the tree including
        # entity.py itself. Nothing in the repo changed; the compiler
        # did. Without this the invariant goes 3,520-red the moment the
        # package follows the dev shell to 3.14 -- the "red invariant
        # nobody can clear" that `_check_no_undefined_names`' own
        # docstring warns about two paragraphs down, arriving by
        # interpreter upgrade rather than by anyone writing a bug.
        #
        # Found while declaring this check's execution footprint for
        # `templedb verify`, which has to name the interpreter as an
        # input precisely because the verdict depends on it. See
        # docs/INCREMENTAL_VERIFICATION.md.
        "__classdict__", "__conditional_annotations__",
    })

    def _undefined_names_in(self, path: str, source: str):
        """(name, scope, lineno) for every name referenced but never bound.

        Uses stdlib symtable rather than hand-rolling scope analysis: it
        is the compiler's own view of what binds where, including
        comprehensions, globals/nonlocals and closures. Validated against
        pyflakes over this repo's src/ — exact agreement on 16/16 findings
        in the pre-fix tree and 1/1 after, with no divergence either way.
        """
        import builtins
        import symtable

        try:
            top = symtable.symtable(source, path, "exec")
        except (SyntaxError, ValueError):
            # A file that will not even parse is a different problem, and
            # python_syntax is not this check's job to report.
            return []

        known = set(dir(builtins)) | self._IMPLICIT_NAMES
        found = []

        def bound_in(table):
            return {s.get_name() for s in table.get_symbols()
                    if s.is_assigned() or s.is_imported() or s.is_parameter()}

        def walk(table, visible):
            bound = bound_in(table)
            for sym in table.get_symbols():
                name = sym.get_name()
                if not sym.is_referenced():
                    continue
                if name in bound or name in known or name in visible:
                    continue
                found.append((name, table.get_name(), table.get_lineno()))
            # A class body contributes nothing to the scopes nested in it:
            # a method cannot see its siblings or class-level assignments
            # without self/cls. Propagating them here hid real findings
            # (workitem.py's `metrics` resolved to the method of the same
            # name), so class scopes pass `visible` through unchanged.
            inherit = visible if table.get_type() == "class" else visible | bound
            for child in table.get_children():
                walk(child, inherit)

        walk(top, set())
        return found

    def _check_no_undefined_names(self):
        """Invariant: templedb's own Python has no unbound name references.

        This is the defect class that produced the 2026-10-08 CLI audit.
        Every one of the eight broken commands it found passed `--help`
        cleanly, because an undefined name is only an error when the line
        executes — argparse wiring lives at module level and never touches
        it. `templedb validate` reported PASS while logging "no such
        table" to stderr for the same reason: nothing proves a code path
        runs until it runs.

        A tree-wide scan on 2026-10-09 found 28 such names across 10
        files, against 5 the hand audit had identified. The arithmetic is
        the argument for a mechanical check: a reviewer reading for this
        found under a fifth of it.

        Reads source from the DB rather than disk so it describes what
        TempleDB holds, which is what `publish` will ship — a working
        tree can be mid-edit or stale and neither is the claim being made.

        Scoped to templedb's own files on purpose. Other tracked projects
        have their own quality bars and would park this invariant
        permanently red, which would make it furniture; `templedb entity
        dead-imports --slug <slug>` is the per-project surface.
        """
        from db_utils import query_all

        rows = query_all(
            """SELECT pf.file_path, cb.content_text
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                 JOIN file_contents fc
                      ON fc.file_id = pf.id AND fc.is_current = 1
                 JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
                WHERE p.slug = 'templedb'
                  AND pf.status = 'active'
                  AND pf.file_path LIKE '%.py'
                  AND cb.content_text IS NOT NULL
                ORDER BY pf.file_path"""
        )

        issues = []
        for row in rows:
            for name, scope, lineno in self._undefined_names_in(
                    row['file_path'], row['content_text']):
                # fleet.py keeps three `*_retired_impl` bodies that its own
                # docstrings call unreachable, deliberately preserved for
                # reference "until the module is cut" (migration 130 retired
                # the feature). Their dangling names cannot raise, and
                # flagging them would leave this invariant permanently red —
                # a red invariant nobody can clear is one nobody reads.
                # Un-retiring means renaming, which restores coverage.
                if scope.endswith('_retired_impl'):
                    continue
                where = f"{row['file_path']}:{lineno}"
                issues.append(
                    f"{where}: undefined name '{name}' in {scope}() — "
                    f"referenced but never bound, so this raises NameError "
                    f"when the line runs (and --help will not catch it)")
        return issues

    def _check_intent_applied_valid(self):
        """Invariant: edit_intents.applied_commit_id points at a real
        vcs_commits row when non-null."""
        from db_utils import query_all
        rows = query_all(
            """SELECT i.id, i.applied_commit_id
                 FROM edit_intents i
                 LEFT JOIN vcs_commits c ON c.id = i.applied_commit_id
                WHERE i.applied_commit_id IS NOT NULL AND c.id IS NULL"""
        )
        return [f"EditIntent#{r['id']} applied_commit_id={r['applied_commit_id']} "
                f"has no matching vcs_commits row" for r in rows]

    def _check_intents_have_entities(self):
        """Invariant: every edit_intents row that the last successful
        `intent` ingest could have seen has an EditIntent entity.

        Same ingest-lag defect `_check_tool_calls_have_entities` had, and
        the cutoff here is the same one for the same reason: entities are
        projected by `ingest intent` on the hourly timer, so a single
        `templedb file set` creates a row that legitimately has no entity
        until the next run and reds this check instantly. See that
        method's docstring for why naming `ingest intent` as the remedy
        cannot work for such a row.

        Writing code is the common case for the agent running `doctor
        entities`, which made this one especially noisy: the fix you just
        wrote is what reds the check you are trying to clear."""
        from db_utils import query_all
        rows = query_all(
            """SELECT i.id
                 FROM edit_intents i
                 LEFT JOIN entities e
                   ON e.kind = 'EditIntent' AND e.external_ref = CAST(i.id AS TEXT)
                WHERE e.id IS NULL
                  AND i.created_at <= COALESCE(
                        (SELECT MAX(started_at) FROM ingestion_runs
                          WHERE adapter = 'intent' AND status = 'ok'),
                        i.created_at)"""
        )
        return [f"EditIntent#{r['id']} not in entities table "
                f"(run `templedb ingest intent`)" for r in rows]

    def _check_commits_have_entities(self):
        """Invariant: every vcs_commits row that the last successful
        `git` ingest could have seen has a Commit entity.

        Same ingest-lag defect and cutoff as
        `_check_tool_calls_have_entities` — see there. `vcs commit` and
        `publish run` both red this one on the spot, so it fired on the
        very commit that carried a doctor fix. Measured 2026-12-04: 2
        commits missing an entity, 0 of them older than the last
        successful `git` ingest.

        `commit_timestamp` is UTC, as is `ingestion_runs.started_at`, so
        the comparison needs no conversion."""
        from db_utils import query_all
        rows = query_all(
            """SELECT c.id, c.commit_hash, p.slug
                 FROM vcs_commits c
                 JOIN vcs_branches b ON b.id = c.branch_id
                 JOIN projects p     ON p.id = b.project_id
                 LEFT JOIN entities e
                   ON e.kind = 'Commit'
                  AND e.external_ref = p.slug || '/' || c.commit_hash
                WHERE e.id IS NULL
                  AND c.commit_timestamp <= COALESCE(
                        (SELECT MAX(started_at) FROM ingestion_runs
                          WHERE adapter = 'git' AND status = 'ok'),
                        c.commit_timestamp)"""
        )
        return [f"Commit {r['slug']}/{r['commit_hash'][:12]} not in "
                f"entities table (run `templedb ingest git`)" for r in rows]

    def _check_no_import_cycles(self):
        """Invariant: the File → imports → File graph has no cycles.

        DFS-based cycle detection. Each cycle reported once as
        'A → B → C → A'. Cycles are a real code smell -- they make
        module-load order fragile -- and catching them mechanically is
        much cheaper than tribal knowledge.

        Language-agnostic, and named that way since 2026-10-06. The
        query filters on kind='imports' between File entities and
        nothing else, so it consumes every authority that emits those
        edges: python ingest (v1.3+) and, since the scip adapter landed
        File→imports→File, scip-typescript as well. It found a real
        TypeScript cycle the first time scip edges were present
        (bza/frontend/lib/browser/nekoProvider.ts → provider.ts →
        nekoProvider.ts), which the old name `no_python_import_cycles`
        made look misfiled. Migration 125 carries the 109 runs of
        history recorded under that name forward, so `doctor history`
        stays continuous across the rename.

        Only inspects Files with at least one outbound imports
        edge; isolated files trivially can't participate."""
        from db_utils import query_all
        # Type-only edges are excluded: TypeScript erases `import type`
        # and any reference that only reaches into a type, so such an
        # edge imposes no load order and cannot form a runtime cycle.
        # The adapter annotates them (attributes_json.type_only) rather
        # than omitting them, because dead-imports still needs to see a
        # live `import type` to avoid calling it unused.
        edges = query_all(
            """SELECT e1.external_ref AS src,
                      e2.external_ref AS dst
                 FROM relations r
                 JOIN entities e1 ON e1.id = r.from_entity_id
                 JOIN entities e2 ON e2.id = r.to_entity_id
                WHERE r.kind = 'imports'
                  AND e1.kind = 'File'
                  AND e2.kind = 'File'
                  AND COALESCE(
                        json_extract(r.attributes_json, '$.type_only'),
                        0) != 1"""
        )
        adj = {}
        for row in edges:
            adj.setdefault(row['src'], set()).add(row['dst'])

        # Iterative DFS finding cycles. Track (node, path_so_far).
        # A back-edge to any node in the current path indicates a
        # cycle; report the segment.
        cycles = []
        seen_cycles = set()  # canonicalize by sorted-tuple to dedup
        visited = set()

        for start in adj.keys():
            if start in visited:
                continue
            stack = [(start, [start])]
            path_set = {start}
            while stack:
                node, path = stack[-1]
                neighbors = adj.get(node, set()) - visited
                unvisited_neighbors = [
                    n for n in neighbors if n not in path_set
                ]
                back_edge = neighbors & path_set
                if back_edge:
                    for target in back_edge:
                        cycle = path[path.index(target):] + [target]
                        canon = tuple(sorted(cycle[:-1]))
                        if canon not in seen_cycles:
                            seen_cycles.add(canon)
                            cycles.append(cycle)
                if unvisited_neighbors:
                    nxt = unvisited_neighbors[0]
                    path_set.add(nxt)
                    stack.append((nxt, path + [nxt]))
                else:
                    visited.add(node)
                    path_set.discard(node)
                    stack.pop()
            if len(cycles) > 50:
                break  # avoid unbounded on pathological cases

        return [
            "Import cycle: " + " → ".join(c[:-1]) + " → " + c[0]
            for c in cycles[:20]
        ]

    def _check_hygiene_no_regression(self):
        """Invariant: dead_candidates for any slug hasn't grown by
        >=15 in the last 30 days without a python-adapter version
        change.

        The adapter constraint is important: when 1.7 landed the
        __module__ symbol, dead counts dropped by ~110 across all
        slugs — the inverse could happen (a resolver regression that
        inflates counts). By excluding rows where the adapter
        differs across the window, we only fire on real code drift.

        Requires >=2 hygiene_snapshots rows per slug in the window.
        Fresh slugs with only one snapshot don't fire (nothing to
        compare against yet)."""
        from db_utils import query_all
        rows = query_all(
            """
            WITH windowed AS (
              SELECT slug, taken_at, dead_candidates, adapter_version,
                     ROW_NUMBER() OVER (
                       PARTITION BY slug ORDER BY taken_at ASC
                     ) AS r_asc,
                     ROW_NUMBER() OVER (
                       PARTITION BY slug ORDER BY taken_at DESC
                     ) AS r_desc
                FROM hygiene_snapshots
               WHERE taken_at >= datetime('now', '-30 days')
            ),
            paired AS (
              SELECT
                w1.slug AS slug,
                w1.dead_candidates AS old_dead,
                w2.dead_candidates AS new_dead,
                w1.adapter_version AS old_ver,
                w2.adapter_version AS new_ver,
                w2.dead_candidates - w1.dead_candidates AS delta
              FROM windowed w1
              JOIN windowed w2 ON w1.slug = w2.slug
             WHERE w1.r_asc  = 1
               AND w2.r_desc = 1
               AND w1.taken_at < w2.taken_at
            )
            SELECT slug, old_dead, new_dead, delta,
                   old_ver, new_ver
              FROM paired
             WHERE delta >= 15
               AND (old_ver = new_ver OR old_ver IS NULL
                    OR new_ver IS NULL)
            """
        )
        return [
            f"hygiene regression: {r['slug']} dead_candidates "
            f"grew {r['old_dead']} → {r['new_dead']} (+{r['delta']}) "
            f"in the last 30 days on adapter "
            f"{r['old_ver'] or '?'}"
            for r in rows
        ]

    def _check_no_expired_active_sessions(self):
        """Invariant: no vcs_session past its declared lifetime remains
        active (ended_at IS NULL).

        Sessions carry `expected_lifetime_seconds` (default 86400) and
        `reap_policy` (default 'orphan_stages') from migration 105.
        Sessions past that horizon should have been ended; if they
        haven't, they're orphaned by a wrapper process that died
        without cleaning up. Their `vcs_working_state` rows are the
        "N file(s) staged in other sessions" noise every publish
        prints.

        Read-only: this reports drift. A future reconcile handler will
        apply each session's declared reap_policy."""
        from db_utils import query_all
        # `context` was dropped from vcs_sessions when TEMPLEDB_CONTEXT
        # was retired (#904); selecting it made this check die with
        # "no such column: context" on every run. It was never used in
        # the output below, so the column is simply gone from the SELECT.
        rows = query_all(
            """SELECT id, name, started_at,
                      COALESCE(expected_lifetime_seconds, 86400)
                        AS lifetime_s,
                      COALESCE(reap_policy, 'orphan_stages')
                        AS policy,
                      (SELECT COUNT(*) FROM vcs_working_state
                        WHERE staged_by_session_id = s.id
                          AND state != 'unmodified')
                        AS staged_rows
                 FROM vcs_sessions s
                WHERE ended_at IS NULL
                  AND CAST(strftime('%s', 'now') AS INTEGER)
                      - CAST(strftime('%s', started_at) AS INTEGER)
                      > COALESCE(expected_lifetime_seconds, 86400)"""
        )
        return [
            f"session #{r['id']} "
            f"('{r['name'] or 'unnamed'}') "
            f"expired: started {r['started_at']}, "
            f"lifetime {r['lifetime_s']}s, "
            f"policy={r['policy']}, "
            f"staged={r['staged_rows']} row(s)"
            for r in rows
        ]

    # ── transition invariants ────────────────────────────────────────────
    #
    # Each of these watches a row whose columns are individually valid and
    # jointly impossible: something advanced one region of the row's state
    # and left another still describing the world before it. None of them
    # can be expressed as a constraint, because the illegal thing is the
    # *transition*, not the state.

    @staticmethod
    def _epoch_local_iso(value):
        """Seconds since the epoch for a `datetime.now().isoformat()` string.

        Naive and therefore LOCAL, which is the whole reason this helper
        exists — see _check_health_verdict_describes_current_address.
        Returns None rather than raising, so one malformed row cannot take
        down a doctor run.
        """
        from datetime import datetime
        try:
            return datetime.fromisoformat(str(value)).timestamp()
        except Exception:
            return None

    @staticmethod
    def _epoch_utc_sqlite(value):
        """Seconds since the epoch for a SQLite CURRENT_TIMESTAMP string.

        CURRENT_TIMESTAMP is UTC with a space separator and no zone
        marker, so it must be told it is UTC before being compared with
        anything.
        """
        from datetime import datetime, timezone
        try:
            naive = datetime.strptime(str(value)[:19], '%Y-%m-%d %H:%M:%S')
            return naive.replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return None

    def _check_health_verdict_describes_current_address(self):
        """Invariant: a machine's health verdict is not older than the row
        that describes where that machine lives.

        `health_status` is an assertion about `target_host`. When the host
        moves and the verdict does not, the row keeps claiming something
        true of an address the machine no longer has — which is exactly
        how zMothership3 read 'unreachable' for two months while being up
        the entire time, on a 192.168.1.x address it had left. Worse, it
        reads as evidence: `fleet_addressing.resolve_host` treats
        `target_host` as the most authoritative answer there is, so a
        stale address also shadows the live one tailscale would supply.

        `deploy fleet machine update` clears the verdict when the host
        changes, but nothing enforces that on the other paths that write
        `target_host`, and the obligation is invisible to whoever writes
        the next one. This is the enforcement.

        DO NOT compare the two timestamps in SQL. `last_health_check_at`
        is written as `datetime.now().isoformat()` — naive LOCAL time with
        a 'T' separator — while `updated_at` is SQLite CURRENT_TIMESTAMP,
        which is UTC with a space. On this install they sit six hours
        apart on every single row even when one UPDATE wrote both, so
        `last_health_check_at < updated_at` is true for all rows, always,
        and the check would be pure noise. Both are normalised to epoch
        seconds here instead.
        """
        from db_utils import query_all
        # Tolerance, not zero: the sweep writes both columns from one
        # statement but not from one clock read, and a machine whose row
        # was touched moments after its probe is not drifting.
        TOLERANCE_S = 300
        rows = query_all(
            """SELECT machine_name, target_host, health_status,
                      last_health_check_at, updated_at
                 FROM fleet_machines
                WHERE health_status IS NOT NULL
                  AND last_health_check_at IS NOT NULL
                  AND updated_at IS NOT NULL"""
        )
        issues = []
        for r in rows:
            probed = self._epoch_local_iso(r['last_health_check_at'])
            touched = self._epoch_utc_sqlite(r['updated_at'])
            if probed is None or touched is None:
                issues.append(
                    f"{r['machine_name']}: unparseable timestamps "
                    f"(last_health_check_at={r['last_health_check_at']!r}, "
                    f"updated_at={r['updated_at']!r})")
                continue
            drift = touched - probed
            if drift > TOLERANCE_S:
                issues.append(
                    f"{r['machine_name']}: health_status="
                    f"'{r['health_status']}' was recorded "
                    f"{int(drift // 60)}m before the row was last modified "
                    f"— the verdict may describe an address other than "
                    f"'{r['target_host']}'. Re-probe with "
                    f"`templedb deploy fleet sweep`.")
        return issues

    def _check_read_handoffs_are_acked(self):
        """Invariant: a handoff note that has been read gets acked.

        read → acked is the only transition left once a note is
        delivered, and `handoff show` performs the read half as a side
        effect of *looking*. There is no `handoff unread`, so a note read
        by the wrong party is unrecoverable: it leaves the recipient's
        unread list and the `templedb status` count, and nothing ever
        says so.

        That is not hypothetical. Verifying an outgoing note by running
        `handoff show` on it set `read_at` six seconds after
        `created_at` — the sender reading their own message — which would
        have hidden it from the recipient permanently. The repair was to
        resend as a new row and leave the original as a tombstone.

        So two populations are reported. A note read within seconds of
        being created is almost certainly the sender inspecting it, and
        is worth surfacing immediately. A note read long ago and never
        acked is the ordinary unfinished-business case and is given a
        day's grace.
        """
        from db_utils import query_all
        SELF_READ_S = 60
        STALE_DAYS = 1
        rows = query_all(
            """SELECT id, from_session, to_session, to_topic,
                      substr(subject, 1, 60) AS subject,
                      created_at, read_at,
                      CAST(strftime('%s', read_at) AS INTEGER)
                        - CAST(strftime('%s', created_at) AS INTEGER)
                        AS to_read_s,
                      CAST(strftime('%s', 'now') AS INTEGER)
                        - CAST(strftime('%s', read_at) AS INTEGER)
                        AS since_read_s
                 FROM handoff_notes
                WHERE read_at IS NOT NULL
                  AND acked_at IS NULL
                ORDER BY id"""
        )
        issues = []
        for r in rows:
            dest = (f"session {r['to_session']}" if r['to_session']
                    else f"topic {r['to_topic']}" if r['to_topic']
                    else "broadcast")
            if r['to_read_s'] is not None and r['to_read_s'] <= SELF_READ_S:
                issues.append(
                    f"handoff #{r['id']} to {dest} was read "
                    f"{r['to_read_s']}s after it was created — almost "
                    f"certainly the sender's own `handoff show`, which "
                    f"removes it from the recipient's unread list. "
                    f"Resend it; there is no mark-unread. "
                    f"(\"{r['subject']}\")")
            elif (r['since_read_s'] or 0) > STALE_DAYS * 86400:
                issues.append(
                    f"handoff #{r['id']} to {dest} read "
                    f"{(r['since_read_s'] or 0) // 86400}d ago, never "
                    f"acked (\"{r['subject']}\")")
        return issues

    # How long a session with no process behind it must be idle before it
    # is called abandoned. Six hours is longer than any gap inside a
    # working session and far shorter than the days these actually sit
    # for; the point is to exclude a session being driven right now
    # through fresh shells, not to time anything precisely.
    ACTIVE_SESSION_IDLE_GRACE_HOURS = 6

    def _check_active_sessions_have_live_processes(self):
        """Invariant: an active vcs_session has a process behind it.

        `ended_at IS NULL` is read all over as "someone is working here":
        it decides which edit tree gets adopted, what `vcs status`
        reports, and what `checkout-gc` may collect. A row whose PID is
        gone keeps making that claim with nobody behind it.

        Complementary to no_expired_active_sessions, which fires on age.
        A session can be well inside its declared lifetime and already
        dead — the reason dead-PID sessions younger than a day have to be
        ended by hand — and conversely an *expired* row can be a live
        long-running daemon that must not be reaped. Age and liveness are
        different questions; this one asks liveness.

        Only sessions recorded on this host are considered, because a PID
        means nothing across machines, and a session from another host
        would otherwise be reported dead on every run here.

        Staged row counts are included because that is what makes it
        urgent rather than untidy: a dead session still holding staged
        rows is how work gets stranded and then reaped — session 1216 was
        ended by stale-timeout with uncommitted content in
        `file_contents`.

        **`vcs_sessions.pid` alone is not liveness.** It records whatever
        process ran `vcs session start`, and under the agent CLI that is
        a Bash tool-call shell which exits seconds later — the same fact
        CLAUDE.md documents for staging ("each agent Bash tool call gets
        a fresh shell with a fresh session-leader PID"). Probing it meant
        every agent-created session was flagged the moment it was
        created and stayed flagged forever. On 2026-11-28 this check
        listed 43 sessions and not one of the 43 recorded pids was
        alive, including the session that run was actively committing
        through; following the advice would have ended live sessions.
        That is worse than silence, because the operator who trusts it
        once stops trusting the rest of the output.

        So probe the process that actually tracks the session, and
        require idleness as well:

        * `claude-code-agent-<N>` names are minted by the agent provider
          with N = the serving backend's pid. That backend is what the
          session's life follows, so it is the pid to test — not the
          shell recorded in the row.
        * A session named explicitly (`--name agent-foo`) is addressed
          by name through TEMPLEDB_SESSION across any number of shells,
          so its recorded pid is incidental by construction. For those,
          liveness has to come from activity.

        Activity is the max of its commits, its staged rows' mtimes and
        its checkout syncs. A session idle past the grace window with no
        process behind it is genuinely abandoned; one that wrote a
        commit a minute ago is not, whatever its recorded pid says.
        """
        from db_utils import query_all
        import os
        import re
        import socket
        this_host = socket.gethostname()
        rows = query_all(
            """SELECT id, name, pid, started_at, host,
                      (SELECT COUNT(*) FROM vcs_working_state
                        WHERE staged_by_session_id = s.id
                          AND state != 'unmodified')
                        AS staged_rows,
                      MAX(COALESCE(
                          (SELECT MAX(commit_timestamp) FROM vcs_commits
                            WHERE session_id = s.id), ''),
                          COALESCE(
                          (SELECT MAX(last_modified) FROM vcs_working_state
                            WHERE staged_by_session_id = s.id), ''),
                          COALESCE(
                          (SELECT MAX(last_sync_at) FROM checkouts
                            WHERE session_id = s.id), ''),
                          s.started_at) AS last_active,
                      CAST((julianday('now') - julianday(MAX(COALESCE(
                          (SELECT MAX(commit_timestamp) FROM vcs_commits
                            WHERE session_id = s.id), ''),
                          COALESCE(
                          (SELECT MAX(last_modified) FROM vcs_working_state
                            WHERE staged_by_session_id = s.id), ''),
                          COALESCE(
                          (SELECT MAX(last_sync_at) FROM checkouts
                            WHERE session_id = s.id), ''),
                          s.started_at))) * 24 AS INTEGER) AS idle_hours
                 FROM vcs_sessions s
                WHERE ended_at IS NULL
                  AND pid IS NOT NULL
                  AND host = ?
                ORDER BY id""",
            (this_host,)
        )
        issues = []
        for r in rows:
            # The pid whose life the session actually follows. For an
            # agent-provider session that is the backend named in the
            # row's own name; the recorded pid is a dead shell either way.
            m = re.search(r'claude-code-agent-(\d+)$', r['name'] or '')
            tracked = int(m.group(1)) if m else None

            # /proc is the authority; os.kill(pid, 0) would also answer
            # but raises for a live process owned by another user, which
            # would read as "alive" for the wrong reason.
            if tracked is not None and os.path.exists(f"/proc/{tracked}"):
                continue
            if tracked is None and os.path.exists(f"/proc/{r['pid']}"):
                continue

            # Recent activity outranks a missing process: a session being
            # driven by name through fresh shells has no process of its
            # own to find.
            idle = r['idle_hours'] or 0
            if idle < self.ACTIVE_SESSION_IDLE_GRACE_HOURS:
                continue

            staged = r['staged_rows'] or 0
            urgency = (f", holding {staged} staged row(s)" if staged
                       else "")
            gone = (f"backend PID {tracked} is gone" if tracked is not None
                    else f"no process behind it (recorded PID {r['pid']})")
            issues.append(
                f"session #{r['id']} ('{r['name'] or 'unnamed'}') is "
                f"active but {gone} and it has been idle {idle}h "
                f"(last activity {r['last_active']}){urgency}. "
                f"End it with `templedb vcs session end {r['id']}`"
                + (" — it names any divergent file first." if staged
                   else "."))
        return issues

    def _check_no_stale_deploy_stage_runs(self):
        """Invariant: no deploy_stage_runs row has ended_at IS NULL for
        more than 15 minutes.

        Every stage records via a context manager that sets ended_at on
        exit (success or exception). A stuck-open row means the wrapping
        process died mid-stage without unwinding — the classic silent
        no-op indicator we spent a session chasing. Fires loud when
        drift starts, instead of the current 'everything says it worked
        but nothing changed' failure mode."""
        from db_utils import query_all
        rows = query_all(
            """SELECT id, stage_kind, slug, started_at,
                      substr(input_hash,1,12) AS input12,
                      metadata_json
                 FROM deploy_stage_runs
                WHERE ended_at IS NULL
                  AND CAST(strftime('%s', 'now') AS INTEGER)
                      - CAST(strftime('%s', started_at) AS INTEGER)
                      > 900
                ORDER BY started_at ASC"""
        )
        return [
            f"stage run #{r['id']} ({r['stage_kind']} on {r['slug']}) "
            f"stuck since {r['started_at']} "
            f"(input={r['input12'] or 'none'})"
            for r in rows
        ]

    def _check_working_state_files_exist(self):
        """Invariant: every vcs_working_state.file_id resolves to an
        existing project_files row.

        The FK has ON DELETE CASCADE, but sync_engine and some
        migrations bulk-delete with FKs disabled — leaving orphaned
        working_state rows that blow up commit's vcs_file_states insert
        (same FK, fires when commit tries to record the row). Caught
        this class of bug the hard way in session recap 2026-09-19.
        Vcs commit now defensively reaps them; this check catches
        drift between reaps."""
        from db_utils import query_all
        rows = query_all(
            """SELECT ws.id, ws.file_id, ws.staged_by_session_id,
                      ws.state, ws.project_id
                 FROM vcs_working_state ws
            LEFT JOIN project_files pf ON pf.id = ws.file_id
                WHERE pf.id IS NULL
                LIMIT 50"""
        )
        return [
            f"working_state #{r['id']} (project={r['project_id']}, "
            f"state={r['state']}, session={r['staged_by_session_id']}) "
            f"references missing project_files.id={r['file_id']}"
            for r in rows
        ]

    def _check_promoted_findings_are_reconciled(self):
        """Invariant: no promoted finding has vanished without undercutting
        the claim it supported.

        `claims promote` turns an agent's finding into supporting
        evidence for a scoped claim (migration 166), and
        `store.remove_section_entry` attaches the defeater when the
        finding is retracted. That hook is the single chokepoint both
        `templedb_agent_finding_remove` and the Emacs "user deleted it"
        path pass through — and a hook is only as good as the build the
        DELETING process is running.

        Measured 2026-12-23, which is why this check exists: immediately
        after a system-switch, the agent server was still executing the
        previous store path, which predated `finding_promotion`
        entirely. Retracting finding 1147/5e210cf137aa therefore deleted
        the sections row and left claim #3019 reading `standing` on
        evidence its own author had just withdrawn. The hook had not
        failed; it was not present in the process that did the delete.
        `long_lived_processes_match_installed_build` catches the stale
        build, but only while the process is still up — it says nothing
        about the rows that process already wrote.

        So this is the reconciliation half, and it is deliberately not a
        hook: it asks the question from the data rather than from the
        code path, which is the only form that survives an out-of-process
        writer, a direct SQL deletion, or a server running last month's
        build.

        A promotion whose finding is gone is NOT by itself a problem —
        that is the normal end state of a retraction. The violation is
        specifically `retracted_at IS NULL`: the promotion still claims
        to be live support while the thing supporting it no longer
        exists. The remedy is to attach the defeater that was missed:

            finding_promotion.on_finding_retracted(session_id, entry_id)

        which is idempotent and works from the promotion row alone,
        because that row keeps the finding text precisely so the
        evidence can outlive the finding.
        """
        from db_utils import query_all
        try:
            rows = query_all(
                """SELECT p.session_id, p.entry_id, p.claim_id,
                          substr(p.finding_text, 1, 60) AS gist
                     FROM agent_finding_promotions p
                LEFT JOIN agent_session_sections s
                       ON s.session_id = p.session_id
                      AND s.section = 'findings'
                      AND s.entry_id = p.entry_id
                    WHERE p.retracted_at IS NULL
                      AND s.id IS NULL
                    ORDER BY p.claim_id
                    LIMIT 50"""
            )
        except Exception:
            # Migration 166 not applied yet: nothing to reconcile, and a
            # missing table is not a violated invariant.
            return []
        return [
            f"claim #{r['claim_id']} still counts finding "
            f"{r['session_id']}/{r['entry_id']} as support, but that finding "
            f"is gone from agent_session_sections and the promotion was "
            f"never marked retracted — the claim rests on withdrawn "
            f"evidence (\"{r['gist']}...\"). Fix: "
            f"finding_promotion.on_finding_retracted({r['session_id']}, "
            f"'{r['entry_id']}')"
            for r in rows
        ]

    def _check_foreign_keys_hold(self):
        """Invariant: no row references a row that is not there.

        `PRAGMA foreign_key_check` over the whole database, which is the
        generic form of a check this file already had one table's worth
        of. `working_state_references_valid_files` exists because
        "sync_engine and some migrations bulk-delete with FKs disabled";
        that is not a property of `vcs_working_state`, it is a property
        of every table, and writing one check per table means the
        thirteenth orphan class is found by whoever trips over it.

        The hole is wider than migrations. `apply_standard_pragmas` sets
        `foreign_keys=ON`, so everything going through `db_utils` is
        safe — but **the sqlite3 CLI defaults the pragma OFF**, and the
        templedb-query skill hands out `sqlite3 <db> "..."` invocations.
        A write run that way is not refused, it silently orphans, and
        the shell reports success because nothing failed. That was
        reported as "sqlite3 -bail exits 0 after a runtime error"; the
        exit code turns out to be innocent — measured on 3.51.2, -bail
        exits 1 on a mid-script constraint failure and 19 on a
        single-statement one. What exits 0 is the delete that *was not
        an error*, because the pragma was off. Same pragma as the
        `project rm` bug, read from the other side: ON made the delete
        impossible, OFF makes it silently wrong.

        Cheap enough to run every time: 0 violations over 163 tables in
        well under the `doctor entities` budget, because the pragma
        walks indexes rather than joining.

        Capped at 50 rows like the checks above it. A violation here is
        usually a bulk event, and 20,000 identical lines is not more
        informative than 50.
        """
        from db_utils import query_all
        rows = query_all(
            """
            SELECT "table" AS tbl, rowid AS rid, parent, fkid
              FROM pragma_foreign_key_check
             LIMIT 50
            """
        )
        return [
            f"{r['tbl']} rowid={r['rid']} references a missing "
            f"{r['parent']} row (foreign key #{r['fkid']})"
            for r in rows
        ]

    # A WAL this large means checkpoints have been blocked. Steady
    # state is bounded by wal_autocheckpoint (1000 pages ~= 4 MB at a
    # 4096-byte page), so anything in the hundreds of MB is not normal
    # growth -- it is a high-water mark from an event, and 25x the
    # ceiling is comfortably clear of any honest burst.
    WAL_BUDGET_BYTES = 100 * 1024 * 1024

    def _check_wal_within_size_budget(self):
        """Invariant: the -wal sidecar has not ballooned.

        A PASSIVE checkpoint -- the automatic kind -- cannot advance
        past the oldest open read snapshot, and never shrinks the file
        regardless. So a long-lived reader holding a snapshot across a
        large write burst lets the WAL grow without bound, and once
        grown it stays grown: nothing in normal operation truncates it.

        On 2026-09-25 it reached 9.1 GB and every read against the DB
        was ~100x slower than it should have been (`templedb summary`
        took over 200s against 2.4s on a drained copy). It had been
        that way long enough for a session recap to be written about
        it, because nothing anywhere reported the file size.

        Pure read -- deliberately does NOT checkpoint. Running one here
        would make the check self-defeating on the happy path and
        hide the very condition it exists to report. That is also why
        this cannot report the *checkpointed* frame count, which only a
        checkpoint returns: it reports the holders instead, which is the
        half the operator could not get without a /proc sweep.
        """
        import os
        from config import DB_PATH

        wal = f"{DB_PATH}-wal"
        try:
            size = os.path.getsize(wal)
        except OSError:
            # No -wal at all is the healthiest possible answer: either
            # the DB is not in WAL mode or it is fully checkpointed.
            return []
        if size <= self.WAL_BUDGET_BYTES:
            return []

        # Frames, not just bytes: the frame number is what a PASSIVE
        # checkpoint reports as pinned, so quoting it here lets the
        # reader compare the two without converting units under pressure.
        # A WAL frame is a 24-byte header plus one page, after a 32-byte
        # file header.
        try:
            from db_utils import query_one
            page = (query_one("PRAGMA page_size") or {}).get('page_size', 4096)
        except Exception:
            page = 4096
        frames = max(0, (size - 32)) // (page + 24) if page else 0
        try:
            db_mb = os.path.getsize(DB_PATH) / 1e6
            ratio = f", {size / 1e6 / db_mb:.1f}x the database" if db_mb else ""
        except OSError:
            ratio = ""

        detail = (f"{wal} is {size / 1e9:.2f} GB / ~{frames:,} frames "
                  f"(budget {self.WAL_BUDGET_BYTES / 1e6:.0f} MB){ratio}")

        # Name the processes actually holding a read mark, measured from
        # the -shm read marks joined to /proc/locks -- the same source
        # `admin db check` uses, now shared rather than reimplemented.
        #
        # This check used to guess instead, from "the oldest process with
        # the database open is probably the pin". That is wrong whenever
        # the oldest holder is long-lived but idle, which here it always
        # was: it named pid 2175 (`ai mcp daemon`) holding nothing but
        # the lock byte every connection holds, while the real pin sat in
        # two `ai agent serve --stdio` processes further down. An
        # operator sent at the wrong pid restarts the wrong thing, sees
        # the WAL keep growing, and reasonably concludes the remediation
        # does not work. The pin behind that advice went eight sightings
        # before anyone identified its holder.
        from db_utils import wal_pin_holders
        marks = wal_pin_holders(DB_PATH)
        if marks:
            detail += ". Holding a read mark: " + "; ".join(
                f"frame {frame:,} pid {pid} {cmd}"
                for frame, pid, cmd in marks)
            detail += (". The LOWEST frame is the one holding the line — "
                       "a PASSIVE checkpoint cannot advance past it, and "
                       "releasing a higher one only moves the limit up to "
                       "the next. Restart that holder")
        else:
            # No read mark and an oversized WAL is a different situation:
            # nothing is pinning, so the file is merely un-truncated
            # rather than un-checkpointable. Saying so keeps the operator
            # from hunting a holder that does not exist. Falling back to
            # the open-handle list here would re-introduce exactly the
            # wrong-pid advice this replaced.
            detail += (". No process holds a read mark, so nothing is "
                       "pinning it — the file is simply un-truncated")
        detail += (". `PRAGMA wal_checkpoint(TRUNCATE)` reclaims it once "
                   "nothing pins it; journal_size_limit keeps it bounded "
                   "afterwards")
        return [detail]

    OFFSITE_BACKUP_MAX_AGE_HOURS = 48

    def _check_offsite_backup_is_recent(self):
        """Invariant: a backup has left this machine recently.

        `templedb-backup.timer` runs `storage backup gcs` daily and
        `backup_history` gets a row per *successful* upload, so the
        absence of a row is the whole signal. Nothing read it until
        now, which meant a failing backup was indistinguishable from a
        working one without going to the journal.

        It had already happened. On 2026-10-25 the unit fired about a
        minute after boot, could not resolve oauth2.googleapis.com, and
        exited 1 -- after writing the 348 MB local copy but before
        uploading it. `backup_history` shows a clean one-day hole
        between 10-24 and 10-26 and nothing anywhere said so. That one
        was transient and the next day succeeded; expired credentials
        or a deleted bucket would look identical and would not recover.

        Deliberately scoped to *remote* providers. A `local` row means a
        file on the same disk as the database it is protecting, which is
        not a backup against the failure mode that matters. The rows
        record their provider as `gcs:<bucket>` / `local`, so `local` is
        the exclusion rather than a `gcs` allowlist -- a future provider
        should count without editing this check.

        48 hours, not 24: a daily timer that slips a few hours, or a
        machine that was off overnight, is not a fault. Two missed
        firings is.

        A failed or unfinished latest attempt is reported at once, from
        the record `backup_attempt` keeps. The 48 hours are for a timer
        that did not fire, where there is no attempt to report on.

        Passive by design -- reads `backup_history` and that record. It
        cannot tell you the object is still in the bucket; that is a
        network question and belongs in `reconcile`.
        """
        import backup_attempt
        from db_utils import query_one

        issues = []
        problem = backup_attempt.problem()
        if problem:
            issues.append(
                f"{problem}. Retry with `systemctl --user start "
                f"templedb-backup.service`; details in `journalctl --user "
                f"-u templedb-backup.service -n 50`")

        row = query_one(
            """SELECT backed_up_at, provider,
                      size_bytes,
                      CAST((julianday('now') - julianday(backed_up_at))
                           * 24 AS INTEGER) AS age_hours
                 FROM backup_history
                WHERE provider IS NOT NULL
                  AND provider <> 'local'
                ORDER BY backed_up_at DESC
                LIMIT 1"""
        )

        if not row:
            # Empty history is "nothing to assert", not a violation --
            # the same shape as wal_within_size_budget returning [] when
            # there is no -wal, and ingested_authorities_not_emptied only
            # complaining about an authority that *once* had rows. A
            # fresh database has never been backed up and telling it so
            # would make every new install and every test fixture red.
            #
            # The failure this guards is "backups were working and
            # stopped", which the staleness branch below covers.
            return issues

        age = row['age_hours'] or 0
        if age <= self.OFFSITE_BACKUP_MAX_AGE_HOURS:
            return issues

        mb = (row['size_bytes'] or 0) / 1e6
        return issues + [
            f"last off-machine backup was {age}h ago "
            f"({row['backed_up_at']}, {row['provider']}, {mb:.0f} MB) — "
            f"over the {self.OFFSITE_BACKUP_MAX_AGE_HOURS}h budget, so at "
            f"least two daily firings produced no upload. The local copy "
            f"may still be being written while the upload fails, which "
            f"looks like success in `ls`. Check "
            f"`journalctl --user -u templedb-backup.service -n 50`; "
            f"`templedb storage backup gcs` runs it by hand"
        ]

    LOCAL_BACKUP_BUDGET_BYTES = 20 * 1024 * 1024 * 1024  # 20 GB

    @staticmethod
    def _local_backup_dir():
        """Where `storage backup gcs` writes its local copy.

        Derived from DB_PATH, not from $HOME: the backups directory is a
        *sibling of the database* it protects, and that is the actual
        relationship. Keying off the home directory instead meant this
        check read ~/.local/share/templedb/backups no matter which
        database was open, so against a test fixture it reported the
        live machine's 93 GB and made
        `test_doctor_entities_clean_on_populated` fail.

        A method rather than inline so tests retain a seam. Note that
        patching `Path.home` is not a safe way to isolate this: modules
        deriving DB_PATH from home cache it at import, so a global home
        patch live across an import leaks a tmpdir into everything
        imported afterwards -- that produced a failure in
        tests/agent/test_fleet.py reproducible only in a full-suite run.
        """
        from pathlib import Path
        from config import DB_PATH
        return Path(DB_PATH).parent / "backups"

    def _check_local_backups_within_budget(self):
        """Invariant: the local backup directory is not unbounded.

        `storage backup gcs` copies the DB to
        ~/.local/share/templedb/backups/ and uploads it. It unlinks that
        copy when creation fails and when the integrity check fails --
        but **not after a successful upload, and not when the upload
        fails**. So every daily run leaves ~350 MB behind permanently.

        Measured 2026-10-27: 153 files, 93.6 GB, oldest 2026-02-23. That
        is ~10% of the root filesystem spent on copies that already exist
        in the bucket. The 2026-10-25 failed run's 349 MB is in there
        too, which is the second leak -- an upload that dies leaves its
        local copy exactly like one that succeeds.

        `storage backup prune` already exists to fix this and is well
        built: --keep-last 5, --keep-days 30 as a union not an
        intersection, and dry-run unless --apply. Nothing invokes it.
        That is the actual defect; this check is how you find out.

        Reports total and count rather than naming files, because the
        remedy is one command and the file list is 153 lines long.
        """
        import os

        d = self._local_backup_dir()
        if not d.is_dir():
            return []

        total = 0
        count = 0
        try:
            for f in d.iterdir():
                if f.is_file():
                    try:
                        total += f.stat().st_size
                    except OSError:
                        continue
                    if f.suffix == ".sqlite":
                        count += 1
        except OSError:
            return []

        if total <= self.LOCAL_BACKUP_BUDGET_BYTES:
            return []

        free = ""
        try:
            st = os.statvfs(str(d))
            free_gb = st.f_bavail * st.f_frsize / 1e9
            free = f", {free_gb:.0f} GB free on the filesystem"
        except OSError:
            pass

        return [
            f"{d} holds {total / 1e9:.1f} GB across {count} .sqlite "
            f"backup(s) (budget "
            f"{self.LOCAL_BACKUP_BUDGET_BYTES / 1e9:.0f} GB){free}. "
            f"`storage backup gcs` does not remove its local copy after "
            f"a successful upload, so this grows by the database size "
            f"every day. Preview the fix with `templedb storage backup "
            f"prune` (dry-run by default) and apply with `--apply`"
        ]

    def _check_ingested_authorities_not_emptied(self):
        """Invariant: an authority that once had entities still has some,
        or its removal is on the record.

        On 2026-10-02 every `scip-typescript` entity vanished -- 12,428
        Symbols and 22,906 relations, present in the 05:04 backup and
        gone by the next morning's. Nothing noticed for 31 days. The
        existing counts could not notice: `entity_counts_match_source_
        tables` compares against source tables, and an authority with no
        source table (the scip adapter projects straight into the graph)
        has nothing to disagree with. `summary` showed only a stale
        "last ran" date, which looks the same as an adapter nobody has
        driven lately.

        The signal used here is observations_archive: a row there proves
        an entity under that authority existed at some point. So an
        authority present in the archive with zero live entities was
        emptied. That is generic -- it covers every adapter, not just
        scip -- and it needs no per-adapter expected count.

        A recorded deletion excuses it. If entity_deletions (migration
        124) carries rows for the authority, the removal went through
        the CLI and was deliberate, so retiring an adapter is not a
        permanent red. Only an unexplained disappearance is.
        """
        from db_utils import query_all

        try:
            archived = query_all(
                """SELECT source_authority AS auth, COUNT(*) AS n
                     FROM observations_archive
                    WHERE source_authority IS NOT NULL
                      AND source_authority <> ''
                    GROUP BY source_authority"""
            )
        except Exception as exc:
            return [f"cannot read observations_archive: {exc}"]

        if not archived:
            return []

        live = {
            r['auth']: r['n'] for r in query_all(
                """SELECT source_authority AS auth, COUNT(*) AS n
                     FROM entities GROUP BY source_authority"""
            )
        }

        # Absent table (migration 124 not yet applied) must not turn
        # this check into a false green OR a crash. Probed rather than
        # caught: letting the query raise emits a stray "no such table"
        # ERROR line on every doctor run, which reads like a fault.
        recorded = {}
        if query_all(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='entity_deletions'"
        ):
            recorded = {
                r['auth']: r['n'] for r in query_all(
                    """SELECT source_authority AS auth, COUNT(*) AS n
                         FROM entity_deletions GROUP BY source_authority"""
                )
            }

        issues = []
        for row in archived:
            auth = row['auth']
            if live.get(auth, 0):
                continue
            if recorded.get(auth, 0):
                continue
            issues.append(
                f"authority '{auth}' has 0 live entities but "
                f"{row['n']} archived observation(s) and no recorded "
                f"deletion — it was emptied out of band. Re-run its "
                f"adapter, or record the removal via "
                f"`templedb entity forget` so this reads as intentional."
            )
        return issues

    def _check_generated_file_matches_generator(self):
        """Invariant: a generated file must not diverge from its generator.

        The failure this exists for: two AST builds were promoted into the
        system_config checkout in August 2026, so configuration.nix carries
        `# Generated by TempleDB configuration compiler` -- and then 162
        lines were hand-added to it while config_nodes stood still. A
        derived file became the place declarations were made, which is why
        `config-ast generate` can no longer be run: doing so would delete
        the edits. Nothing detected that for two months.

        Compares structurally, not textually, via ast_signature(). The
        emitter normalises formatting (joining lambda headers, expanding
        dotted attrpaths), so a text diff would be permanently non-empty
        and therefore useless as a signal. The parser normalises the same
        way, so the two spellings collapse before comparison -- measured
        2026-10-08: parse(live) == parse(emit(parse(live))).

        Compares the SHARED render, not a host-merged one. configuration.nix
        and home.nix are the modules every host gets through mkHost; each
        host's own settings live in hosts/<name>.nix. So the shared tree is
        what these two files correspond to, and merging the local host's
        overlays in before comparing adds settings the file is not supposed
        to contain -- 52 extra lines for zMothership2, which made the check
        report drift that no edit could ever resolve.

        The check used to do exactly that while its own remedy said to
        import with `--replace`, which creates shared (host_id IS NULL)
        nodes. Comparison and remedy disagreed about what the file is. It
        only looked consistent in August 2026, when one host's overlays
        were inlined into configuration.nix and the shared and merged
        renders happened to coincide; un-inlining them exposed it.

        Skips rather than fails when tree-sitter is unavailable: absence of
        a parser is not evidence of drift, and `_import_nix_file` already
        treats it as an environment problem.
        """
        try:
            from nix_ast_parser import (parse_nix_file, parse_nix_string,
                                        ast_signature)
            from services.config_compiler import ConfigCompilerService
        except Exception:
            return []          # no parser -> no verdict

        from pathlib import Path

        live = (Path.home() / ".config" / "templedb" / "checkouts"
                / "system_config")
        if not live.is_dir():
            return []

        issues = []
        try:
            svc = ConfigCompilerService()
        except Exception as e:
            return [f"could not open the config compiler: {e}"]

        for scope, fname in (('system', 'configuration.nix'),
                             ('home', 'home.nix')):
            path = live / fname
            if not path.exists():
                continue
            try:
                # host_name=None: the shared render. See the docstring --
                # these two files are the shared modules, and merging the
                # local host's overlays in made the comparison unsatisfiable.
                generated = svc.generate_file(scope, host_name=None)
                on_disk = parse_nix_file(str(path))
                from_db = parse_nix_string(generated)
            except ValueError as e:
                # "No root for scope '<scope>'" means config_nodes holds
                # nothing for this scope, so there is no generator output
                # to compare against. That is the check being
                # inapplicable, not the file disagreeing — reporting it as
                # an issue made the invariant red on any database without
                # AST config (every test fixture, and any install that
                # never adopted config-ast), which is a false positive in
                # the one place this check is supposed to be precise.
                if 'no root for scope' in str(e).lower():
                    continue
                issues.append(f"{fname}: could not compare ({type(e).__name__}: {e})")
                continue
            except Exception as e:
                # The grammar can go missing at PARSE time, not just at
                # import: `nix_ast_parser` imports cleanly and then
                # raises FileNotFoundError("tree-sitter-nix grammar not
                # found") when actually asked to parse. The top-of-
                # function import guard only covers the import, so this
                # landed in the branch below and the check reported
                # "configuration.nix: could not compare" as a VIOLATION
                # of the invariant -- for both files, on every run.
                #
                # It is not a violation. The docstring's own rule is that
                # absence of a parser is not evidence of drift, and an
                # inability to measure is not a measurement. Printing an
                # install instruction in the drift column also crowds out
                # the real drift this check exists to surface.
                #
                # Skipped rather than reported, matching the import guard
                # and the no-root-for-scope branch above, with a log line
                # so the gap is findable rather than merely silent.
                if (isinstance(e, (FileNotFoundError, ImportError))
                        or 'grammar not found' in str(e).lower()):
                    logger.info(
                        "generated_file_matches_generator cannot verify "
                        "%s: %s. The invariant is unverified, not "
                        "satisfied.", fname, e)
                    continue
                issues.append(f"{fname}: could not compare ({type(e).__name__}: {e})")
                continue
            if on_disk is None or from_db is None:
                issues.append(f"{fname}: parse produced no tree; cannot compare")
                continue
            if ast_signature(on_disk) != ast_signature(from_db):
                issues.append(
                    f"{fname} has diverged from the shared config_nodes "
                    f"tree: the file on disk is not what `config-ast "
                    f"generate` would produce, so regenerating or "
                    f"`ast promote` would silently discard the difference. "
                    f"Inspect with `templedb ast diff <build> live`; adopt "
                    f"the file with `templedb config-ast import "
                    f"--replace-shared --scope {scope} {path}`."
                )
        return issues

    def _check_cli_help_is_populated(self):
        """Invariant: every CLI command exposes help to `admin schema`.

        `admin schema` exists for agent capability discovery, and on
        2026-10-08 it serialised help="" for 422 of 432 commands.
        argparse keeps the `help=` passed to add_parser() on the
        PARENT's _choices_actions and never on the subparser, so reading
        parser.description saw only the ten commands that also pass
        description=. Nothing noticed for as long as it lasted because
        --help renders those same strings correctly: the human channel
        worked while the agent channel described nothing.

        That asymmetry is the reason this deserves a slot. A missing
        help string is not visible from the interface most people use,
        so only an invariant closes the loop -- it fails the moment a
        command is added without help, or the extraction regresses.

        Scoped to commands, not parameters. 115 params also carry no
        help, but that is genuine absence rather than an extraction bug
        and cannot be fixed by code; failing on it would leave this
        check permanently red, which teaches people to ignore doctor.
        Tracked separately in docs/CLI_SURFACE.md.
        """
        try:
            from cli.core import cli as _cli
            from cli.commands.schema import _parser_to_schema, _flatten
        except Exception as e:
            return [f"could not import the CLI parser tree: {e}"]

        try:
            flat = _flatten(_parser_to_schema(_cli.parser, 'templedb'))
        except Exception as e:
            return [f"CLI schema build failed: {e}"]

        missing = [c['command'] for c in flat
                   if not (c.get('help') or '').strip()]
        if not missing:
            return []

        shown = ', '.join(missing[:5])
        more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ''
        return [
            f"{len(missing)} of {len(flat)} CLI command(s) expose no help to "
            f"`admin schema`: {shown}{more}. A subcommand needs either "
            f"add_parser(help=...) -- which the parent records -- or its own "
            f"description=. See docs/CLI_SURFACE.md."
        ]

    def _check_help_groups_cover_all_commands(self):
        """Invariant: every top-level command is placed in a help group.

        Sibling of cli_help_is_populated, guarding the other channel.
        That one asserts the help STRING exists for `admin schema`; this
        asserts a human reading `templedb --help` is told the command
        exists at all.

        Measured 2026-12-11, the hand-written epilog it replaced listed
        18 of 45 top-level groups. The 27 omissions were not obscure:
        `summary`, which CLAUDE.md calls the authoritative health view,
        and the entire entity-graph layer -- entity, ingest, doctor,
        provenance, reconcile, source, intent, report, claims, hygiene,
        tool. Every command in this very module was unreachable from
        top-level help.

        The reason it deserves a slot is the same asymmetry that earned
        cli_help_is_populated one, inverted. There, the human channel
        worked while the agent channel was empty. Here the agent channel
        is complete -- `admin schema` has always enumerated all 463 --
        while the human channel silently omitted 60% of the surface.
        Neither failure is visible from the other side, so each needs
        its own check.

        What this CANNOT catch, stated because the gap is the
        interesting part: the epilog is now generated and un-grouped
        commands fall into "Other", so a new command always renders
        somewhere. This check therefore no longer guards against
        INVISIBILITY, which is now structurally impossible. It guards
        against "Other" quietly becoming the largest group -- an
        un-triaged pile reads as "miscellaneous" to a user, which is
        only marginally better than absent. It fails on the first
        un-grouped command, while the fix is still one line.
        """
        try:
            from cli.core import cli as _cli
            from cli.core import COMMAND_GROUPS, _registered_top_level
        except Exception as e:
            return [f"could not import the CLI parser tree: {e}"]

        try:
            registered = _registered_top_level(_cli.parser)
        except Exception as e:
            return [f"could not read top-level commands: {e}"]

        if not registered:
            # ABSTAIN, do not report. cli.core.cli is a module-global
            # whose parser is empty until cli/__init__.py's
            # register_all() runs, which happens inside main() -- so it
            # is always populated when an operator runs doctor through
            # the CLI, and never populated when doctor is driven
            # in-process (tests, or any library caller).
            #
            # Reporting that as a violation would make
            # doctor_entities() non-zero for every in-process caller
            # while describing a CLI that was never built, which is the
            # generated_file_matches_generator mistake: an inability to
            # measure is not a measurement. Logged rather than silent so
            # a genuinely broken parser tree is still findable.
            #
            # cli_help_is_populated abstains here too, though
            # incidentally -- an empty tree yields an empty command list
            # and so nothing missing. This says it on purpose.
            logger.info(
                "help_groups_cover_all_commands cannot verify: no "
                "top-level commands are registered on cli.core.cli, so "
                "there is no parser tree to check. The invariant is "
                "unverified, not satisfied.")
            return []

        claimed = {n for names in COMMAND_GROUPS.values() for n in names}
        ungrouped = sorted(n for n in registered if n not in claimed)

        issues = []
        if ungrouped:
            shown = ', '.join(ungrouped[:8])
            more = (f" (+{len(ungrouped) - 8} more)"
                    if len(ungrouped) > 8 else '')
            issues.append(
                f"{len(ungrouped)} of {len(registered)} top-level "
                f"command(s) are not in any help group and render under "
                f"\"Other\": {shown}{more}. Add each to the right group in "
                f"COMMAND_GROUPS in src/cli/core.py — one line, and the "
                f"listing text itself comes from the command's own help=."
            )

        # A group naming a command that no longer registers is the other
        # direction of the same rot: harmless in the output (the
        # renderer intersects with what registered) but it means the
        # table is describing a CLI that no longer exists, and the next
        # person to read it is misled about what is there.
        stale = sorted(n for n in claimed if n not in registered)
        if stale:
            issues.append(
                f"COMMAND_GROUPS names {len(stale)} command(s) that no "
                f"longer register: {', '.join(stale[:8])}. Remove them from "
                f"src/cli/core.py — the renderer already skips them, so this "
                f"is invisible in `templedb --help` and will not self-correct."
            )

        return issues

    def _check_commit_hash_is_canonical(self):
        """Invariant: commit_hash holds native ids, git SHAs go in
        git_commit_hash.

        Replaces commit_hash_case_is_unambiguous, which guarded the
        symptom. Until migration 126 the column carried two namespaces
        at once -- sha256()[:16].upper() native ids from `vcs commit`,
        and raw 40-char lowercase git SHAs written straight through by
        git-history import -- while git_commit_hash, which exists for
        the latter, was NULL on all 1,109 rows.

        The old check asserted only that the two never collided
        case-insensitively, so that COLLATE NOCASE lookups stayed
        unambiguous. That made the collision survivable rather than
        impossible, and cost an invariant slot to say so. Asserting the
        format instead makes the mixed state unrepresentable, which is
        the thing actually worth a slot: it fails the moment an importer
        starts writing SHAs into the wrong column again, which is how
        this arose and would be the only way it returns.
        """
        from db_utils import query_all

        issues = []

        rows = query_all(
            """SELECT p.slug AS slug, COUNT(*) AS n,
                      MIN(c.commit_hash) AS sample
                 FROM vcs_commits c
                 JOIN projects p ON p.id = c.project_id
                WHERE c.commit_hash <> upper(c.commit_hash)
                   OR length(c.commit_hash) = 40
                GROUP BY p.slug"""
        )
        for r in rows:
            issues.append(
                f"{r['slug']}: {r['n']} commit_hash value(s) are not "
                f"canonical native ids (e.g. {r['sample'][:20]}) — a "
                f"40-char or lowercase value is a git SHA and belongs in "
                f"git_commit_hash. See migration 126."
            )

        rows = query_all(
            """SELECT p.slug AS slug, COUNT(*) AS n
                 FROM vcs_commits c
                 JOIN projects p ON p.id = c.project_id
                WHERE c.git_commit_hash IS NOT NULL
                  AND (length(c.git_commit_hash) <> 40
                       OR c.git_commit_hash <> lower(c.git_commit_hash))
                GROUP BY p.slug"""
        )
        for r in rows:
            issues.append(
                f"{r['slug']}: {r['n']} git_commit_hash value(s) are not "
                f"40-char lowercase — that column holds git SHAs exactly "
                f"as git emits them."
            )

        return issues

    def _check_checkout_files_are_mode_locked(self):
        """Invariant: files in a read-only checkout are not writable.

        CLAUDE.md and `lock_checkout()` both say canonical checkouts are
        read-only, and `checkout_matches_db` reports when one diverges
        from the DB. But nothing enforced the mode, so the divergence had
        no preventer -- only a detector. Observed 2026-10-06:
        bza/frontend/package-lock.json sat at mode 644 inside a tree
        documented as read-only, and `checkout_matches_db` had been red
        on bza for days.

        A detector without a preventer produces recurring red that
        nobody can act on, which is how an invariant becomes noise. This
        check closes the loop: if the mode is wrong, the write that
        caused the divergence was possible.

        Scoped deliberately, in two ways. Only the canonical checkouts
        root -- edit workspaces under edit-workspaces/ are writable by
        design, and a project checked out elsewhere with --writable is a
        deliberate choice. And only files tracked in project_files: an
        untracked scratch file being writable cannot cause the
        divergence this exists to prevent, so flagging it would be the
        noise the check is meant to avoid. Walking the trees instead
        reported 11 checkouts red on first run, mostly .git internals
        and node_modules.
        """
        import stat
        from pathlib import Path
        from db_utils import query_all

        # Keyed off the registry rather than the path: `kind` is the
        # authoritative role (canonical | edit | scratch), so an edit
        # tree that happens to sit under checkouts/ is not flagged, and
        # a canonical tree relocated elsewhere still is.
        canonical = query_all(
            """SELECT p.slug AS slug, c.checkout_path AS path
                 FROM checkouts c
                 JOIN projects p ON p.id = c.project_id
                WHERE c.kind = 'canonical'"""
        )
        if not canonical:
            return []
        roots = {row['slug']: Path(row['path']) for row in canonical}

        tracked = query_all(
            """SELECT p.slug AS slug, pf.file_path AS path
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                WHERE pf.status = 'active'"""
        )
        by_slug = {}
        for row in tracked:
            if row['slug'] in roots:
                by_slug.setdefault(row['slug'], []).append(row['path'])

        issues = []
        for slug, paths in sorted(by_slug.items()):
            base = roots[slug]
            if not base.is_dir():
                continue
            writable = []
            for rel in paths:
                fp = base / rel
                try:
                    if fp.is_symlink() or not fp.is_file():
                        continue
                    mode = fp.stat().st_mode
                except OSError:
                    continue
                if mode & stat.S_IWUSR:
                    writable.append(rel)
            if writable:
                shown = ', '.join(sorted(writable)[:3])
                more = (f" (+{len(writable) - 3} more)"
                        if len(writable) > 3 else "")
                issues.append(
                    f"{slug}: {len(writable)} DB-tracked file(s) in the "
                    f"read-only checkout are owner-writable — {shown}"
                    f"{more}. Nothing prevents a write that would make "
                    f"checkout_matches_db diverge; re-lock with "
                    f"`templedb admin lock-checkouts {slug}`."
                )
        return issues

    def _check_crsqlite_extension_loads(self):
        """Invariant: the cr-sqlite extension actually loads.

        It is supplied by home-manager's `programs.templedb.extraPackages`,
        so a generation that drops the package leaves every path
        `sync_engine._find_crsqlite()` probes dangling. Loading is
        deliberately non-fatal -- a fresh install with no extension must
        still work for reads and non-sync writes -- so the condition is
        silent until something writes to a `sync_*` table and a CRDT
        trigger fails with `no such function: crsql_internal_sync_bit`,
        an internal symbol that names neither the cause nor the fix.

        That cost ten days of hourly `ingest git` failures in 2026-09:
        234 runs, 2026-09-06 through 2026-09-24, all the same line. The
        swallow was fixed afterwards -- db_utils records
        CRSQLITE_LOAD_ERROR and warns once per process -- but a warning
        on stderr scrolls past, and the only durable trace was the
        cumulative error count in `summary`, which does not distinguish a
        live outage from one that closed weeks ago. Hence a check.

        Opens its own connection rather than trusting the module global:
        CRSQLITE_LOAD_ERROR is only populated once something has gone
        through apply_standard_pragmas with loading enabled, and reading
        it unprimed would report OK for a broken extension -- the exact
        false green this check exists to prevent.
        """
        import sqlite3
        from config import DB_PATH

        try:
            from db_utils import apply_standard_pragmas
            import db_utils
        except Exception as exc:
            return [f"cannot import db_utils to test extension load: {exc}"]

        conn = None
        try:
            conn = sqlite3.connect(DB_PATH, timeout=10.0)
            apply_standard_pragmas(conn)
            err = getattr(db_utils, 'CRSQLITE_LOAD_ERROR', None)

            if not err:
                # Prove the symbol the CRDT triggers call is really
                # resolvable. A load that "succeeded" against the wrong
                # library would otherwise pass.
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM pragma_function_list "
                        "WHERE name = 'crsql_internal_sync_bit'"
                    ).fetchone()
                    if row and not row[0]:
                        err = ("extension loaded but "
                               "crsql_internal_sync_bit is not registered")
                except sqlite3.Error:
                    # pragma_function_list is unavailable on old SQLite.
                    # Absence of the probe is not evidence of a fault.
                    pass
        except Exception as exc:
            return [f"could not test cr-sqlite load: {exc}"]
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        if not err:
            return []

        try:
            from sync_engine import CRSQLITE_PATH
            tried = CRSQLITE_PATH
        except Exception:
            tried = "<unresolved>"

        return [
            f"cr-sqlite did not load ({err}). Reads and non-sync writes "
            f"still work, but every write to a sync_* table will fail with "
            f"'no such function: crsql_internal_sync_bit'. Resolved path: "
            f"{tried}. Check for crsqlite.so in the home-manager profile "
            f"lib/ and re-add programs.templedb.extraPackages if it is gone; "
            f"TEMPLEDB_CRSQLITE_PATH overrides the search"
        ]

    # `_wal_holders` lived here: an open-file-handle sweep that ranked
    # holders by start time and called the oldest "the likely pin". It was
    # the only caller's only source and it was wrong -- read-mark
    # ownership is not correlated with start order -- so it was removed
    # rather than kept as a fallback, which would have meant the check
    # could still emit the wrong pid. `db_utils.wal_pin_holders` measures
    # it instead.

    # Tuning for _check_no_new_unmaintained_columns. Module-level because
    # migrations/123's seed was generated with these exact values -- change
    # one and the baseline stops describing the same set.
    UNMAINTAINED_MIN_ROWS = 500
    # `__crsql_` is mid-name (sync_entities__crsql_clock), so it must not be
    # anchored; the FTS shadow suffixes must be.
    UNMAINTAINED_SKIP_TABLE = (
        r'(__crsql_|_(data|idx|content|docsize|config|segdir|segments|stat)$)')
    # Large payload columns. COUNT(DISTINCT content_text) over content_blobs
    # is a multi-GB scan to answer a question that cannot be interesting:
    # a blob column is content, not state a reader draws conclusions from.
    UNMAINTAINED_SKIP_COLUMN = {
        'content_text', 'content_blob', 'sample_issues_json',
        'metadata_json', 'diff_text',
    }

    def _check_deployed_build_matches_db(self):
        """Invariant: the installed package runs the code the DB holds.

        The failure this exists for is not a crash. On 2026-10-04
        src/cli/commands/checkout.py was 874 lines in the DB and 766 in
        ~/.nix-profile, so the entire Phase 4 edit-tree prune was
        committed, published, and inert. `project checkout-cleanup`
        printed neither of its two verdict branches -- it skipped the
        stage in silence, because the deployed binary had no such code.
        The command did not fail. It succeeded at doing nothing, which is
        indistinguishable from "there was nothing to do".

        Why an invariant and not a startup banner: hashing a few hundred
        files cannot go on a path that runs before argument parsing, which
        is the same reason resolve_dev_checkout() settles for an
        existence-only check. doctor already runs on a timer and feeds
        `templedb summary`, so the fact lands where someone is looking at
        zero per-invocation cost.

        Deliberately reads the INSTALLED package, not the running one:
        under TEMPLEDB_DEV_MODE the running code is a checkout, and
        "is the checkout current" is a different question that
        _dev_mode_staleness_banner already answers. Resolving
        ~/.nix-profile/bin/templedb reaches the package even when this
        code is executing from somewhere else entirely.

        Silent when the profile is absent (not a nix install, or a
        source checkout): nothing to compare, so nothing to report.
        """
        import hashlib
        from pathlib import Path
        from db_utils import query_all

        launcher = Path.home() / ".nix-profile" / "bin" / "templedb"
        if not launcher.exists():
            return []
        try:
            root = launcher.resolve().parent.parent
        except OSError:
            return []
        site = next(iter(sorted(root.glob("lib/python3.*/site-packages"))), None)
        if site is None or not (site / "cli").is_dir():
            return []

        rows = query_all(
            """SELECT pf.file_path, fc.content_hash
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                 JOIN file_contents fc
                      ON fc.file_id = pf.id AND fc.is_current = 1
                WHERE p.slug = 'templedb'
                  AND pf.status = 'active'
                  AND pf.file_path LIKE 'src/%'
                  AND pf.file_path LIKE '%.py'""")

        behind = []
        for r in rows:
            # The nix install flattens src/ into site-packages, so
            # 'src/cli/commands/x.py' lives at '<site>/cli/commands/x.py'.
            rel = r['file_path'][4:]
            disk = site / rel
            if not disk.exists():
                # Absent entirely: a module that landed after this build.
                behind.append((r['file_path'], 'missing'))
                continue
            try:
                h = hashlib.sha256(disk.read_bytes()).hexdigest()
            except OSError:
                continue
            if h != r['content_hash']:
                behind.append((r['file_path'], 'differs'))

        if not behind:
            return []

        missing = [f for f, why in behind if why == 'missing']
        differs = [f for f, why in behind if why == 'differs']
        detail = []
        if differs:
            detail.append(f"{len(differs)} file(s) differ "
                          f"(e.g. {differs[0]})")
        if missing:
            detail.append(f"{len(missing)} absent from the build "
                          f"(e.g. {missing[0]})")
        return [
            f"installed package {site.parent.parent.parent.name} is behind "
            f"the DB: {'; '.join(detail)} — committed code is not what runs. "
            f"Run `templedb reload` (publish + relock + rebuild + migrate)"
        ]

    # ── The three staleness layers ───────────────────────────────────────
    #
    # A committed fix has to cross three gaps before a person is running
    # it, and each one fails silently and differently:
    #
    #   1. DB -> installed package        deployed_build_matches_db
    #   2. installed package -> profile   profile_matches_system_closure
    #   3. profile -> running process     long_lived_processes_match_
    #                                       installed_build
    #
    # Layer 1 was already checked. Layers 2 and 3 were both hit on
    # 2026-12-09 within an hour of each other, which is what prompted
    # them.
    #
    # There is a fourth gap that is deliberately NOT a check: a unit
    # whose ExecStart is a profile path (`%h/.nix-profile/bin/templedb`)
    # has identical text before and after its package is rebuilt, so
    # home-manager finds nothing to restart. That is a chosen tradeoff,
    # not drift — a store path there would churn the unit on every bump
    # and restart daemons mid-run — so an invariant asserting against it
    # would be red forever by design. Layer 3 catches its consequence,
    # which is the part that can actually be acted on.

    @staticmethod
    def _this_db_manages_templedb():
        """Whether this database is the one managing the host it runs on.

        Both staleness checks below read the live machine — symlinks,
        /proc, systemctl — rather than tables, and that is the point:
        the drift they look for exists nowhere in the DB. But doctor is
        run against whatever database it is pointed at, and a run
        against an unrelated one has no business asserting anything
        about this host's deployed build.

        Without this gate they also leak host state into
        test_doctor_entities_clean_on_populated, which builds a
        synthetic DB and asserts doctor exits 0. It caught exactly that
        on the first full run: three genuinely-stale daemons on the
        development machine failed a test about a fixture. Every other
        host-touching check is incidentally immune because it is driven
        by table rows that a synthetic DB does not have —
        deployed_build_matches_db reads ~/.nix-profile but only for
        files it found under project 'templedb'. This makes the same
        precondition explicit instead of emergent.
        """
        from db_utils import query_one
        try:
            return query_one(
                "SELECT 1 AS ok FROM projects WHERE slug = 'templedb'"
            ) is not None
        except Exception:
            return False

    def _check_profile_matches_system_closure(self):
        """Invariant: ~/.nix-profile serves the build the live system wants.

        A `nixos-rebuild switch` does two things, and only the first is
        reflected in the generation number. It sets
        /nix/var/nix/profiles/system, and it runs the per-user activation
        that installs `home.packages` into ~/.nix-profile. This host sets
        `home-manager.useUserPackages = false`, so that second step is
        the ONLY thing that puts templedb on anyone's PATH — there is no
        /etc/profiles/per-user to fall back on.

        Observed 2026-12-09: generation 412 landed at 08:26 with the new
        templedb in its closure, `nixos-activation.service` ran at 07:24,
        08:15 and 09:26 but *not* at 08:26, and ~/.nix-profile stayed on
        08:15's package for an hour. `templedb nixos system-switch`
        printed "✅ Switch successful! NixOS generation: 412" throughout.
        Every unit here invokes ~/.nix-profile/bin/templedb, so every
        templedb service was running superseded code after a switch that
        reported success.

        Not redundant with deployed_build_matches_db even though both
        would have gone red. That one compares file hashes and concludes
        "committed code is not what runs", whose remedy is
        `templedb reload` — publish, relock, rebuild. Here the build
        already exists and is already in the system closure; re-running
        the identical switch finishes the activation and does not even
        create a new generation. Sending someone through a full rebuild
        to fix a missing symlink is the kind of wrong-but-plausible
        advice that teaches people to ignore doctor.

        Abstains rather than guessing when it cannot measure: no
        ~/.nix-profile (source checkout, non-nix install), no
        /run/current-system (not NixOS), nix-store unavailable, or a
        system closure that contains no templedb at all. The last is the
        interesting one — templedb is installed per-user here, so a
        closure with none means this check has nothing to say about this
        machine rather than that something is wrong.
        """
        import re
        import subprocess
        from pathlib import Path

        if not self._this_db_manages_templedb():
            return []
        launcher = Path.home() / ".nix-profile" / "bin" / "templedb"
        current_system = Path("/run/current-system")
        if not launcher.exists() or not current_system.exists():
            return []
        try:
            # <store>/<hash>-templedb-<ver>/bin/templedb -> the package dir
            profile_pkg = launcher.resolve().parent.parent.name
        except OSError:
            return []

        try:
            out = subprocess.run(["nix-store", "-qR", str(current_system)],
                                 capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return []
        if out.returncode != 0:
            return []

        # `-templedb-<digit>` and anchored, so templedb-backup-service and
        # friends do not match. A closure legitimately holds more than one
        # when an input is shared, hence a list rather than a single value.
        pat = re.compile(r"-templedb-[0-9][0-9.]*$")
        wanted = [line.rsplit("/", 1)[-1]
                  for line in out.stdout.splitlines() if pat.search(line)]
        if not wanted:
            return []
        if profile_pkg in wanted:
            return []

        # Phrased as divergence, not "behind". A separate `home-manager
        # switch` can put the profile AHEAD of the system closure, and the
        # remedy is the same either way because the system config is
        # authoritative for home.packages on this host.
        return [
            f"~/.nix-profile serves {profile_pkg} but the current system "
            f"closure wants {wanted[0]}"
            + (f" (+{len(wanted) - 1} other)" if len(wanted) > 1 else "")
            + " — the switch set the system profile without completing "
              "user activation, so every unit using "
              "~/.nix-profile/bin/templedb runs superseded code. Re-run "
              "`templedb nixos system-switch system_config --yes`; it "
              "finishes activation and will not create a new generation"
        ]

    def _check_long_lived_processes_match_installed_build(self, proc_root="/proc"):
        """Invariant: no long-lived daemon is executing a superseded build.

        A process holds the store path it was exec'd with for its whole
        life. Nothing about a switch reaches inside one, so a daemon
        started before a rebuild keeps serving the old code until someone
        restarts it — and because the unit file, the profile and the DB
        can all be perfectly current, every other staleness check is
        green while this is wrong.

        Both halves of that were observed on 2026-12-09. templedb-gui
        answered 404 on a route that existed in the DB, in the installed
        package and in git, because the service predated the switch; its
        ExecStart is a profile path so home-manager saw no unit change to
        restart. And `ai agent serve` backends kept an older tool list,
        so an agent could not call a tool the installed server was
        advertising.

        Three exclusions, each of which would otherwise make this a
        check nobody can act on:

        - **oneshots.** templedb-agent-tick was mid-run on an old build
          when this was written. Its staleness self-heals at the next
          firing, and the only "remedy" a restart offers is killing an
          autonomous task partway. Reported as a problem it would be
          actively harmful advice.
        - **transient CLI invocations.** Any `templedb <cmd>` a person or
          script ran minutes ago is on whatever build was current then
          and is about to exit. Only daemons (a unit's MainPID with
          Type != oneshot) and `ai agent serve` — long-lived by design,
          and the one the user actually reported — are judged.
        - **dev mode.** TEMPLEDB_DEV_MODE=1 processes deliberately run a
          checkout rather than the package; "is the checkout current" is
          a different question, answered by the staleness banner in
          _devmode.py.

        Groups by (what to restart, store path) so eight processes across
        two old builds read as the two or three actions they actually
        are.

        `proc_root` is a seam for the tests, which is worth one parameter
        of test-only surface: the three exclusions above are the whole
        substance of this check, and a test that cannot stage a fake
        oneshot cannot show the harmful advice stays unsaid. The doctor
        runner calls it with no arguments.
        """
        import re
        import subprocess
        from pathlib import Path
        from db_utils import pid_cmdline

        if not self._this_db_manages_templedb():
            return []
        launcher = Path.home() / ".nix-profile" / "bin" / "templedb"
        if not launcher.exists():
            return []
        try:
            installed = launcher.resolve().parent.parent.name
        except OSError:
            return []

        pat = re.compile(r"/nix/store/[a-z0-9]{32}-templedb-[0-9][0-9.]*")
        proc = Path(proc_root)
        if not proc.is_dir():
            return []

        candidates = []
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                # Another user's process, or it exited mid-scan. Either
                # way not ours to judge.
                continue
            cmdline = raw.replace(b"\0", b" ").decode(errors="replace")
            m = pat.search(cmdline)
            if not m:
                continue
            pkg = m.group(0).rsplit("/", 1)[-1]
            if pkg == installed:
                continue
            try:
                env = (entry / "environ").read_bytes().decode(errors="replace")
            except OSError:
                env = ""
            if "TEMPLEDB_DEV_MODE=1" in env:
                continue
            candidates.append((entry.name, pkg, cmdline))

        if not candidates:
            return []

        # Resolve each candidate's unit once. A unit's Type and MainPID
        # together answer "is this a daemon whose staleness persists".
        unit_info = {}

        def _unit_of(pid):
            try:
                cgroup = (proc / pid / "cgroup").read_text()
            except OSError:
                return None
            found = re.findall(r"[A-Za-z0-9@_.\\-]+\.(?:service|scope)", cgroup)
            return found[-1] if found else None

        def _show(unit):
            if unit in unit_info:
                return unit_info[unit]
            info = {}
            try:
                r = subprocess.run(
                    ["systemctl", "--user", "show", unit,
                     "-p", "Type", "-p", "MainPID", "-p", "ActiveState"],
                    capture_output=True, text=True, timeout=10)
                for line in r.stdout.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        info[k] = v.strip()
            except (OSError, subprocess.SubprocessError):
                pass
            unit_info[unit] = info
            return info

        actionable = {}
        for pid, pkg, cmdline in candidates:
            unit = _unit_of(pid)
            if unit and unit.endswith(".service"):
                info = _show(unit)
                if not info:
                    continue
                if info.get("Type") == "oneshot":
                    continue          # self-heals next firing
                if info.get("MainPID") != pid:
                    continue          # a worker, not the daemon itself
                key = (f"systemctl --user restart {unit}", pkg)
            elif "ai agent serve" in cmdline:
                # Started by Emacs, outside any service. Restarting it
                # from here would kill the session driving this very
                # check, so the remedy is the user-facing one.
                key = ("reopen the agent buffer (its `ai agent serve` "
                       "backend predates the build)", pkg)
            else:
                continue              # transient CLI invocation
            actionable.setdefault(key, []).append(pid)

        issues = []
        for (remedy, pkg), pids in sorted(actionable.items()):
            role = pid_cmdline(pids[0])
            count = f" x{len(pids)}" if len(pids) > 1 else ""
            issues.append(
                f"`{role}`{count} is running {pkg} but {installed} is "
                f"installed — a process keeps the build it was exec'd "
                f"with, so this one serves superseded code however "
                f"current the DB, package and unit file are. Fix: {remedy}"
            )
        return issues

    def _check_no_new_unmaintained_columns(self):
        """Invariant: no column has started holding no information.

        The pattern, named in the "Wider point" of reports/2026-09-27-2103-
        checkout-role-and-session-scoped-resolution-design.html:
        `checkouts.is_active` was a boolean nothing ever cleared, so it
        decayed into a constant while still looking like state --
        `WHERE is_active = 1` matched all 61 rows while appearing to
        filter, and five readers each layered a different heuristic on
        top. That report found three instances by hand. Measuring every
        column on 2026-10-02 found 47.

        Reports REGRESSIONS, not the backlog. The 47 known cases are
        seeded into unmaintained_columns_baseline by migration 123 and
        stay quiet; only a column absent from that table fires. Without
        the baseline this invariant would be 47 issues red on day one, which
        trains people to skip the whole surface -- the same way
        checkout_matches_db's false /tmp/tdb-land entry did.

        Two shapes, differing in how they mislead:

          all_null  reader gets None and falls back to a hardcoded
                    default. vcs_sessions.reap_policy and
                    expected_lifetime_seconds are ALL NULL across 953
                    rows, yet session gc prints "lifetime 86400s,
                    policy=orphan_stages" for every one -- from code, not
                    from the column.
          constant  worse, because the value is plausible.
                    vcs_commits.lines_removed is 0 on all 1039 rows, so
                    anything rendering a diffstat is confidently wrong
                    and nothing about the read looks broken.

        Deliberately ignores a third shape: "sparse" -- one distinct value
        plus many NULLs. COUNT(DISTINCT) ignores NULLs, so
        edit_intents.cancelled_at (1 of 780 set) and vcs_sessions.host
        (952 of 953) are indistinguishable from constants by that measure,
        and both are correct. Counting non-nulls separately is what keeps
        them out, and is why this invariant can be precise enough to act on.

        Shape is compared too, not just the name: a baselined all_null
        column that someone starts writing a single constant value into
        has changed into a different hazard and should resurface.

        Known limitation: a baseline row whose column later starts varying
        is not reported as stale, so it lingers and would suppress a
        future regression on that one column. Pruning those is a manual
        pass against the table.
        """
        import re
        from db_utils import query_all, query_one

        LIMIT = 40

        # Degrade rather than fail on a DB predating migration 123 -- the
        # same contract resolve() keeps for pre-113 databases, since a
        # an invariant that errors is worse than one that abstains.
        # Ask sqlite_master rather than catching the failure: db_utils logs
        # at ERROR before re-raising, so letting it throw would print
        # "no such table" on a healthy pre-123 database and report OK in
        # the same breath -- an invariant whose own output contradicts itself.
        if not query_one(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name = 'unmaintained_columns_baseline'"):
            logger.debug(
                "unmaintained_columns_baseline missing; skipping invariant "
                "(apply migration 123)")
            return []
        baseline_rows = query_all(
            "SELECT table_name, column_name, shape "
            "FROM unmaintained_columns_baseline")
        baseline = {(r['table_name'], r['column_name']): r['shape']
                    for r in baseline_rows}

        skip_table = re.compile(self.UNMAINTAINED_SKIP_TABLE)
        issues = []

        tables = query_all(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")

        for trow in tables:
            t = trow['name']
            if skip_table.search(t):
                continue
            try:
                n = query_one('SELECT COUNT(*) AS n FROM "%s"' % t)['n']
            except Exception:
                continue
            if n < self.UNMAINTAINED_MIN_ROWS:
                continue

            try:
                cols = query_all('PRAGMA table_info("%s")' % t)
            except Exception:
                continue
            names = [c['name'] for c in cols
                     if not c['pk']
                     and 'BLOB' not in (c['type'] or '').upper()
                     and c['name'] not in self.UNMAINTAINED_SKIP_COLUMN]
            if not names:
                continue

            # One scan per table rather than one per column: this invariant
            # walks every table in the DB, and per-column scans turned a
            # 0.9s pass into minutes on the larger ones.
            # Explicit aliases rather than relying on the generated names
            # of bare COUNT() expressions: query_one returns a dict, so two
            # expressions that stringified the same would silently collide
            # into one key and shift every later column's reading by one.
            sel = ', '.join(
                'COUNT(DISTINCT "%s") AS d%d, COUNT("%s") AS n%d' % (c, i, c, i)
                for i, c in enumerate(names))
            try:
                row = query_one('SELECT %s FROM "%s"' % (sel, t))
            except Exception:
                continue
            if not row:
                continue

            # Single-event tables abstain. An append-only audit table
            # whose rows all arrived in one write has every column
            # constant by construction -- not because nothing maintains
            # them, but because one event cannot demonstrate variation
            # either way. entity_deletions did exactly this on
            # 2026-10-06: a single bulk removal of 8,133 rows made
            # entity_kind, source_authority, deleted_via, reason and
            # deleted_at all read as 'constant' the moment the table
            # was first used.
            #
            # Detected via a `*_at` column with one distinct value
            # across every row, which is what "written in one event"
            # looks like. Self-clearing: a second write at a different
            # timestamp makes it vary and the table is judged normally
            # from then on. This is the same call migration 123 makes
            # for the 'sparse' shape -- precision over coverage, since
            # an invariant that cries wolf on correct tables is how it
            # becomes noise nobody reads.
            single_event = False
            for i, col in enumerate(names):
                if not col.endswith('_at'):
                    continue
                if row['d%d' % i] == 1 and row['n%d' % i] == n:
                    single_event = True
                    break
            if single_event:
                logger.debug(
                    "%s: all %d row(s) share one timestamp; abstaining "
                    "until a second write event", t, n)
                continue

            for i, col in enumerate(names):
                ndistinct, nonnull = row['d%d' % i], row['n%d' % i]
                if ndistinct == 0:
                    shape = 'all_null'
                elif ndistinct == 1 and nonnull == n:
                    shape = 'constant'
                else:
                    continue

                known = baseline.get((t, col))
                if known == shape:
                    continue
                if len(issues) >= LIMIT:
                    return issues + [
                        f"... output capped at {LIMIT}; rerun after "
                        f"resolving these"]

                if known is None:
                    detail = (
                        f"{t}.{col} holds no information across {n} rows "
                        f"({'every row NULL' if shape == 'all_null' else 'every row the same value'}) "
                        f"and is not in unmaintained_columns_baseline. "
                        f"Either populate it or drop it -- a column nothing "
                        f"maintains is worse than a missing one, because a "
                        f"missing column cannot be trusted by mistake. To "
                        f"accept it deliberately, add a baseline row in a "
                        f"migration with the reason.")
                else:
                    detail = (
                        f"{t}.{col} changed shape: baselined as '{known}', "
                        f"now '{shape}' across {n} rows. Something started "
                        f"writing it without making it vary, which is a "
                        f"different hazard than the one accepted -- a "
                        f"plausible constant is trusted more readily than a "
                        f"NULL. Re-triage, then update the baseline row.")
                issues.append(detail)

        return issues

    # Relative path literals in nix: ./foo, ../bar/baz.nix. Deliberately
    # only the relative forms — they are project-relative by definition,
    # which is what makes them checkable. An absolute /nix/store path or
    # an angle path <nixpkgs> refers to something outside the project and
    # is none of this check's business.
    _NIX_REL_PATH = re.compile(r'(?<![\w"\'/])(\.\.?/[A-Za-z0-9._+\-/]+)')
    # Indented strings hold shell, and shell is full of ./paths that are
    # not nix path literals: `cp ./server.js $out/` in an installPhase,
    # `if [ -f ./public_key.gpg ]` in an activation script. Both appear in
    # this database and both were false positives until this was added.
    # Whether those files ought to be tracked is a real question, but it
    # is a question about build inputs, not about nix imports, and a
    # check should test what it says it tests.
    #
    # Comments and strings are matched in ONE left-to-right pass, because
    # each can contain what looks like the start of another: a shell
    # comment inside an indented string may hold an apostrophe or a quote,
    # and `#` inside a string is not a comment. Inside an indented string,
    # ''' and ''$ and ''\\ are escapes rather than terminators. Treating
    # ''${ as a terminator inverted string and code for the rest of the
    # file, which both invented references and hid real ones.
    _NIX_OPAQUE = re.compile(
        r"""#[^\n]*"""
        r"""|/\*.*?\*/"""
        r"""|''(?:'''|''\$|''\\.|(?!'').)*''"""
        r"""|"(?:[^"\\]|\\.)*\"""",
        re.DOTALL)
    _NIX_UNTRACKED_BY_DESIGN = frozenset({
        'result', 'node_modules', '.direnv', 'dist', 'build', 'target',
        '__pycache__', '.venv', 'venv',
    })

    @classmethod
    def _nix_relative_references(cls, source):
        """Relative path literals in SOURCE, comments and strings removed.

        Strings are stripped because `"./foo"` is a string in nix, not a
        path, and nothing imports it. That also removes the common false
        positive `modulesPath + "/profiles/qemu-guest.nix"`, where the
        path half is a string and the real reference is a variable.
        """
        stripped = cls._NIX_OPAQUE.sub(' "" ', source)
        refs = set()
        for raw in cls._NIX_REL_PATH.findall(stripped):
            if '${' in raw:
                continue        # interpolated — not statically resolvable
            ref = raw.rstrip('/')
            base = posixpath.basename(ref)
            # Build artefacts are never tracked, by design — `result` is a
            # nix out-link, node_modules belongs to npm. Reporting them
            # would bury the real finding in noise every run, and a check
            # people learn to skim is a check that is not running.
            if base in cls._NIX_UNTRACKED_BY_DESIGN or base.startswith('result-'):
                continue
            refs.add(ref)
        return refs

    def _check_nix_path_references_are_tracked(self):
        """Invariant: a tracked .nix file's ./relative references are tracked too.

        A project whose own files reference paths it does not contain is
        an incomplete import, and it is silent: nothing fails until
        someone tries to evaluate it, which may be months later and on a
        day when the machine is already down.

        That is not hypothetical. `nixos_anywhere_vultr_woofs/flake.nix`
        declared `modules = [ ./configuration.nix ]` for most of a year
        while the project tracked no configuration.nix at all — the real
        one lived only in an unregistered GitHub repo. On 2026-11-11 that
        led to the config being reconstructed from the running host
        instead of read, and woofspetsalon.com spent ~40 minutes in
        emergency mode because the reconstruction could not know about an
        import it had never seen. This check states the thing that was
        true and unsaid the whole time: the import was incomplete.

        Directory references count as satisfied when any tracked file
        sits under them, which is how `websiteDir = ./website` resolves.
        """
        from db_utils import query_all

        rows = query_all("""
            SELECT p.slug AS slug, pf.file_path AS path, cb.content_text AS body
              FROM project_files pf
              JOIN projects p         ON p.id = pf.project_id
              JOIN file_contents fc   ON fc.file_id = pf.id AND fc.is_current = 1
              JOIN content_blobs cb   ON cb.hash_sha256 = fc.content_hash
             WHERE pf.status = 'active'
               AND pf.file_path LIKE '%.nix'
               AND cb.content_text IS NOT NULL
        """) or []
        if not rows:
            return []

        tracked = {}
        for r in query_all("""
            SELECT p.slug AS slug, pf.file_path AS path
              FROM project_files pf
              JOIN projects p ON p.id = pf.project_id
             WHERE pf.status = 'active'
        """) or []:
            tracked.setdefault(r['slug'], set()).add(r['path'])

        issues = []
        for row in rows:
            slug, path = row['slug'], row['path']
            paths = tracked.get(slug, set())
            base = posixpath.dirname(path)
            for ref in sorted(self._nix_relative_references(row['body'])):
                target = posixpath.normpath(posixpath.join(base, ref))
                if target in ('.', ''):
                    continue                       # `src = ./.` — the project itself
                if target.startswith('..'):
                    issues.append(
                        f"{slug}/{path}: references {ref}, which escapes the "
                        f"project root — unresolvable in any checkout")
                    continue
                if target in paths:
                    continue
                if any(p.startswith(target + '/') for p in paths):
                    continue                       # directory reference
                issues.append(
                    f"{slug}/{path}: references {ref} but {target} is not "
                    f"tracked — the import is incomplete")
        return issues

    def _check_exec_targets_are_executable(self):
        """Invariant: systemd ExecStart targets TempleDB writes can run.

        TempleDB stores no POSIX mode anywhere — `project_files` has no
        mode column and neither does `file_contents` — so every script
        it materializes lands 0644 regardless of how it arrived. A unit
        pointed at one dies with 203/EXEC at exec time, which reaches no
        health surface at all: the unit never runs, so it logs nothing,
        and `systemctl --failed` shows it only if Restart= is unset.

        Two outages traced to exactly this: `templedb-mcp.service` (the
        2026-09-24 recap blamed the documented path, which was also
        wrong, but the file it eventually pointed at was 0644 too) and
        `poincare-sync.service`, found on 2026-09-25 after 41 minutes of
        203/EXEC.

        Scoped to TempleDB-managed roots on purpose. Nix-store targets
        get their mode from the build and are not ours to police.
        """
        import os
        from pathlib import Path
        from services.systemd_health import SCOPES, exec_targets

        home = Path.home()
        roots = [
            home / '.local' / 'share' / 'templedb' / 'fhs-deployments',
            home / '.config' / 'templedb' / 'checkouts',
            home / '.config' / 'templedb' / 'edit-workspaces',
        ]

        issues = []
        for scope in SCOPES:
            targets = exec_targets(scope)
            if targets is None:
                continue
            for unit, raw in targets:
                path = Path(raw)
                if not any(path.is_relative_to(root) for root in roots):
                    continue
                if not path.exists():
                    issues.append(
                        f"{unit} ({scope}): ExecStart target missing: {raw}")
                elif not os.access(raw, os.X_OK):
                    mode = oct(path.stat().st_mode & 0o777)
                    issues.append(
                        f"{unit} ({scope}): ExecStart target not executable "
                        f"(mode {mode}) — will fail 203/EXEC: {raw}")
        return issues

    def _check_checkout_matches_db(self):
        """Invariant: each project's active checkout agrees with the DB.

        TempleDB has two representations of a project's files: rows in
        the database, and a real directory on disk that nix and the
        build tooling actually read. Different commands trust different
        ones — `file set` / `reports reindex` write the DB, while
        `vcs commit` and `nixos home-rebuild` read the checkout. Every
        silent-data-loss bug found on 2026-09-24 was a disagreement
        between the two:

          - a `file set` on a new path mirrored to the wrong directory,
            so `vcs commit` saw no file on disk and DELETED the row
            (commit 7A3BF285 reported "Files: 2" and wrote one);
          - `reports reindex` regenerated index.html in the DB and the
            next commit reverted it from the workspace;
          - `home-rebuild` built a stale checkout and reported success.

        Each was diagnosed only after the damage. This check makes the
        disagreement visible beforehand.

        Two failure modes, reported separately because they differ in
        severity:

          MISSING — the DB has the file, the checkout does not. If the
            file is also staged, the next `vcs commit` will hard-delete
            it. That is the data-loss case.
          DIFFERS — both sides have it with different content. Whoever
            reads the checkout (nix, commit) silently uses the stale
            version.

        Resolves the checkout the same way the tools do, so it inspects
        the directory that would actually be built from — not the
        hardcoded ~/.config/templedb/checkouts/<slug>, which is
        frequently not the live tree when a project is in edit mode.

        That means CheckoutRepository.resolve(), and going through it is
        load-bearing rather than tidiness. This check previously ran its
        own `is_active = 1 ORDER BY checkout_at DESC` query — the
        pre-migration-113 recency rule — while every tool it claims to
        mirror had moved to role-and-session resolution. A check that
        audits a different tree than the one commands read is worse than
        no check: on 2026-10-02 it reported "templedb: src/db_utils.py
        DIFFERS between DB and checkout ... builds and commits reading
        /tmp/tdb-land will silently use the checkout's version" about a
        scratch tree that resolve() ignores for every purpose. The claim
        was false and the tree was unreachable, which is exactly how the
        true entries alongside it get skimmed past.

        PURPOSE_EDIT, not PURPOSE_BUILD: the data-loss modes in the list
        above are all commit-path, and commit reads the edit tree.
        """
        from db_utils import query_all
        from pathlib import Path
        from repositories.checkout_repository import CheckoutRepository

        LIMIT = 50
        issues = []
        projects = query_all(
            "SELECT id, slug FROM projects WHERE slug IS NOT NULL ORDER BY slug")

        checkout_repo = CheckoutRepository()

        for proj in projects:
            checkout = checkout_repo.resolve(
                proj['id'], purpose=CheckoutRepository.PURPOSE_EDIT)
            if not checkout:
                continue
            root = Path(checkout['checkout_path'])
            # resolve() already filters to extant directories for the
            # branches that can return one, but the no-canonical fallback
            # can hand back a row whose tree is gone. A vanished directory
            # isn't drift, it's an untidy table.
            if not root.is_dir():
                continue

            rows = query_all(
                """SELECT pf.file_path, pf.id AS file_id,
                          cb.content_text, cb.content_blob,
                          cb.created_at AS db_blob_created,
                          ws.state AS ws_state,
                          ws.staged_by_session_id AS staged_by,
                          wcb.created_at AS ws_blob_created
                     FROM project_files pf
                     JOIN file_contents fc
                       ON fc.file_id = pf.id AND fc.is_current = 1
                     JOIN content_blobs cb
                       ON cb.hash_sha256 = fc.content_hash
                LEFT JOIN vcs_working_state ws
                       ON ws.file_id = pf.id
                LEFT JOIN content_blobs wcb
                       ON wcb.hash_sha256 = ws.content_hash
                    WHERE pf.project_id = ? AND pf.status = 'active'""",
                (proj['id'],))

            for r in rows:
                if len(issues) >= LIMIT:
                    return issues + [
                        f"... output capped at {LIMIT}; run "
                        f"`templedb doctor entities --check checkout_matches_db` "
                        f"after resolving these"]
                # An in-flight edit is tracked in vcs_working_state. That
                # divergence is intentional and already visible in
                # `vcs status`, so it is work-in-progress, not drift.
                # Without this, every uncommitted edit in an edit
                # workspace shows up as a violation and the check becomes
                # noise nobody reads.
                tracked = r['ws_state'] in ('added', 'modified')
                fpath = root / r['file_path']

                if not fpath.exists():
                    # state='deleted' is the live signature of impending
                    # data loss, not a user intent to delete: `vcs add`
                    # and `vcs status --refresh` scan the checkout, find
                    # no file, and mark the row deleted — after which
                    # `vcs commit` hard-deletes project_files. A file
                    # written to the DB but never mirrored to disk lands
                    # in exactly this state. Distinguishing it from a
                    # deliberate `file rm` is not possible here, so say
                    # what will happen and let the reader judge.
                    if r['staged_by'] is not None and r['ws_state'] == 'deleted':
                        issues.append(
                            f"{proj['slug']}: {r['file_path']} is STAGED "
                            f"state='deleted' because it is missing from "
                            f"{root} — the next `vcs commit` will DELETE it "
                            f"from the DB. If that is not intended, write the "
                            f"file into the checkout and re-run `vcs add`")
                    elif r['staged_by'] is not None:
                        issues.append(
                            f"{proj['slug']}: {r['file_path']} is STAGED "
                            f"(state={r['ws_state']}) but missing from the "
                            f"checkout — `vcs commit` resolves staged paths "
                            f"against {root} and will drop it")
                    elif not tracked:
                        issues.append(
                            f"{proj['slug']}: {r['file_path']} in DB but not "
                            f"in checkout — run `templedb publish run "
                            f"{proj['slug']}`")
                    continue

                try:
                    if r['content_text'] is not None:
                        differs = fpath.read_text(encoding='utf-8') != r['content_text']
                    elif r['content_blob'] is not None:
                        differs = fpath.read_bytes() != bytes(r['content_blob'])
                    else:
                        differs = False
                except OSError:
                    differs = True

                if tracked:
                    # A working_state row was taken as proof the
                    # divergence was intentional, and `continue` ran
                    # before the comparison below. That is what let a
                    # STALE workspace hide: on 2026-09-26 this project's
                    # edit workspace held revisions of claude_code.py and
                    # scanner.py from 09-19 and 09-06 while the DB's
                    # current content dated from 09-24, and committing
                    # from it would have silently destroyed the newer
                    # content — the agent idle-timeout watchdog and the
                    # lock-file scanner patterns. The row said 'modified',
                    # so the one check built for this class said nothing.
                    #
                    # An edit in progress and a workspace left behind look
                    # identical in `state`. What separates them is WHEN
                    # the checkout's content was first seen: real edits
                    # produce content this database has never stored
                    # before (no content_blobs row, or one created just
                    # now by the scan that recorded the edit), whereas a
                    # stale workspace holds a blob the DB recorded and
                    # then moved past. So: only flag it when the
                    # checkout's blob is strictly OLDER than the current
                    # one.
                    #
                    # A deliberate revert to an older revision trips this
                    # too, and cannot be told apart from staleness here.
                    # Say what will be lost and let the reader judge —
                    # the same choice the state='deleted' branch above
                    # makes.
                    if (differs and r['ws_blob_created'] and r['db_blob_created']
                            and r['ws_blob_created'] < r['db_blob_created']):
                        issues.append(
                            f"{proj['slug']}: {r['file_path']} in the checkout "
                            f"is OLDER than the DB's current content "
                            f"({r['ws_blob_created']} vs "
                            f"{r['db_blob_created']}) — the working_state row "
                            f"says '{r['ws_state']}', but this looks like a "
                            f"stale workspace, and committing {root} would "
                            f"revert the newer content. Refresh with "
                            f"`templedb edit {proj['slug']} --refresh --force` "
                            f"unless you meant to revert it")
                    continue

                if differs:
                    issues.append(
                        f"{proj['slug']}: {r['file_path']} DIFFERS between DB "
                        f"and checkout with no working_state row — builds and "
                        f"commits reading {root} will silently use the "
                        f"checkout's version")

        return issues

    def _check_checkout_roles_unambiguous(self):
        """Invariant: a project's checkout roles answer one question each.

        Migrations 113/114 gave checkouts a `kind` and an owning session
        so that `resolve()` could stop meaning "whichever directory was
        written to most recently". That rule is what let a
        `project checkout` make the canonical tree authoritative for
        staging and cost system_config commit FA20845EE25BD208 its
        content. Classification alone does not keep the answer unique,
        though, so this reports the three ways it can go ambiguous again:

          MULTIPLE CANONICAL — two published trees for one project. There
            is no rule to choose between them and a build would pick by
            recency, which is the original bug wearing a new column.

          MULTIPLE ADOPTABLE EDIT — more than one edit workspace that no
            live session owns. resolve() warns and takes the newest, so
            the answer is stable but arbitrary; a materialise elsewhere
            can still move it.

          ORPHANED EDIT — an edit workspace whose session has ended.
            Harmless on its own, and deliberately NOT auto-retired: all
            four that existed on 2026-09-27 had content differing from
            the DB, so deleting them would have discarded work nobody had
            looked at. Reported so the choice is made deliberately.

        Scratch rows are ignored entirely — being un-authoritative is
        what scratch means, so any number of them is fine.
        """
        from db_utils import query_all
        from pathlib import Path

        issues = []
        rows = query_all("""
            SELECT p.slug, c.checkout_path, c.kind, c.session_id,
                   s.ended_at, s.name AS session_name
              FROM checkouts c
              JOIN projects p ON p.id = c.project_id
         LEFT JOIN vcs_sessions s ON s.id = c.session_id
             WHERE c.is_active = 1 AND c.kind IN ('canonical', 'edit')
             ORDER BY p.slug, c.checkout_at DESC
        """)

        by_project = {}
        for r in rows:
            by_project.setdefault(r['slug'], []).append(r)

        for slug, rs in sorted(by_project.items()):
            # Only trees that exist can be resolved to; a vanished one is
            # already handled by admin checkout-gc.
            live = [r for r in rs if Path(r['checkout_path']).is_dir()]

            canonical = [r for r in live if r['kind'] == 'canonical']
            if len(canonical) > 1:
                issues.append(
                    f"{slug}: {len(canonical)} canonical checkouts — a build "
                    f"would pick by recency. Keep one and deactivate the "
                    f"rest: " + ", ".join(r['checkout_path'] for r in canonical))

            edits = [r for r in live if r['kind'] == 'edit']
            adoptable = [r for r in edits
                         if r['session_id'] is None or r['ended_at'] is not None]
            if len(adoptable) > 1:
                issues.append(
                    f"{slug}: {len(adoptable)} edit checkouts that no live "
                    f"session owns — `vcs add` takes the newest "
                    f"({adoptable[0]['checkout_path']}), but that is recency "
                    f"again and a materialise elsewhere can move it. Retire "
                    f"the ones you are done with: "
                    + ", ".join(r['checkout_path'] for r in adoptable[1:]))

            for r in edits:
                if r['session_id'] is not None and r['ended_at'] is not None:
                    issues.append(
                        f"{slug}: edit checkout {r['checkout_path']} belongs "
                        f"to session '{r['session_name']}', which ended "
                        f"{r['ended_at']}. Commit or discard it — it is not "
                        f"auto-removed because its contents may differ from "
                        f"the DB")

        return issues

    def _check_entities_have_sync_scope(self):
        """Invariant: every entity has a non-NULL sync_scope. New
        rows get the default from _SYNC_SCOPES on insert; old rows
        (pre-mig-099) may have NULL until re-ingested. This check
        surfaces backfill status."""
        from db_utils import query_all
        rows = query_all(
            """SELECT kind, COUNT(*) AS n
                 FROM entities
                WHERE sync_scope IS NULL
                GROUP BY kind
                ORDER BY n DESC
                LIMIT 20"""
        )
        return [f"{r['kind']}: {r['n']} entities with NULL sync_scope — "
                f"re-run `templedb ingest all` or bulk-backfill"
                for r in rows]

    # Kinds that MUST stay machine-local per the _SYNC_SCOPES
    # classification. If any drift to sync_scope='fleet', CRSql (once
    # wired for entities/relations) would replicate huge per-machine
    # churn (Symbol re-ingest, tool-call logs, per-host store paths)
    # pointlessly across the fleet.
    #
    # Derived from the table rather than re-listed. It used to be a
    # hand-written five-element tuple against ten classified kinds, so
    # Session, Checkout, TestRun, InvariantCheck and MirrorLocation were
    # classified machine-local and then not enforced — the check's own
    # docstring said "guard against accidental reclassification during
    # refactors" while being blind to half the kinds a refactor could
    # reclassify. Verified before widening it: 0 of the 151,186 entities
    # in those ten kinds currently carry sync_scope='fleet', so this
    # enforces an invariant that already holds rather than lighting up a
    # new red.
    _MACHINE_LOCAL_ONLY_KINDS = entity_projection.MACHINE_LOCAL_KINDS

    def _check_machine_local_scope_boundary(self):
        """Invariant: kinds classified as machine-local in _SYNC_SCOPES
        never carry sync_scope='fleet'. Guard against accidental
        reclassification during refactors (would cause CRSql to
        replicate per-machine churn across the fleet)."""
        from db_utils import query_all
        placeholders = ','.join('?' for _ in self._MACHINE_LOCAL_ONLY_KINDS)
        rows = query_all(
            f"""SELECT kind, COUNT(*) AS n
                  FROM entities
                 WHERE sync_scope = 'fleet'
                   AND kind IN ({placeholders})
                 GROUP BY kind
                 ORDER BY n DESC""",
            tuple(self._MACHINE_LOCAL_ONLY_KINDS),
        )
        return [f"{r['kind']}: {r['n']} entities marked sync_scope='fleet' "
                f"but this kind is classified machine-local — check "
                f"_SYNC_SCOPES in entity.py + adapters that emit this kind"
                for r in rows]

    def _check_entity_counts_match_sources(self):
        """Invariant: for every dual-write pair, the entity count
        equals the source table's active row count.

        This is the doctor-shape answer to Q1's dual-write concern
        (parallel-session report 2026-09-03-1947-*.html). If a
        write to the source table silently drops the projection to
        entities — or vice versa — the counts diverge and this
        check surfaces it.

        Not enforcing exact equality: entities are lazily upserted
        via ingest, so a source-row landing between ingest runs
        will legitimately show a delta.

        **The ±5 tolerance is not enough on a busy table.** ToolCall
        rows land continuously while `ingest agent` runs hourly, so the
        under-projection delta is however many tool calls happened since
        the last run -- 83 of them when this was measured on 2026-12-04,
        which is sixteen times the tolerance and still pure lag. The
        same cutoff the per-row checks use
        (`_check_tool_calls_have_entities` and siblings) answers it
        exactly: recount the source restricted to rows the last
        successful ingest could have seen, and only flag what is left.
        A kind with no cutoff entry keeps the plain ±5 comparison.

        The tolerance still earns its keep for the over-projection
        direction, where a cutoff is meaningless -- entities outliving
        their source rows is drift at any size."""
        from db_utils import query_one
        # (kind, source count, (adapter, same count up to a cutoff)).
        # The third slot is None where the kind does not churn between
        # runs, or where which adapter projects it is not one answer.
        pairs = [
            ('Commit', "SELECT COUNT(*) FROM vcs_commits",
             ('git', "SELECT COUNT(*) FROM vcs_commits "
                     "WHERE commit_timestamp <= ?")),
            ('EditIntent',
             "SELECT COUNT(*) FROM edit_intents",
             ('intent', "SELECT COUNT(*) FROM edit_intents "
                        "WHERE created_at <= ?")),
            ('AgentSession',
             "SELECT COUNT(*) FROM agent_sessions",
             ('agent', "SELECT COUNT(*) FROM agent_sessions "
                       "WHERE created_at <= ?")),
            ('ToolCall',
             "SELECT COUNT(*) FROM tool_calls",
             ('agent', "SELECT COUNT(*) FROM tool_calls "
                       "WHERE started_at <= ?")),
            ('Deployment',
             "SELECT COUNT(*) FROM deployment_history",
             ('deploy', "SELECT COUNT(*) FROM deployment_history "
                        "WHERE started_at <= ?")),
            # For File, we count only project_files whose project
            # still exists — orphan rows (project deleted, file rows
            # leaked) legitimately have no entity emission because
            # git ingest INNER JOINs projects.
            ('File',
             """SELECT COUNT(*)
                  FROM project_files pf
                  JOIN projects p ON p.id = pf.project_id
                 WHERE pf.status = 'active'""",
             ('git',
              """SELECT COUNT(*)
                   FROM project_files pf
                   JOIN projects p ON p.id = pf.project_id
                  WHERE pf.status = 'active'
                    AND pf.created_at <= ?""")),
            ('AstBuild',
             "SELECT COUNT(*) FROM ast_builds", None),
        ]
        issues = []
        for kind, src_sql, lag in pairs:
            src_row = query_one(src_sql)
            src_n = list(src_row.values())[0] if src_row else 0
            ent_row = query_one(
                "SELECT COUNT(*) AS n FROM entities WHERE kind = ?",
                (kind,),
            )
            ent_n = ent_row['n'] if ent_row else 0
            delta = abs(ent_n - src_n)

            # Under-projection only: recount against what the last
            # successful ingest could have read. With no successful run
            # on record there is no cutoff to grant and the plain
            # comparison stands.
            if delta > 5 and ent_n < src_n and lag:
                adapter, lag_sql = lag
                cut = query_one(
                    """SELECT MAX(started_at) AS t FROM ingestion_runs
                        WHERE adapter = ? AND status = 'ok'""",
                    (adapter,),
                )
                cutoff = cut['t'] if cut else None
                if cutoff:
                    seen_row = query_one(lag_sql, (cutoff,))
                    seen_n = (list(seen_row.values())[0]
                              if seen_row else 0)
                    if abs(ent_n - seen_n) <= 5:
                        continue
                    # Report the actionable part, not the lag part.
                    src_n = seen_n
                    delta = abs(ent_n - src_n)

            if delta > 5:
                # The two directions have different causes and different
                # remedies, and saying `ingest all` for both was wrong
                # half the time. Ingest only adds and refreshes — it has
                # no delete pass — so when entities EXCEED source rows it
                # cannot help, and the advice sent people round a loop
                # that left the number unchanged. Verified 2026-09-27:
                # `ingest all` run twice against a File delta of 13, no
                # movement either time.
                if ent_n > src_n:
                    # Only name prune-orphans for a kind it can actually
                    # take. It is gated on `_ORPHAN_SOURCES` and exits
                    # with "No orphan rule for kind(s): X" otherwise, so
                    # for Commit, AgentSession and ToolCall this advice
                    # was a command that could not run -- the operator
                    # follows it, gets a refusal, and has nothing else to
                    # go on. Verified 2026-11-28 against both Commit and
                    # AgentSession.
                    if kind in self._ORPHAN_SOURCES:
                        remedy = (f"Run `templedb entity prune-orphans "
                                  f"--kind {kind}` to preview, then "
                                  f"`--apply`")
                    else:
                        remedy = (f"There is no orphan rule for {kind}, so "
                                  f"`prune-orphans` will refuse it — a kind "
                                  f"is only prunable once its external_ref "
                                  f"can be mapped back to a source row "
                                  f"unambiguously. Add one to "
                                  f"`_ORPHAN_SOURCES` or leave these; they "
                                  f"are stale graph nodes, not lost data")
                    issues.append(
                        f"{kind}: {ent_n} entities vs {src_n} source rows "
                        f"(delta {delta}) — {delta} entit(ies) outlived "
                        f"their source row. `ingest all` will NOT fix this; "
                        f"it never deletes. {remedy}"
                    )
                else:
                    issues.append(
                        f"{kind}: {ent_n} entities vs {src_n} source rows "
                        f"(delta {delta}) — source rows not yet projected; "
                        f"run `templedb ingest all`"
                    )
        return issues

    # Which source row each entity kind is a projection of, and how to
    # tell that the row is gone. Only kinds whose external_ref can be
    # mapped back to a source row unambiguously are listed — a kind
    # absent here is simply not prunable, which is the safe default.
    _ORPHAN_SOURCES = {
        # File external_ref is '<project-slug>/<file_path>'.
        'File': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'File'
               AND NOT EXISTS (
                   SELECT 1 FROM project_files pf
                     JOIN projects p ON p.id = pf.project_id
                    WHERE pf.status = 'active'
                      AND e.external_ref = p.slug || '/' || pf.file_path)
        """,
        # Checkout external_ref is the checkouts.id. These go away
        # often — `admin checkout-gc` retires a tree whenever a session
        # ends clean — so without a rule here the kind would accumulate
        # dead nodes faster than File does.
        'Checkout': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'Checkout'
               AND NOT EXISTS (
                   SELECT 1 FROM checkouts c
                    WHERE CAST(c.id AS TEXT) = e.external_ref)
        """,
        # Session external_ref is vcs_sessions.id. Reaping is age-based
        # and does delete rows, so the same applies.
        'Session': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'Session'
               AND NOT EXISTS (
                   SELECT 1 FROM vcs_sessions s
                    WHERE CAST(s.id AS TEXT) = e.external_ref)
        """,
        # Commit external_ref is '<project-slug>/<commit_hash>'. Commits
        # do get removed -- a project re-import or a pruned branch takes
        # them -- and entity_counts_match_source_tables was naming this
        # kind in its remedy while `prune-orphans` refused it for want of
        # a rule here. 14 stale nodes on 2026-11-28.
        'Commit': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'Commit'
               AND NOT EXISTS (
                   SELECT 1 FROM vcs_commits c
                     JOIN projects p ON p.id = c.project_id
                    WHERE e.external_ref = p.slug || '/' || c.commit_hash)
        """,
        # AgentSession external_ref is agent_sessions.session_uuid, not
        # its integer id -- the uuid is what survives a provider restart.
        # `ai agent gc --apply` deletes these rows, so the graph side
        # accumulates: 162 stale nodes against 515 live sessions on
        # 2026-11-28, the largest orphan population of any kind.
        'AgentSession': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'AgentSession'
               AND NOT EXISTS (
                   SELECT 1 FROM agent_sessions s
                    WHERE s.session_uuid = e.external_ref)
        """,
        # ToolCall external_ref is tool_calls.id. By far the biggest kind
        # in the graph (~65k), and its rows go when `ai agent gc` takes
        # the run that owned them, so the orphan count climbs steadily:
        # 215 on 2026-11-28.
        'ToolCall': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'ToolCall'
               AND NOT EXISTS (
                   SELECT 1 FROM tool_calls t
                    WHERE CAST(t.id AS TEXT) = e.external_ref)
        """,
        # EditIntent external_ref is edit_intents.id -- `_ingest_intent`
        # upserts on str(it['id']), and `every_edit_intent_has_entity`
        # joins the same way, so the mapping is one-to-one. Intents go
        # when the project that owned them does: deleting a project
        # cascades its edit_intents rows and leaves the graph nodes
        # behind forever. 12 stale nodes on 2026-12-10, all from
        # projects that no longer exist (11 from two neko-lan-host
        # imports, 1 from the proj_a test fixture), none carrying a
        # single relation. entity_counts_match_source_tables was
        # reporting the delta while its own remedy said to add a rule
        # here, which is the same gap Commit, AgentSession and ToolCall
        # had on 2026-11-28.
        'EditIntent': """
            SELECT e.id, e.external_ref, e.label, e.source_authority
              FROM entities e
             WHERE e.kind = 'EditIntent'
               AND NOT EXISTS (
                   SELECT 1 FROM edit_intents i
                    WHERE CAST(i.id AS TEXT) = e.external_ref)
        """,
    }

    def graph_prune_orphans(self, args) -> int:
        """Delete entities whose source row no longer exists.

        Ingest is add-and-refresh only: deleting a file removes its
        project_files row but leaves the File entity behind forever. On
        2026-09-28 that was 24 stale File entities against 1919 live
        rows, and entity_counts_match_source_tables had been reporting it
        with advice (`ingest all`) that could not work.

        Dry-run by default. Deleting graph rows is not something to do on
        a typo, and the whole point of the check is that nobody had
        looked at these — so the first run should show, not act.
        """
        from db_utils import query_all, execute

        kinds = ([args.kind] if getattr(args, 'kind', None)
                 else sorted(self._ORPHAN_SOURCES))
        unknown = [k for k in kinds if k not in self._ORPHAN_SOURCES]
        if unknown:
            logger.error(
                f"No orphan rule for kind(s): {', '.join(unknown)}. "
                f"Prunable kinds: {', '.join(sorted(self._ORPHAN_SOURCES))}. "
                f"A kind without a rule cannot be checked safely, so it is "
                f"left alone rather than guessed at."
            )
            return 1

        total = 0
        for kind in kinds:
            # Isolate each rule. A rule names a source table and column,
            # and not every database has every one of them -- an older
            # install, a partially-migrated one, or a test fixture built
            # from a narrower schema. Without this, one rule referencing
            # a missing column aborted the entire command, so adding the
            # AgentSession rule (agent_sessions.session_uuid) broke every
            # no-`--kind` run against a DB without that column. Skipping
            # the kind we cannot evaluate and pruning the rest is strictly
            # better than pruning nothing, and saying which one was
            # skipped keeps it from looking like "no orphans".
            try:
                rows = query_all(self._ORPHAN_SOURCES[kind])
            except Exception as e:
                logger.warning(
                    "%s: cannot evaluate its orphan rule against this "
                    "database (%s) — skipped, NOT reported as clean",
                    kind, e)
                continue
            if not rows:
                print(f"{kind}: no orphans")
                continue
            total += len(rows)
            verb = "Would delete" if args.dry_run else "Deleting"
            print(f"{kind}: {verb} {len(rows)} orphaned entit(ies)")
            for r in rows[:20]:
                print(f"    {r['external_ref']}")
            if len(rows) > 20:
                print(f"    ... and {len(rows) - 20} more")
            if not args.dry_run:
                for r in rows:
                    # Record first, while the row is still readable, then
                    # delete. The observations_archive rows are KEPT on
                    # purpose (migration 124): they are the only durable
                    # trace an entity existed, and this path used to
                    # clear them, which is what left the 2026-10-02 scip
                    # removal unattributable. relations CASCADE.
                    n_rel = query_all(
                        "SELECT COUNT(*) AS n FROM relations "
                        "WHERE from_entity_id=? OR to_entity_id=?",
                        (r['id'], r['id']),
                    )[0]['n']
                    execute(
                        """INSERT INTO entity_deletions
                             (entity_id, entity_kind, entity_ref, label,
                              source_authority, deleted_via, reason,
                              relations_removed)
                           VALUES (?, ?, ?, ?, ?, 'prune_orphans', ?, ?)""",
                        (r['id'], kind, r['external_ref'], r['label'],
                         r['source_authority'] or 'unknown',
                         f'no live source row for {kind}', n_rel),
                    )
                    execute("DELETE FROM entities WHERE id=?", (r['id'],))

        if total and args.dry_run:
            print(f"\n{total} orphan(s). Re-run with --apply to delete.")
        elif total:
            print(f"\n✓ Pruned {total} orphaned entit(ies)")
        return 0

    def _check_reconcile_freshness(self):
        """Invariant: every DEPLOYED fleet_machine has been reconciled
        within the last 7 days. Otherwise drift is undetectable — we
        cannot know whether the machine has diverged from the DB.

        Scoped to deployed machines, matching `reconcile machine all`,
        which skips never-deployed ones because — in its own words —
        there is no baseline to diff against and the probe would just
        record 'no_baseline'. Unscoped, this
        invariant demanded a weekly SSH probe of every row ever added to
        the table and named a remedy whose default behaviour declines to
        do it: on 2026-10-03 all 5 issues it reported were machines with
        deployment_status='new' and last_deployed_at IS NULL, two of
        them localhost placeholders and one a LAN address created
        2026-03-19 with an empty machine_config. Following the advice
        would have meant SSHing five hosts to re-measure nothing.

        That is the failure mode migration 122 names about
        checkout_matches_db's false /tmp/tdb-land entry: a health check
        that cries wolf about things nothing acts on is how the real
        entries in it get skimmed past. A never-deployed machine is a
        plan, not drift.

        Never-probed-but-deployed still fires, which is the case that
        matters — something was pushed to a host and nothing has checked
        it since.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT fm.machine_name,
                      MAX(rr.ran_at) AS last_run
                 FROM fleet_machines fm
                 LEFT JOIN reconcile_runs rr
                   ON rr.machine_name = fm.machine_name
                WHERE fm.last_deployed_at IS NOT NULL
                GROUP BY fm.machine_name
                HAVING last_run IS NULL
                    OR datetime(last_run) < datetime('now', '-7 days')"""
        )
        return [f"Machine {r['machine_name']} was deployed but last "
                f"reconciled at {r['last_run'] or '(never)'} — "
                f"run `templedb reconcile machine {r['machine_name']}`"
                for r in rows]

    def _check_deployments_have_entities(self):
        """Invariant: every deployment_history row has a matching
        Deployment entity. Flags stale ingest after new deploys."""
        from db_utils import query_all
        rows = query_all(
            """SELECT dh.id, dh.target_name, dh.status
                 FROM deployment_history dh
                 LEFT JOIN entities e
                   ON e.kind = 'Deployment'
                  AND e.external_ref = CAST(dh.id AS TEXT)
                WHERE e.id IS NULL
                LIMIT 100"""
        )
        return [f"deployment_history#{r['id']} "
                f"({r['target_name']}, {r['status']}) not in "
                f"entities table (run `templedb ingest deploy`)"
                for r in rows]

    def _check_generations_have_built_from(self):
        """Invariant: every nix_generations row with a commit_hash
        should have a corresponding Generation → built-from → Commit
        relation, provided both entities exist. Flags stale ingest.
        This is a commuting-diagram check: the join through
        nix_generations should match the join through relations."""
        from db_utils import query_all
        rows = query_all(
            """SELECT g.id, g.machine_name, g.generation_number,
                      g.commit_hash
                 FROM nix_generations g
                WHERE g.commit_hash IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1
                        FROM entities e_gen
                        JOIN relations r
                          ON r.from_entity_id = e_gen.id
                         AND r.kind = 'built-from'
                        JOIN entities e_com
                          ON e_com.id = r.to_entity_id
                       WHERE e_gen.kind = 'Generation'
                         AND e_gen.external_ref =
                             g.machine_name || '/gen-' ||
                             g.generation_number
                         AND e_com.kind = 'Commit'
                         AND (e_com.external_ref LIKE '%/' || g.commit_hash
                              OR LOWER(e_com.external_ref) LIKE
                                  '%/' || LOWER(g.commit_hash))
                  )
                LIMIT 50"""
        )
        return [f"nix_generation#{r['id']} "
                f"{r['machine_name']}/gen-{r['generation_number']} "
                f"(commit {r['commit_hash'][:12]}) has no built-from "
                f"relation — run `templedb ingest nix`" for r in rows]

    def _check_tool_calls_have_entities(self):
        """Invariant: every tool_calls row that the last successful
        `agent` ingest could have seen has a ToolCall entity. Detects
        when agent ingest is *broken*, not merely between runs.

        **It used to ask about every row and that made it red by
        construction.** Entities are projected by `ingest agent`, which
        runs hourly on a timer; tool_calls rows land continuously. So
        every row created since the last run legitimately has no entity
        yet, and on an active host that is most rows most of the time.
        Worse, `doctor entities` is itself usually run *by* an agent, so
        the check flagged the doctor run's own in-flight tool calls and
        named `ingest agent` as the remedy — advice that cannot work,
        because the next tool call re-reds it a second later. Measured
        2026-12-04: 21 rows missing an entity, 0 of them older than the
        last successful ingest. Zero signal, 21 issues.

        The cutoff is the `started_at` of the newest ok `agent` run in
        `ingestion_runs` — a lower bound on what that run read, since
        rows landing mid-run may or may not have been in its SELECT.
        A row older than that with no entity means the projection
        actually dropped it, which is what `ingest agent` fixes. With no
        successful run on record there is no cutoff to grant and every
        row is genuinely unprojected, so flag them all.

        Sibling precedent: `_check_entity_counts_match_sources` already
        tolerates ±5 rows for exactly this lag, over this same table.
        This check was the strict one by oversight, not by policy."""
        from db_utils import query_all
        rows = query_all(
            """SELECT tc.id
                 FROM tool_calls tc
                 LEFT JOIN entities e
                   ON e.kind = 'ToolCall'
                  AND e.external_ref = CAST(tc.id AS TEXT)
                WHERE e.id IS NULL
                  AND tc.started_at <= COALESCE(
                        (SELECT MAX(started_at) FROM ingestion_runs
                          WHERE adapter = 'agent' AND status = 'ok'),
                        tc.started_at)
                LIMIT 200"""  # cap since backfill can be large
        )
        return [f"ToolCall#{r['id']} not in entities table "
                f"(run `templedb ingest agent`)" for r in rows]

    def _check_report_impls_valid_report(self):
        """Invariant: every report_implementations row resolves to a live
        `reports` row, and agrees with it about which project owns it.

        **This used to ask about `report_path` and that question stopped
        having an answer.** Reports were files once —
        `reports/2026-08-08-composed-valuations.html` and the like — and
        this check joined `report_path` to an active `project_files` row
        to catch a report that had been renamed or deleted out from under
        an impl row. Then reports moved into the `reports` table and the
        directory stopped existing (`reports reindex` is kept as a notice
        saying exactly that). Every one of the 87 live rows then dangled
        against a path no project tracks any more, which is 87 issues
        reporting one migration rather than 87 problems.

        `report_id` is the representation now, it is NOT NULL-clean in
        practice (87 of 87 populated, measured 2026-11-21) and its FK
        cascades on delete, so "the report is gone" can no longer be
        reached by the path this check was written for. What a cascade
        does *not* cover is the second half: `project_slug` is a
        denormalised copy that nothing keeps in step with
        `reports.project_id`, so a report moved between projects leaves
        the impl row claiming the old one. That is the drift still worth
        a check, and it is what this asks.

        `report_path` is deliberately left in place and unvalidated. It
        is the provenance of where the report lived when the link was
        made, several of those files are genuinely gone, and validating a
        historical path against present state is the mistake being
        removed here.
        """
        from db_utils import query_all
        rows = query_all(
            """SELECT ri.id, ri.report_path, ri.project_slug,
                      r.id AS resolved, r.slug AS report_slug,
                      p.slug AS owner_slug
                 FROM report_implementations ri
                 LEFT JOIN reports r ON r.id = ri.report_id
                 LEFT JOIN projects p ON p.id = r.project_id
                WHERE r.id IS NULL
                   OR p.slug IS NOT ri.project_slug"""
        )
        out = []
        for r in rows:
            if r['resolved'] is None:
                out.append(
                    f"report_implementations#{r['id']} has no reports row "
                    f"(report_id is NULL or dangling; linked from "
                    f"{r['report_path']})")
            else:
                out.append(
                    f"report_implementations#{r['id']} claims project "
                    f"{r['project_slug']} but report {r['report_slug']} "
                    f"belongs to {r['owner_slug']}")
        return out

    def _check_report_impls_valid_commit(self):
        """Invariant: every report_implementations.commit_hash matches
        a real vcs_commits row."""
        from db_utils import query_all
        rows = query_all(
            """SELECT ri.id, ri.commit_hash, ri.report_path
                 FROM report_implementations ri
                 LEFT JOIN vcs_commits c ON c.commit_hash = ri.commit_hash
                WHERE c.id IS NULL"""
        )
        return [f"report_implementations#{r['id']} references missing "
                f"commit {r['commit_hash'][:12]} "
                f"(report {r['report_path']})" for r in rows]

    def _check_test_claims_rest_on_verified_runs(self):
        """Invariant: a test run names a revision only when it earned one.

        The fourth revision-scope invariant, and the one the other three
        imply but none of them checks. They watch commits and sessions;
        this watches the other direction — an *observation* attached to a
        revision it did not observe. `test_runs.commit_id` was filled by
        `ORDER BY commit_timestamp DESC LIMIT 1` over the whole project,
        with no reference to the tree the tests ran in, and a clean run
        asserted a `tests-all-passed` claim at that commit. Migration 158
        replaced the guess with a verified correspondence; this is what
        notices if a pin stops being verified again.

        Two shapes, and they fail differently:

          pinned-unverified   a run carries a commit_id while its own
                              captured identity says the tree was dirty,
                              mutated, detached, or unresolvable. Only
                              reachable now by writing test_runs
                              directly or by a caller passing commit_id
                              past save_test_run — which is exactly the
                              regression worth catching, since that
                              parameter is kept for compatibility.
          claim-unverified    a `tests-all-passed` claim resting on a run
                              that was not verified, or that was
                              verified against a *different* commit than
                              the claim is scoped to. This is the one
                              with teeth: the claim is the thing other
                              readers act on.

        **Runs with no identity row are counted, not judged.** A pre-158
        row has no identity because nothing captured one, which is not
        the same fact as an identity that came out unresolved, and
        judging them would make this a permanent red reporting one
        migration — the failure mode
        `file_states_have_recoverable_content` was baselined to escape
        and `report_impls_reference_valid_reports` had to be rewritten
        for. How many are unjudged is logged rather than returned —
        `_run_checks` only persists a note on 'error', so there is no
        channel for "ok, with this much not looked at", and an issue
        would make it red. `test_run_evidence.revision_confidence =
        'legacy'` is the query that counts them.

        Abstains entirely on a database predating migration 158, for the
        reason `no_new_unmaintained_columns` gives: an invariant that
        errors out is worse than one that says nothing, and asking
        sqlite_master is cheaper than catching db_utils' re-raise after
        it has already logged at ERROR.
        """
        from db_utils import query_all, query_one
        if not query_one(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name = 'test_run_identity'"):
            logger.debug(
                "test_run_identity missing; skipping invariant "
                "(apply migration 158)")
            return []

        issues = []

        legacy = query_one(
            """SELECT COUNT(*) AS n FROM test_runs tr
                WHERE NOT EXISTS (SELECT 1 FROM test_run_identity ti
                                   WHERE ti.test_run_id = tr.id)""")
        if legacy and legacy['n']:
            logger.debug(
                "test_claims_rest_on_verified_runs: %d run(s) have no captured "
                "identity and are not judged", legacy['n'])

        pinned = query_all("""
            SELECT tr.id, tr.commit_id, ti.resolution, ti.resolution_detail,
                   substr(vc.commit_hash, 1, 12) AS revision
              FROM test_runs tr
              JOIN test_run_identity ti ON ti.test_run_id = tr.id
              LEFT JOIN vcs_commits vc  ON vc.id = tr.commit_id
             WHERE tr.commit_id IS NOT NULL
               AND ti.resolution != 'matched-commit'
        """)
        for r in pinned:
            issues.append(
                f"test_runs#{r['id']} is pinned to {r['revision'] or r['commit_id']} "
                f"but its captured identity says '{r['resolution']}': "
                f"{r['resolution_detail']}")

        claimed = query_all("""
            SELECT c.id          AS claim_id,
                   c.statement   AS statement,
                   tr.id         AS run_id,
                   tr.commit_id  AS run_commit,
                   c.commit_id   AS claim_commit,
                   ti.resolution AS resolution
              FROM claims c
              JOIN claim_evidence ce
                ON ce.claim_id = c.id
               AND ce.evidence_kind = 'TestRun'
               AND ce.role = 'supports'
              JOIN test_runs tr ON tr.id = CAST(ce.evidence_ref AS INTEGER)
              JOIN test_run_identity ti ON ti.test_run_id = tr.id
             WHERE c.warrant_kind = 'tests-all-passed'
               AND (ti.resolution != 'matched-commit'
                    OR tr.commit_id IS NOT c.commit_id)
        """)
        for r in claimed:
            if r['resolution'] != 'matched-commit':
                issues.append(
                    f"claim#{r['claim_id']} ({r['statement'][:60]}) rests on "
                    f"test_runs#{r['run_id']}, whose identity is "
                    f"'{r['resolution']}' — the claim's scope was never "
                    "verified against the bytes that ran")
            else:
                issues.append(
                    f"claim#{r['claim_id']} is scoped to commit "
                    f"{r['claim_commit']} but rests on test_runs#{r['run_id']}, "
                    f"verified against commit {r['run_commit']}")
        return issues

    def _check_relations_valid_endpoints(self):
        """Invariant: every relations row points at entities that
        still exist. FK cascade should prevent this but audit anyway."""
        from db_utils import query_all
        rows = query_all(
            """SELECT r.id
                 FROM relations r
                 LEFT JOIN entities e1 ON e1.id = r.from_entity_id
                 LEFT JOIN entities e2 ON e2.id = r.to_entity_id
                WHERE e1.id IS NULL OR e2.id IS NULL"""
        )
        return [f"Relation#{r['id']} has a dangling endpoint" for r in rows]

    # ==== helpers ============================================================

    # ==== PROJECTION (forwards to src/entity_projection.py) ===================
    #
    # The identity / authority / scope / idempotency / failure contracts
    # these three used to own now live in `entity_projection`, because
    # `claims_service` needed the same ones and copied them instead
    # ("local mirror of EntityCommands._upsert_entity ... a service
    # importing a CLI class would be the wrong direction" — right
    # diagnosis, wrong remedy). The copy then kept re-stamping
    # `observed_at` for the 13 months after this half stopped.
    #
    # They survive as forwards rather than being deleted: ~30 adapter
    # call sites read the bool as "entities added", and
    # tests/unit/services/test_checks_that_can_actually_fail.py drives
    # `cmd._upsert_entity` directly. Changing those is a different
    # change from moving the policy.

    def _upsert_entity(self, kind: str, external_ref: str,
                       authority: str, label: Optional[str] = None) -> bool:
        """Insert-or-refresh an entity. True iff a new row was inserted.

        Note the asymmetry the adapters depend on: a *relabel* returns
        False, because callers count this into
        `ingestion_runs.entities_added` and a refreshed node is not a
        new one. `entity_projection.upsert_entity(...).changed` is the
        other question.
        """
        return entity_projection.upsert_entity(
            kind, external_ref, authority, label=label,
            on_conflict_authority=entity_projection.ADOPT).inserted

    def _upsert_relation(self, from_id: int, kind: str, to_id: int,
                         authority: str, attributes=None) -> bool:
        """Insert-or-refresh a relation. True on new insert.

        `attributes=None` clears an existing annotation — scip relies on
        it to upgrade a type-only import to a runtime one. See
        `entity_projection.upsert_relation`.
        """
        return entity_projection.upsert_relation(
            from_id, kind, to_id, authority, attributes=attributes).inserted

    #: Matches the module systems a File→imports→File edge can describe.
    #: `import`/`export` as statements (not the words inside a string or
    #: an identifier like `important`), dynamic `import(`, CommonJS
    #: `require(` and `module.exports`.
    _MODULE_SYNTAX_RE = re.compile(
        r'''(?:^|[\s;{}])(?:import\s*[({'"*]|import\s+[\w{*]|'''
        r'''export\s*[{*=]|export\s+(?:default|const|let|var|function|'''
        r'''class|async|type|interface|enum)\b|'''
        r'''require\s*\(|module\.exports)''',
        re.MULTILINE)

    @staticmethod
    def _project_file_id(slug: str, file_path: str) -> Optional[int]:
        """project_files.id for a path -- NOT the File entity's id."""
        from db_utils import query_one
        row = query_one(
            """SELECT pf.id
                 FROM project_files pf
                 JOIN projects p ON p.id = pf.project_id
                WHERE p.slug = ? AND pf.file_path = ?
                  AND pf.status = 'active'""",
            (slug, file_path))
        return row['id'] if row else None

    def _scip_file_is_module(self, project_file_id: Optional[int]) -> bool:
        """Can this file import at all?

        Takes a project_files.id (see `_project_file_id`), not the graph
        entity id the scip walk calls `file_id`.

        The scip adapter infers File→imports→File from ANY cross-file
        reference (see the emission site). For ES modules that is a
        sound proxy: a cross-file reference implies an import. For a
        file loaded by a plain `<script src>` tag it is wrong — those
        share one global scope, so referencing a name another file
        defined is not an import, imposes no load order, and mutual
        reference between them is normal and harmless.

        oeisgame is the case that found this. `game/{game,atlas,lens,
        journey,engine}.js` contain zero module syntax and are loaded by
        twelve ordered `<script src>` tags in game/index.html, with
        game.js last because it is the entry point consuming what the
        others define. The inferred edges nonetheless formed cycles, and
        no_import_cycles reported up to thirteen of them. The load order
        is explicit and acyclic; there was nothing to fix in that code,
        and "fixing" it would have meant restructuring working files to
        satisfy a check that mis-modelled them.

        Same shape as `_scip_ref_is_runtime` directly below: the code is
        correct and the edge is not. Gating on the SOURCE file is what
        matters -- a file with no module syntax cannot be the importer
        regardless of what it references.

        Cached per file: one document can hold thousands of
        occurrences and this would otherwise be a query per reference.
        """
        if not hasattr(self, '_module_syntax_cache'):
            self._module_syntax_cache = {}
        if project_file_id in self._module_syntax_cache:
            return self._module_syntax_cache[project_file_id]

        from db_utils import query_one
        row = query_one(
            """SELECT cb.content_text
                 FROM file_contents fc
                 JOIN content_blobs cb ON cb.hash_sha256 = fc.content_hash
                WHERE fc.file_id = ? AND fc.is_current = 1""",
            (project_file_id,))
        text = (row or {}).get('content_text') if row else None
        if text is None:
            # No text to judge (binary, or content not stored). Assume a
            # module rather than silently dropping edges: this function
            # exists to remove edges that are demonstrably wrong, not to
            # require proof before keeping one.
            result = True
        else:
            result = bool(self._MODULE_SYNTAX_RE.search(text))
        self._module_syntax_cache[project_file_id] = result
        return result

    @staticmethod
    def _scip_ref_is_runtime(scip_sym: str) -> bool:
        """Does this SCIP reference survive TypeScript's type erasure?

        A file that only reaches into another file's *types* has no
        load-order dependency on it -- `import type` is erased, and so
        is a reference to an interface or to a member of one. Treating
        those as imports is what made no_import_cycles report
        nekoProvider.ts <-> provider.ts, where nekoProvider imports only
        `import type { BrowserProvider, BrowserSession, CreateSessionOpts }`
        while provider.ts genuinely constructs `new NekoProvider(...)`.
        The code is correct and idiomatic; the edge was not.

        Read from SCIP's descriptor grammar, since
        scip-typescript@0.4.0 leaves symbol_roles=0 on every reference
        and cannot be asked directly:
          `foo.ts`/Bar#              a type            -> erased
          `foo.ts`/Bar#baz.          member of a type  -> erased
          `foo.ts`/Bar#`<constructor>`().  invocation  -> runtime
          `foo.ts`/qux.              top-level term    -> runtime
          `foo.ts`/                  the module itself -> not a value
        """
        descriptor = (scip_sym or '').rsplit('/', 1)[-1]
        if not descriptor:
            return False
        if '(' in descriptor:
            return True
        return '#' not in descriptor

    def _entity_id(self, kind: str, external_ref: str) -> Optional[int]:
        return entity_projection.entity_id(kind, external_ref)

    def _commit_ref_from_id(self, commit_id: int) -> Optional[str]:
        """Build the (project_slug/commit_hash) external_ref for a
        vcs_commits row."""
        return entity_projection.commit_ref(commit_id)


def register(cli):
    """Register `templedb ingest`, `graph explore/stats`, `doctor entities`."""
    cmd = EntityCommands()

    # --- templedb ingest ---
    ingest_parser = cli.subparsers.add_parser(
        'ingest',
        help='Populate entity graph from an authority (git, agent, intent, reports, history)',
    )
    ingest_parser.add_argument(
        'source',
        choices=['git', 'agent', 'intent', 'reports', 'nix', 'deploy',
                 'python', 'scip', 'mirrors', 'all', 'history', 'schedule'],
        help="Which ingestion adapter to run, or 'history'/'schedule' "
             "for meta-commands",
    )
    ingest_parser.add_argument(
        '--limit', default=20,
        help='For history: max rows (default 20)',
    )
    # Schedule action + interval — only meaningful when source='schedule'.
    ingest_parser.add_argument(
        'action', nargs='?',
        choices=['install', 'uninstall', 'status'],
        help="For schedule: install / uninstall / status",
    )
    ingest_parser.add_argument(
        '--interval',
        help="For schedule install: systemd OnCalendar spec "
             "(default: 'hourly')",
    )
    # SCIP-only args (thin slice v1.0). Harmless when unused.
    ingest_parser.add_argument(
        '--project',
        help="For scip: templedb project slug to index (required).",
    )
    ingest_parser.add_argument(
        '--subdir',
        help="For scip: index only this subdir (relative to project "
             "root). Needed for monorepos where scip-typescript is "
             "invoked in a single package.",
    )
    ingest_parser.add_argument(
        '--scip-index',
        help="For scip: use an existing index.scip file instead of "
             "re-running scip-typescript. Debug/reuse.",
    )

    def _ingest_dispatch(args):
        if args.source == 'history':
            return cmd.ingest_history(args)
        if args.source == 'schedule':
            if not args.action:
                logger.error("ingest schedule needs an action: "
                             "install | uninstall | status")
                return 1
            return cmd.ingest_schedule(args)
        return cmd.ingest(args)
    cli.commands['ingest'] = _ingest_dispatch

    # --- extend existing graph subparser if it exists ---
    # We inject explore/stats subcommands under `templedb graph`.
    # This is a bit gymnastic because graph is owned by another
    # module; safest to add a separate `templedb entity` namespace.
    entity_parser = cli.subparsers.add_parser(
        'entity',
        help='Entity graph query (Phase 3)',
    )
    esub = entity_parser.add_subparsers(dest='entity_subcommand', required=True)

    explore = esub.add_parser(
        'explore',
        help='Walk outbound + inbound relations of an entity one hop',
    )
    explore.add_argument('entity', help='<kind>/<external_ref>, e.g. Commit/templedb/abc123')
    cli.commands['entity.explore'] = cmd.graph_explore

    stats = esub.add_parser(
        'stats', help='Print entity + relation counts by kind',
    )
    cli.commands['entity.stats'] = cmd.graph_stats

    forget = esub.add_parser(
        'forget',
        help='Delete an entity + its relations, recording the removal in '
             'entity_deletions. Archive rows are kept. --dry-run to '
             'preview. --force for authoritative kinds.',
    )
    forget.add_argument('entity', nargs='?',
                        help='<kind>/<external_ref>. Omit when using '
                             '--authority.')
    forget.add_argument('--authority',
                        help='Bulk mode: remove every entity with this '
                             'source_authority (e.g. scip-typescript). '
                             'Dry-run unless --apply. Requires --reason.')
    forget.add_argument('--kind',
                        help='With --authority, restrict to one kind')
    forget.add_argument('--apply', action='store_true',
                        help='With --authority, actually remove '
                             '(default is a dry run)')
    forget.add_argument('--force', action='store_true',
                        help='Required for authoritative kinds '
                             '(Commit, Deployment, Machine, Report, '
                             'EditIntent)')
    forget.add_argument('--dry-run', action='store_true',
                        help='Preview what would go without acting')
    forget.add_argument('--reason',
                        help='Why it is being removed. Stored in '
                             'entity_deletions so the next person to '
                             'find a hole in the graph can attribute it.')
    cli.commands['entity.forget'] = cmd.graph_forget

    prune = esub.add_parser(
        'prune-orphans',
        help='Delete entities whose source row is gone (ingest never '
             'deletes, so these accumulate). Dry-run by default.',
    )
    prune.add_argument('--kind',
                       help='Restrict to one kind (default: every kind '
                            'with an orphan rule)')
    # Dry-run is the default and --apply is the opt-in, rather than the
    # usual --dry-run opt-out. These rows accumulate precisely because
    # nobody looks at them, so the first run of an unfamiliar command
    # should show its work instead of deleting graph rows.
    prune.add_argument('--apply', dest='dry_run', action='store_false',
                       default=True,
                       help='Actually delete (default is dry-run)')
    cli.commands['entity.prune-orphans'] = cmd.graph_prune_orphans

    obs = esub.add_parser(
        'observations',
        help='Archive history for one entity — when did label / '
             'source_authority change (migration 097)',
    )
    obs.add_argument('entity', help='<kind>/<external_ref>')
    obs.add_argument('--limit', default=50,
                     help='Max rows (default 50)')
    cli.commands['entity.observations'] = cmd.graph_observations

    obs_gc = esub.add_parser(
        'observations-gc',
        help='Delete observations_archive rows older than a cutoff '
             '(retention policy per Q2 answer)',
    )
    obs_gc.add_argument('--older-than-days', default=90,
                        help='Delete rows older than N days (default 90)')
    obs_gc.add_argument('--dry-run', action='store_true',
                        help='Show what would be deleted without acting')
    cli.commands['entity.observations-gc'] = cmd.graph_observations_gc

    search = esub.add_parser(
        'search',
        help='Case-insensitive substring search across '
             'entity label + external_ref',
        description="Search across every entity's label and external_ref. "
                    "See `templedb entity stats` for the current kind list.",
    )
    search.add_argument('query', help='Substring to look for')
    search.add_argument(
        '--kind',
        help='Restrict to one entity kind. Common kinds: File, Commit, '
             'Machine, Generation, Deployment, EditIntent, Report, '
             'AgentSession, ToolCall, StorePath, Derivation, AstBuild. '
             'Full list: `templedb entity stats`.',
    )
    search.add_argument('--limit', default=30,
                        help='Max rows (default 30)')
    cli.commands['entity.search'] = cmd.graph_search

    paths = esub.add_parser(
        'paths',
        help='Shortest path between two entities (BFS)',
    )
    paths.add_argument('from_entity', metavar='FROM',
                       help='<kind>/<ref>')
    paths.add_argument('to_entity', metavar='TO',
                       help='<kind>/<ref>')
    paths.add_argument('--max-depth', default=6,
                       help='BFS cutoff (default 6)')
    paths.add_argument('--direction', choices=['out', 'in', 'both'],
                       default='both',
                       help="Traversal direction (default 'both')")
    paths.add_argument('--via', help='Comma-separated relation kinds')
    cli.commands['entity.paths'] = cmd.graph_paths

    dead = esub.add_parser(
        'dead-imports',
        help='List File→imports→File edges with no resolved call across',
        description=(
            "Files that import another file without any Symbol call "
            "landing in it. Investigation only — side-effect imports "
            "(plugin registration, monkeypatching) legitimately have no "
            "calls."
        ),
    )
    dead.add_argument('--slug',
                      help='Restrict to one project (default: all)')
    dead.add_argument('--limit', default=50,
                      help='Max candidates (default 50)')
    cli.commands['entity.dead-imports'] = cmd.graph_dead_imports

    trace = esub.add_parser(
        'trace',
        help='Recursive BFS walk from an entity — multi-hop graph queries',
    )
    trace.add_argument('entity',
                       help='<kind>/<external_ref> (e.g. Machine/zMothership2)')
    trace.add_argument('--depth', default=3,
                       help='Max hops (default 3)')
    trace.add_argument('--direction',
                       choices=['out', 'in', 'both'], default='out',
                       help="Follow outbound (default), inbound, or both")
    trace.add_argument('--via',
                       help='Comma-separated relation kinds to follow '
                            '(default: all)')
    trace.add_argument('--limit', default=10,
                       help='Per-node fan-out cap (default 10)')
    cli.commands['entity.trace'] = cmd.graph_trace

    # --- templedb doctor entities / history ---
    doctor_parser = cli.subparsers.add_parser(
        'doctor',
        help='Reconcile checks (Phase 3 groundwork)',
    )
    dsub = doctor_parser.add_subparsers(dest='doctor_subcommand', required=True)
    ent = dsub.add_parser(
        'entities',
        help='Run commuting-diagram invariant checks (persisted to invariant_checks)',
    )
    ent.add_argument(
        '--check', metavar='NAME',
        help='Run one named check instead of all',
    )
    cli.commands['doctor.entities'] = cmd.doctor_entities

    dhist = dsub.add_parser(
        'history',
        help='Show recent invariant check history (drift over time)',
    )
    dhist.add_argument('--check', metavar='NAME',
                       help='Filter to one invariant name')
    dhist.add_argument('--violated-only', action='store_true',
                       help='Only show violations / errors')
    dhist.add_argument('--limit', default=30,
                       help='Max rows (default 30)')
    cli.commands['doctor.history'] = cmd.doctor_history

    # --- templedb report {link, links, confirm, reject} ---
    # Workflow F: Report ↔ Commit first-class span
    report_parser = cli.subparsers.add_parser(
        'report',
        help='Report ↔ Commit links (which reports got implemented)',
    )
    rsub = report_parser.add_subparsers(dest='report_subcommand', required=True)

    link = rsub.add_parser(
        'link',
        help='Manually record a Report ↔ Commit link (confidence=confirmed)',
    )
    link.add_argument('report_path',
                      help='reports/YYYY-MM-DD-HHMM-slug.html')
    link.add_argument('commit',
                      help='Commit hash (prefix ok)')
    link.add_argument('-m', '--message',
                      help='Note explaining the link')
    cli.commands['report.link'] = cmd.report_link

    links = rsub.add_parser(
        'links',
        help='List Report ↔ Commit links',
    )
    links.add_argument('-r', '--report',
                       help='Filter by report path substring')
    links.add_argument('-c', '--commit',
                       help='Filter by commit hash prefix')
    links.add_argument(
        '--confidence',
        choices=['auto-detected', 'confirmed', 'verified', 'rejected'],
        help='Filter by confidence level',
    )
    links.add_argument('--limit', default=50,
                       help='Max rows (default 50)')
    cli.commands['report.links'] = cmd.report_links

    confirm = rsub.add_parser(
        'confirm',
        help='Promote an auto-detected link to confirmed',
    )
    confirm.add_argument('id', help='report_implementations.id')
    cli.commands['report.confirm'] = cmd.report_confirm

    reject = rsub.add_parser(
        'reject',
        help='Mark a link rejected (auto-detection was wrong)',
    )
    reject.add_argument('id', help='report_implementations.id')
    cli.commands['report.reject'] = cmd.report_reject
