#!/usr/bin/env python3
"""`templedb summary` — health at a glance.

One command that aggregates the reconcile-story trio
(ingestion_runs + invariant_checks + reconcile_runs) plus entity
graph state plus handoff inbox into a single scannable output.
Zero new tables; pure read.

Green when everything is fresh and passing. Yellow when things
are stale (ingest > 1h, reconcile > 7d). Red when doctor sees
violations or reconcile shows drift.

Meant for the "am I on top of my system" question that would
otherwise require running four commands and squinting.
"""
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.core import Command
from logger import get_logger

logger = get_logger(__name__)


def _c(text, color):
    """ANSI color helper. Green=32, Yellow=33, Red=31, Muted=90."""
    codes = {'green': 32, 'yellow': 33, 'red': 31, 'muted': 90,
             'accent': 35}
    return f"\033[{codes.get(color, 0)}m{text}\033[0m"


class SummaryCommand(Command):
    """Aggregate health view."""

    # How recent an invariant result has to be before this pane will
    # present it without a date. Matched to the hourly ingest cadence
    # rather than the old flat 24h, which let a 15h-old issue count
    # render exactly like a live one.
    DOCTOR_FRESH_HOURS = 1

    def summary(self, args) -> int:
        from db_utils import query_all, query_one
        print()
        print(_c("═════ TempleDB Summary ═════", 'accent'))
        print()

        # --- Entity graph ---
        e_total = query_one(
            "SELECT COUNT(*) AS n FROM entities"
        )['n']
        r_total = query_one(
            "SELECT COUNT(*) AS n FROM relations"
        )['n']
        e_kinds = query_all(
            """SELECT kind, COUNT(*) AS n FROM entities
                GROUP BY kind ORDER BY n DESC LIMIT 4"""
        )
        top_kinds = ", ".join(f"{r['kind']}={r['n']:,}" for r in e_kinds)
        print(f"  {'Entity graph':<18} "
              f"{_c(f'{e_total:,}', 'green')} entities, "
              f"{_c(f'{r_total:,}', 'green')} relations")
        print(f"  {'':<18} {_c('top: ' + top_kinds + ', ...', 'muted')}")

        # --- Agent fleet ---
        # Deliberately high in the output: of everything `summary` reports,
        # this is the only part where something is actively waiting on a
        # human. `summary` covered every authority except the agents.
        self._print_agent_fleet()

        # --- Ingest freshness ---
        print()
        print(_c("── Ingestion (per adapter) ──", 'accent'))
        # Last successful ingest per adapter
        adapters = query_all(
            """SELECT adapter,
                      MAX(started_at) AS last_run,
                      SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END)
                          AS ok_count,
                      SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END)
                          AS err_count
                 FROM ingestion_runs
                GROUP BY adapter
                ORDER BY last_run DESC"""
        )
        if not adapters:
            print(f"  {_c('(no ingests recorded — run `templedb ingest all`)', 'muted')}")
        else:
            for a in adapters:
                age_hint = self._age_hint(a['last_run'])
                color = 'green' if age_hint[1] == 'ok' \
                    else 'yellow' if age_hint[1] == 'stale' \
                    else 'red'
                print(f"  {a['adapter']:<10} last {age_hint[0]:<14} "
                      f"{_c(a['last_run'] or '(never)', color):<40} "
                      f"{a['ok_count']} ok, "
                      f"{a['err_count']} err")

        # --- Systemd units ---
        # Directly after ingestion because the adapters above are driven
        # by systemd timers: "ingest is stale" and "its timer unit is
        # failing" read in causal order.
        self._print_systemd()

        # --- Failed backup ---
        # Read directly instead of waiting for the next doctor run, and
        # silent when the last backup worked.
        import backup_attempt
        problem = backup_attempt.problem()
        if problem:
            print()
            print(_c("── Backups ──", 'accent'))
            print(f"  {_c('✗', 'red')} {problem}")
            print(f"    {_c('retry: systemctl --user start templedb-backup.service', 'muted')}")

        # --- Doctor invariants ---
        print()
        print(_c("── Doctor invariants (latest results) ──", 'accent'))
        # `ran_at DESC, id DESC`, not `MAX(ran_at)` with bare columns.
        # ran_at has second granularity and a doctor pass writes ~54 rows
        # inside one second, so ties are routine; SQLite does not promise
        # which row's bare `status` comes back from a tied max. This is
        # the tiebreaker doctor_history already uses, and for the same
        # reason — see its comment.
        recorded = query_all(
            """SELECT check_name, status, ran_at, issue_count FROM (
                   SELECT check_name, status, ran_at, issue_count,
                          ROW_NUMBER() OVER (PARTITION BY check_name
                                             ORDER BY ran_at DESC, id DESC) rn
                     FROM invariant_checks)
                WHERE rn = 1
                ORDER BY ran_at DESC"""
        )
        # The roster comes from the code, not from what has ever been
        # recorded. Deriving it from invariant_checks meant a renamed
        # check lingered forever: commit_hash_case_is_unambiguous was
        # replaced by commit_hash_is_canonical, and its last result
        # ('ok', 2026-10-06) was still counted as a passing invariant
        # 67 days later — 52 "tracked" against 51 in code. Worse, the
        # pane dates itself by its OLDEST per-check result, so the ghost
        # pinned "stalest 67d ago" on permanently, and a staleness
        # warning that never clears is read as no warning at all.
        try:
            from cli.commands.entity import EntityCommands
            live = set(EntityCommands().CHECK_NAMES)
        except Exception:
            # Never let the roster lookup break the pane; fall back to
            # the old behaviour, which is wrong in one way rather than
            # absent entirely.
            live = {c['check_name'] for c in recorded}
        checks = [c for c in recorded if c['check_name'] in live]
        retired = [c for c in recorded if c['check_name'] not in live]
        never_run = sorted(live - {c['check_name'] for c in recorded})
        if not checks:
            print(f"  {_c('(no doctor runs — try `templedb doctor entities`)', 'muted')}")
        else:
            # A check that ERRORED is not a check that failed — it did
            # not run at all, and its issue_count is meaningless. Counting
            # and rendering the two the same way is how a check that had
            # been dead for days kept displaying a stale "389 issue(s)"
            # from its last successful run.
            errored = [c for c in checks if c['status'] == 'error']
            violated = [c for c in checks if c['status'] not in ('ok', 'error')]
            summary_color = 'green' if not violated and not errored else 'red'
            counts = f'{len(violated)} violated'
            if errored:
                counts += f', {len(errored)} could not run'
            # Nothing schedules `doctor entities` — there are timers for
            # ingest, reconcile and backup, but not this. So the pane
            # shows whatever the last MANUAL run produced, and the
            # header "(latest results)" reads as live when it is not.
            # On 2026-09-25 it claimed 32 expired sessions against a
            # true count of 1, from a run 15h earlier. Dating the pane
            # as a whole is what makes the missing schedule visible.
            # The OLDEST of the per-check latest results, not the
            # newest: `--check X` persists only X, so a single check run
            # a minute ago would otherwise let the header claim the
            # whole pane is current. The pane is only as fresh as its
            # stalest check.
            oldest = min((c['ran_at'] for c in checks if c['ran_at']),
                         default=None)
            oldest_age, oldest_fresh = self._age_hint(
                oldest, threshold_hours=self.DOCTOR_FRESH_HOURS)
            stale_note = ''
            if oldest_fresh != 'ok':
                stale_note = _c(f"  — stalest {oldest_age}, "
                                f"re-run `templedb doctor entities`",
                                'yellow')
            # `len(live)`, not `len(checks)`: a check that exists but has
            # never been recorded is tracked and unmeasured, and saying
            # "51 tracked" while only showing 48 results would be the
            # same omission in the other direction.
            print(f"  {_c(f'{len(live)} invariants tracked; ', 'muted')}"
                  f"{_c(counts, summary_color)}{stale_note}")
            if never_run:
                print(f"  {_c(f'{len(never_run)} never run: ' + ', '.join(never_run[:3]) + (' …' if len(never_run) > 3 else ''), 'yellow')}")
            if retired:
                # Named, not hidden. The rows are real history; they are
                # just not evidence about a property that still exists.
                print(f"  {_c(f'{len(retired)} retired check(s) still in '
                              f'invariant_checks: '
                              + ', '.join(c['check_name'] for c in retired[:3]),
                              'muted')}")

            # Show problems first. The previous `checks[:3]` sliced the
            # list by recency, so a violated check could be hidden behind
            # three checks that merely ran later.
            spotlight = (errored + violated)[:3] or checks[:3]
            for c in spotlight:
                if c['status'] == 'ok':
                    marker, marker_col, detail = '✓', 'green', 'OK'
                elif c['status'] == 'error':
                    marker, marker_col = '!', 'yellow'
                    detail = 'could not run (see `templedb doctor entities`)'
                else:
                    marker, marker_col = '✗', 'red'
                    detail = f"{c['issue_count']} issue(s)"
                # Per-check age too, not just the pane's: `doctor
                # entities --check X` persists only X, so one fresh
                # check can sit beside nineteen that are a day old.
                # The old 24h threshold hid exactly that.
                age_str, freshness = self._age_hint(
                    c['ran_at'], threshold_hours=self.DOCTOR_FRESH_HOURS)
                age = '' if freshness == 'ok' else f"  ({age_str})"
                print(f"    {_c(marker, marker_col)} {c['check_name']:<45} "
                      f"{detail}{_c(age, 'muted')}")
            if len(errored) + len(violated) > 3:
                more = len(errored) + len(violated) - 3
                print(f"    {_c(f'... and {more} more — `templedb doctor entities`', 'muted')}")

        self._print_reconciliations()

        # --- Reconcile per machine ---
        print()
        print(_c("── Reconcile (per fleet machine) ──", 'accent'))
        machines = query_all(
            """SELECT fm.machine_name,
                      fm.last_deployed_at,
                      MAX(rr.ran_at) AS last_run,
                      (SELECT status FROM reconcile_runs rr2
                        WHERE rr2.machine_name = fm.machine_name
                        ORDER BY rr2.ran_at DESC LIMIT 1) AS last_status
                 FROM fleet_machines fm
                 LEFT JOIN reconcile_runs rr
                   ON rr.machine_name = fm.machine_name
                GROUP BY fm.machine_name
                ORDER BY fm.machine_name"""
        )
        if not machines:
            print(f"  {_c('(no fleet_machines registered)', 'muted')}")
        else:
            # Split deployed-via-templedb from never-deployed. Only
            # the deployed set has a meaningful reconcile baseline.
            deployed = [m for m in machines if m['last_deployed_at']]
            undeployed = [m for m in machines if not m['last_deployed_at']]
            for m in deployed:
                if not m['last_run']:
                    print(f"  {_c('?', 'yellow')} {m['machine_name']:<20} "
                          f"{_c('never reconciled', 'yellow')}")
                    continue
                age_hint = self._age_hint(m['last_run'],
                                          threshold_hours=168)
                col = ('green' if m['last_status'] == 'ok'
                       else 'red' if m['last_status'] == 'drift'
                       else 'muted' if m['last_status'] == 'no_baseline'
                       else 'yellow')
                marker = ('✓' if m['last_status'] == 'ok'
                          else '✗' if m['last_status'] == 'drift'
                          else '·' if m['last_status'] == 'no_baseline'
                          else '?')
                label = ('reachable, no baseline'
                         if m['last_status'] == 'no_baseline'
                         else m['last_status'] or '?')
                print(f"  {_c(marker, col)} {m['machine_name']:<20} "
                      f"last {age_hint[0]:<14} "
                      f"{_c(label, col)}")
            if undeployed:
                names = ', '.join(m['machine_name'] for m in undeployed)
                muted_line = _c(
                    f"({len(undeployed)} never deployed via templedb, "
                    f"skipped: {names})", 'muted')
                print(f"  {muted_line}")

        # --- Python hygiene (dead imports) ---
        print()
        print(_c("── Python hygiene ──", 'accent'))
        # Total File→imports→File edges scoped to slugs with any calls
        # so we don't bloat the summary with never-ingested projects.
        hygiene_rows = query_all(
            """
            WITH imports AS (
              SELECT
                substr(fe.external_ref, 1,
                       instr(fe.external_ref, '/') - 1) AS slug,
                fe.id AS from_id, te.id AS to_id
              FROM relations r
              JOIN entities fe ON fe.id = r.from_entity_id
              JOIN entities te ON te.id = r.to_entity_id
              WHERE r.kind = 'imports'
                AND fe.kind = 'File'
                AND te.kind = 'File'
            ),
            bridges AS (
              SELECT imp.slug, imp.from_id, imp.to_id,
                     SUM(CASE WHEN dr_to.id IS NOT NULL
                              THEN 1 ELSE 0 END) AS bridge_count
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
                AND dr_to.to_entity_id = tsym.id
              GROUP BY imp.slug, imp.from_id, imp.to_id
            )
            SELECT slug,
                   COUNT(*) AS total_imports,
                   SUM(CASE WHEN bridge_count = 0 THEN 1 ELSE 0 END)
                       AS dead_candidates
              FROM bridges
             GROUP BY slug
             HAVING total_imports > 0
             ORDER BY dead_candidates DESC, total_imports DESC
             LIMIT 5
            """
        )
        if not hygiene_rows:
            no_py = _c(
                '(no python imports observed — '
                'run `templedb ingest python`)', 'muted')
            print(f"  {no_py}")
        else:
            for row in hygiene_rows:
                pct = (100.0 * row['dead_candidates']
                       / row['total_imports']) if row['total_imports'] else 0
                col = ('green' if pct < 10 else
                       'yellow' if pct < 30 else 'red')
                dead_str = _c(f"{row['dead_candidates']:>3}", col)
                pct_str = _c(f"{pct:.0f}%", col)
                print(f"  {row['slug']:<28} "
                      f"{dead_str}"
                      f"/{row['total_imports']:<4} candidate dead "
                      f"({pct_str})")
            hint = _c(
                'detail: templedb entity dead-imports --slug <slug>',
                'muted')
            print(f"  {hint}")

        # --- Handoff inbox ---
        print()
        print(_c("── Handoff inbox ──", 'accent'))
        sid = (os.environ.get('TEMPLEDB_SESSION_ID')
               or f"{socket.gethostname()}-{os.getppid()}")
        direct = query_one(
            """SELECT COUNT(*) AS n FROM handoff_notes
                WHERE to_session = ? AND acked_at IS NULL""",
            (sid,),
        )['n']
        broadcast = query_one(
            """SELECT COUNT(*) AS n FROM handoff_notes
                WHERE to_session IS NULL AND to_topic IS NULL
                  AND acked_at IS NULL"""
        )['n']
        if direct == 0 and broadcast == 0:
            print(f"  {_c('(no unacked handoffs for this session)', 'muted')}")
        else:
            if direct:
                print(f"  {_c(str(direct), 'yellow')} unacked note(s) for "
                      f"session {sid}")
            if broadcast:
                print(f"  {_c(str(broadcast), 'yellow')} unacked "
                      f"broadcast(s)")
            print(f"  {_c('view: templedb handoff list --for ' + sid, 'muted')}")

        print()
        return 0

    # An open reconciliation is a discrepancy someone said they would
    # deal with. The point of surfacing it here is the idle column: a
    # violated invariant that has been red for nine days is invisible in
    # the pane above, because that pane only reports the latest result.
    # This one reports whether anybody is acting on it.
    RECONCILE_STALE_DAYS = 7

    # How many project rows the fleet pane shows before collapsing the
    # tail into a count. Projects with nothing waiting sort last, so the
    # cut only ever hides quiet ones.
    FLEET_MAX_ROWS = 6

    def _print_agent_fleet(self):
        """Per-project fleet rollup: which project needs you, not which
        session. Degrades silently if the agent tables are absent, the
        way `_print_reconciliations` does."""
        try:
            from agent import store as _astore
            rollup = _astore.fleet_rollup()
        except Exception:
            return      # agent tables absent — say nothing

        print()
        print(_c("── Agent fleet (per project) ──", 'accent'))
        if not rollup:
            print(f"  {_c('(no agent sessions)', 'muted')}")
            return

        waiting = sum(a["needs_you"] for a in rollup)
        stalled = sum(a["stalled"] for a in rollup)
        head = (f"{waiting} session(s) waiting on you"
                if waiting else "nothing waiting on you")
        extra = f", {stalled} stalled" if stalled else ""
        print(f"  {_c(head, 'yellow' if waiting else 'green')}"
              f"{_c(extra, 'red') if stalled else ''}")

        shown = [a for a in rollup if a["needs_you"] or a["stalled"]
                 or a["attention"]][:self.FLEET_MAX_ROWS]
        if not shown:
            shown = rollup[:self.FLEET_MAX_ROWS]

        for a in shown:
            bits = []
            if a["needs_you"]:
                bits.append(_c(f"{a['needs_you']} needs you", 'yellow'))
            if a["stalled"]:
                bits.append(_c(f"{a['stalled']} stalled", 'red'))
            if a["attention"]:
                bits.append(_c(f"{a['attention']} attention", 'red'))
            if a["working"]:
                bits.append(_c(f"{a['working']} working", 'green'))
            if a["resumable"]:
                bits.append(f"{a['resumable']} resumable")
            if not bits:
                bits.append(_c(f"{a['idle']} idle", 'muted'))

            wait = ""
            if a["oldest_wait"]:
                wait = _c(f"  oldest {_astore._humanize_age(a['oldest_wait'])}",
                          'muted')
            print(f"  {a['slug']:<20} {', '.join(bits)}{wait}")

            debt = []
            if a["todos_open"]:
                debt.append(f"{a['todos_open']} open todo(s)")
            if a["expired_asks"]:
                debt.append(f"{a['expired_asks']} ask(s) expired unanswered")
            if debt:
                print(f"  {'':<20} {_c(' · '.join(debt), 'muted')}")

        hidden = len(rollup) - len(shown)
        if hidden > 0:
            print(f"  {_c(f'... {hidden} quieter project(s)', 'muted')}")
        print(f"  {_c('detail: templedb ai agent fleet', 'muted')}")

    def _print_reconciliations(self, max_rows=4):
        try:
            from services import reconciliation_service as svc
            counts = svc.counts()
            rows = svc.listing(live_only=True, limit=50)
        except Exception:
            return      # table absent (DB one migration behind) — say nothing
        if not rows and not any(counts.get(k) for k in
                                ('open', 'in_progress', 'accepted')):
            return
        print()
        print(_c("── Reconciliations (discrepancies being worked on) ──",
                 'accent'))
        open_n = counts.get('open', 0)
        prog_n = counts.get('in_progress', 0)
        acc_n = counts.get('accepted', 0)
        review_n = counts.get('review_due', 0)
        head = (f"{open_n} open, {prog_n} in progress, {acc_n} accepted")
        colour = 'red' if open_n else ('yellow' if prog_n else 'green')
        extra = ''
        if review_n:
            extra = _c(f"  — {review_n} acceptance(s) past their review date",
                       'yellow')
        print(f"  {_c(head, colour)}{extra}")

        stale = [r for r in rows
                 if r['status'] in ('open', 'in_progress')
                 and (r['days_since_observed'] or 0) >= self.RECONCILE_STALE_DAYS]
        if stale:
            print(f"  {_c(f'{len(stale)} untouched for '
                          f'{self.RECONCILE_STALE_DAYS}+ days', 'red')}")
        for r in (stale or rows)[:max_rows]:
            marker = '!' if r['status'] == 'open' else '~'
            col = 'red' if r['status'] == 'open' else 'yellow'
            owner = f"  {r['owner']}" if r.get('owner') else ''
            print(f"    {_c(marker, col)} {r['kind']}/{r['subject_ref'][:40]:<40}"
                  f" {r['item_count']:>4} item(s), idle "
                  f"{r['days_since_observed']}d{_c(owner, 'muted')}")
        if len(rows) > max_rows:
            print(f"    {_c(f'... {len(rows) - max_rows} more — '
                            f'`templedb reconcile list`', 'muted')}")

    def _print_systemd(self, max_rows=6):
        """Failed and crash-looping units.

        The only pane here that reads something outside the database.
        Three units were failing on this machine when it was written and
        no TempleDB surface mentioned any of them.
        """
        from services.systemd_health import collect

        print()
        print(_c("── Systemd units ──", 'accent'))
        health = collect()

        if not health.available:
            scopes = ', '.join(health.unreachable) or 'none'
            print(f"  {_c(f'(systemd unreachable: {scopes})', 'muted')}")
            return

        if health.unreachable:
            # Say which scope went unread rather than implying the clean
            # result covers everything.
            scopes = ', '.join(health.unreachable)
            print(f"  {_c(f'({scopes} scope unreachable — not checked)', 'yellow')}")

        if health.healthy:
            scanned = ', '.join(f"{n} {scope}"
                                for scope, n in sorted(health.totals.items()))
            print(f"  {_c('✓', 'green')} no failed or looping units "
                  f"{_c(f'({scanned} scanned)', 'muted')}")
            return

        counts = []
        if health.failed:
            counts.append(f"{len(health.failed)} failed")
        if health.looping:
            counts.append(f"{len(health.looping)} restart-looping")
        print(f"  {_c(', '.join(counts), 'red')}")

        width = max(len(u.unit) for u in health.units[:max_rows])
        for u in health.units[:max_rows]:
            if u.state == 'failed':
                marker, detail = '✗', f"failed ({u.result or 'unknown'})"
                age = u.failed_for()
                if age is not None:
                    detail += f" {self._duration(age)}"
            else:
                # NRestarts, not a timestamp: every restart rewrites the
                # unit's timestamps, so a loop running since May still
                # reads as five seconds old.
                marker = '↻'
                detail = f"restart loop — {u.restarts:,} restarts"
            # Pad before colouring: the ANSI codes are characters as far
            # as f-string width is concerned, so padding the coloured
            # string mis-aligns every column by the escape length.
            scope = _c(f"{u.scope:<6}", 'muted')
            print(f"    {_c(marker, 'red')} {u.unit:<{width}} "
                  f"{scope} {detail}")

        if len(health.units) > max_rows:
            more = len(health.units) - max_rows
            print(f"    {_c(f'... and {more} more — `systemctl --failed`', 'muted')}")
        print(f"  {_c('detail: ' + health.units[0].status_cmd, 'muted')}")

    @staticmethod
    def _duration(seconds):
        """Coarse human duration, e.g. 'for 3d'."""
        if seconds < 3600:
            return f"for {int(seconds // 60)}min"
        if seconds < 86400:
            return f"for {int(seconds // 3600)}h"
        return f"for {int(seconds // 86400)}d"

    def _age_hint(self, ts, threshold_hours=1):
        """Return (age_string, freshness_class) where class is
        'ok' | 'stale' | 'ancient' | 'never'."""
        if not ts:
            return ('never', 'never')
        from db_utils import query_one
        row = query_one(
            "SELECT (julianday('now') - julianday(?)) * 24 AS hours",
            (ts,),
        )
        hours = row['hours'] if row else None
        if hours is None:
            return ('unknown', 'stale')
        if hours < 1:
            return (f"{int(hours * 60)}min ago", 'ok')
        if hours < threshold_hours:
            return (f"{int(hours)}h ago", 'ok')
        if hours < threshold_hours * 24:
            return (f"{int(hours)}h ago", 'stale')
        return (f"{int(hours / 24)}d ago", 'ancient')


def register(cli):
    cmd = SummaryCommand()
    cli.register_command(
        'summary', cmd.summary,
        help_text='Health at a glance — ingest, doctor, reconcile, handoff'
    )
    cli.commands['summary'] = cmd.summary
