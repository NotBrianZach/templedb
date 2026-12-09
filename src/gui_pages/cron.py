"""TempleDB GUI — Cron (the autonomous task queue drained by `ai agent tick`).

`agent_tasks` was the one scheduler surface with no page. The CLI has
`ai agent task list/show/update/enable/disable`, but none of them answer
the question that actually matters on a laptop: *what is this costing me,
and when is it running?* A row's `cadence_sec` says how often a task is
due; it says nothing about the fact that a 6-hourly task whose runs
average 57 minutes is resident a third of the day, or that 87% of that
runtime lands in waking hours and competes with the browser for 15 GB of
RAM. So this page joins the queue to its own history — `agent_runs` for
duration and crash rate, `agent_work_log` for cost and turns — and puts
the hour-of-day load profile on screen next to the enable toggles.

Runs are attributed to tasks through `agent_sessions.title`, which the
tick writes as `task:<name>`. There is no task_id on the session row;
`agent_tasks.last_session_id` only remembers the most recent one, so the
title is the only thing that reaches the whole history. Renaming a task
through `ai agent task update --name` therefore orphans its past runs
from this page — the rows survive, they just stop joining.

Routes:
  GET  /cron                      Queue + load profile + spend
  GET  /cron/{task}               One task: prompt, run history, edit form
  POST /cron/{task}/enable        -> ai agent task enable   (also: due now)
  POST /cron/{task}/disable       -> ai agent task disable
  POST /cron/{task}/update        -> ai agent task update   (cadence/timeout/notify)

Every mutation shells out to the CLI rather than writing `agent_tasks`
directly, so the validation and the `updated_at` bump live in one place.
"""
import html
import sys
from pathlib import Path

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse

sys.path.insert(0, str(Path(__file__).parent.parent))
from db_utils import query_all, query_one

from gui_helpers import _base, _msg, _run, _search_bar

router = APIRouter()


# Hours (local) treated as "you are probably at the keyboard". Used only
# to split the load profile into two numbers; the agent does not consult
# it when scheduling.
WAKING_START, WAKING_END = 7, 23

_STATUS_COLOR = {
    "completed": "#3ea866",
    "failed": "#e94560",
    "timeout": "#d08a40",
    "interrupted": "#a06060",
    "cancelled": "#808080",
    "running": "#7ec7ff",
}


def _pill(text: str, color: str = "#8080a0") -> str:
    return (
        f'<span style="display:inline-block;padding:0 6px;border-radius:3px;'
        f'font-size:0.7rem;font-weight:600;color:{color};border:1px solid {color};'
        f'background:transparent">{html.escape(text)}</span>'
    )


def _status_pill(status: str) -> str:
    if not status:
        return '<span class="muted">—</span>'
    return _pill(status, _STATUS_COLOR.get(status.lower(), "#8080a0"))


def _mono(text: str) -> str:
    return f'<span style="font-family:ui-monospace,monospace">{html.escape(str(text))}</span>'


def _fmt_cadence(sec) -> str:
    """Cadence is measured from when a run FINISHES, not when it starts —
    so a 6h cadence on a 1h task is a 7h period, not 6."""
    if not sec:
        return '<span class="muted">once</span>'
    if sec % 86400 == 0:
        n = sec // 86400
        return _mono("daily" if n == 1 else f"{n}d")
    if sec % 3600 == 0:
        n = sec // 3600
        return _mono("hourly" if n == 1 else f"{n}h")
    return _mono(f"{sec}s")


def _fmt_minutes(m) -> str:
    if m is None:
        return '<span class="muted">—</span>'
    if m < 60:
        return _mono(f"{m:.0f}m")
    return _mono(f"{m / 60:.1f}h")


def _fmt_dollars(v) -> str:
    if not v:
        return '<span class="muted">—</span>'
    if v >= 100:
        return f'<span style="font-family:ui-monospace,monospace;color:#e94560">${v:,.0f}</span>'
    if v >= 10:
        return f'<span style="font-family:ui-monospace,monospace;color:#d08a40">${v:,.2f}</span>'
    return _mono(f"${v:,.2f}")


def _stat_card(label: str, value: str, note: str = "") -> str:
    note_html = f'<div class="stat-note">{note}</div>' if note else ""
    return (
        f'<div class="stat-card"><div class="stat-label">{html.escape(label)}</div>'
        f'<div class="stat-value">{value}</div>{note_html}</div>'
    )


def _run_stats(days: int) -> dict:
    """Per-task run history, keyed by task name.

    Honest durations come from `status='completed'` only. A crashed run's
    `completed_at` is stamped by the next tick's stale-claim sweep, not by
    the process dying, so an interrupted row can read as 21 hours long
    when the machine was asleep for 20 of them. Those rows are counted
    for the crash rate and excluded from every duration average.
    """
    rows = query_all(
        """
        SELECT substr(s.title, 6) AS task,
               COUNT(*)                                   AS runs,
               SUM(r.status = 'completed')                AS ok,
               SUM(r.status NOT IN ('completed', 'running')) AS bad,
               AVG(CASE WHEN r.status = 'completed'
                        THEN (julianday(r.completed_at) - julianday(r.started_at)) * 1440 END) AS avg_min,
               MAX(CASE WHEN r.status = 'completed'
                        THEN (julianday(r.completed_at) - julianday(r.started_at)) * 1440 END) AS max_min,
               SUM(CASE WHEN r.status = 'completed'
                        THEN (julianday(r.completed_at) - julianday(r.started_at)) * 1440 END) AS total_min
          FROM agent_runs r
          JOIN agent_sessions s ON s.id = r.session_id
         WHERE s.title LIKE 'task:%'
           AND r.started_at >= datetime('now', ?)
         GROUP BY 1
        """,
        (f"-{days} days",),
    )
    return {r["task"]: dict(r) for r in rows}


def _cost_stats(days: int) -> dict:
    rows = query_all(
        """
        SELECT substr(s.title, 6) AS task,
               SUM(w.cost_usd)     AS usd,
               SUM(w.num_turns)    AS turns,
               SUM(w.output_tokens) AS out_tok,
               COUNT(*)            AS entries
          FROM agent_work_log w
          JOIN agent_sessions s ON s.id = w.session_id
         WHERE s.title LIKE 'task:%'
           AND w.created_at >= datetime('now', ?)
         GROUP BY 1
        """,
        (f"-{days} days",),
    )
    return {r["task"]: dict(r) for r in rows}


def _load_profile(days: int) -> list[dict]:
    """Completed-run minutes bucketed by LOCAL hour of day.

    `started_at` is UTC. SQLite's `localtime` modifier reads the host
    zone, which is the right one here: the whole point of the bucket is
    whether the run collided with the person using the machine.
    """
    rows = query_all(
        """
        SELECT CAST(strftime('%H', datetime(r.started_at, 'localtime')) AS INTEGER) AS hour,
               COUNT(*) AS runs,
               SUM((julianday(r.completed_at) - julianday(r.started_at)) * 1440) AS minutes
          FROM agent_runs r
          JOIN agent_sessions s ON s.id = r.session_id
         WHERE s.title LIKE 'task:%'
           AND r.status = 'completed'
           AND r.started_at >= datetime('now', ?)
         GROUP BY 1 ORDER BY 1
        """,
        (f"-{days} days",),
    )
    by_hour = {r["hour"]: dict(r) for r in rows}
    return [by_hour.get(h, {"hour": h, "runs": 0, "minutes": 0}) for h in range(24)]


def _load_profile_html(profile: list[dict]) -> str:
    """A 24-bar column chart, inline. No chart library — the GUI has no
    bundler and one <div> per hour is enough for a shape."""
    peak = max((p["minutes"] or 0) for p in profile) or 1
    bars = ""
    for p in profile:
        h = p["hour"]
        mins = p["minutes"] or 0
        pct = max(2, round(100 * mins / peak))
        waking = WAKING_START <= h < WAKING_END
        color = "#e94560" if waking else "#3a6ea8"
        label = f"{h:02d}:00 — {mins:.0f} agent-min, {p['runs']} runs"
        bars += (
            f'<div class="lp-col" title="{html.escape(label)}">'
            f'<div class="lp-bar" style="height:{pct}%;background:{color}"></div>'
            f'<div class="lp-h">{h:02d}</div></div>'
        )
    return f'<div class="lp">{bars}</div>'


def _show_props(unit: str, *props: str) -> dict:
    import subprocess
    args = ["systemctl", "--user", "show", unit]
    for p in props:
        args += ["-p", p]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v.strip()
    return out


def _tick_timer() -> tuple[str, str]:
    """State and next fire of the systemd timer that drains the queue.
    The queue is inert without it, and a page showing nine enabled tasks
    beside a dead timer would be lying by omission.

    An OnCalendar timer reports an EMPTY NextElapseUSecRealtime while its
    service is still running — systemd does not schedule the next elapse
    until the current activation finishes. Reading that as "no next fire"
    renders a dash at exactly the moment the most interesting thing is
    happening, so the service's own state is what fills the gap.
    """
    timer = _show_props(
        "templedb-agent-tick.timer",
        "ActiveState", "NextElapseUSecRealtime", "LastTriggerUSec",
    )
    if not timer:
        return "unknown", ""
    state = timer.get("ActiveState", "unknown")
    nxt = timer.get("NextElapseUSecRealtime", "")
    if not nxt:
        svc = _show_props("templedb-agent-tick.service", "ActiveState")
        if svc.get("ActiveState") in ("active", "activating", "reloading"):
            return state, "tick running now"
        last = timer.get("LastTriggerUSec", "")
        return state, (f"last {last}" if last else "")
    return state, nxt


@router.get("/cron", response_class=HTMLResponse)
def cron_page(days: int = 14, show: str = "all", msg: str = "", ok: int = 1):
    tasks = [dict(t) for t in query_all(
        "SELECT * FROM agent_tasks ORDER BY enabled DESC, name", ()
    )]
    runs = _run_stats(days)
    costs = _cost_stats(days)
    profile = _load_profile(min(days * 2, 30))
    now_utc = query_one("SELECT datetime('now') AS t", ())["t"]

    if show == "enabled":
        tasks = [t for t in tasks if t["enabled"]]
    elif show == "disabled":
        tasks = [t for t in tasks if not t["enabled"]]

    rows = []
    for t in tasks:
        name = t["name"]
        rs = runs.get(name, {})
        cs = costs.get(name, {})
        enabled = bool(t["enabled"])

        link = f'<a href="/cron/{html.escape(name)}">{html.escape(name)}</a>'
        if t["claimed_at"]:
            link += " " + _pill("running", "#7ec7ff")

        # "Due" is a deliberate three-way: a NULL next_run_at means due
        # now (that is how `task enable` arms a task), a past timestamp
        # means the tick has not reached it yet, and a future one is a
        # real wait.
        if not enabled:
            due = '<span class="muted">—</span>'
        elif t["next_run_at"] is None:
            due = _pill("now", "#3ea866")
        else:
            due = _mono(t["next_run_at"][5:16])
            # Both sides are SQLite's 'YYYY-MM-DD HH:MM:SS' in UTC, so a
            # string compare is the same comparison the scheduler makes.
            if t["next_run_at"] < now_utc:
                due += " " + _pill("overdue", "#d08a40")

        total_min = rs.get("total_min") or 0
        per_day_html = _fmt_minutes(total_min / days) if total_min else '<span class="muted">—</span>'
        bad = rs.get("bad") or 0
        n = rs.get("runs") or 0
        crash = f'{100 * bad / n:.0f}%' if n else "—"
        crash_html = (
            f'<span style="color:#e94560">{crash}</span>' if n and bad / n > 0.2
            else f'<span class="muted">{crash}</span>'
        )

        toggle = (
            f'<button hx-post="/cron/{html.escape(name)}/disable" hx-target="body" '
            f'style="font-size:0.72rem;padding:0.15rem 0.4rem">disable</button>'
            if enabled else
            f'<button hx-post="/cron/{html.escape(name)}/enable" hx-target="body" '
            f'style="font-size:0.72rem;padding:0.15rem 0.4rem">enable</button>'
        )

        rows.append(
            "<tr>"
            f"<td>{link}</td>"
            f'<td><span class="muted" style="font-size:0.78rem">{html.escape(t["project_slug"] or "—")}</span></td>'
            f'<td>{_pill(t["policy"], "#d08a40" if t["policy"] != "readonly" else "#8080a0")}</td>'
            f'<td>{_fmt_cadence(t["cadence_sec"])}</td>'
            f'<td>{_mono(str(t["max_runtime_sec"] // 60) + "m")}</td>'
            f"<td>{due}</td>"
            f'<td>{_status_pill(t["last_status"] or "")}</td>'
            f'<td>{_fmt_minutes(rs.get("avg_min"))}</td>'
            f"<td>{per_day_html}</td>"
            f"<td>{crash_html}</td>"
            f'<td>{_fmt_dollars(cs.get("usd"))}</td>'
            f"<td>{toggle}</td>"
            "</tr>"
        )

    table = (
        '<table id="cron-table"><thead><tr>'
        + "".join(
            f'<th onclick="sortTable(this)" style="cursor:pointer;user-select:none" title="{html.escape(tip)}">'
            f'{html.escape(h)} <span style="font-size:0.65rem;color:#404060">⇅</span></th>'
            for h, tip in [
                ("Task", "Click the name for prompt and run history"),
                ("Project", ""),
                ("Policy", "What the task may do"),
                ("Cadence", "Measured from when a run finishes, not when it starts"),
                ("Limit", "max_runtime_sec — enforced by the tick wrapper, checked per firing"),
                ("Due", ""),
                ("Last", ""),
                ("Avg run", "Completed runs only; crashed rows have a swept completed_at"),
                ("Per day", f"Agent runtime per day over {days}d"),
                ("Crash", "Share of runs that did not complete"),
                (f"${days}d", f"agent_work_log.cost_usd over {days}d"),
                ("", ""),
            ]
        )
        + "</tr></thead><tbody>"
        + ("".join(rows) or '<tr><td colspan="12" class="muted">No tasks.</td></tr>')
        + "</tbody></table>"
    )

    # ── Headline numbers ──
    enabled_n = sum(1 for t in tasks if t["enabled"])
    total_usd = sum((c.get("usd") or 0) for c in costs.values())
    total_min = sum((r.get("total_min") or 0) for r in runs.values())
    all_runs = sum((r.get("runs") or 0) for r in runs.values())
    all_bad = sum((r.get("bad") or 0) for r in runs.values())
    waking_min = sum(
        (p["minutes"] or 0) for p in profile if WAKING_START <= p["hour"] < WAKING_END
    )
    profile_min = sum((p["minutes"] or 0) for p in profile) or 1
    duty = 100 * (total_min / days) / 1440

    timer_state, timer_next = _tick_timer()
    timer_value = (
        _pill(timer_state, "#3ea866" if timer_state == "active" else "#e94560")
    )

    cards = "".join([
        _stat_card("Enabled", f"{enabled_n}", f"of {len(tasks)} tasks"),
        _stat_card("Runtime", f"{total_min / days / 60:.1f}h", f"per day, {days}d avg"),
        _stat_card("Duty cycle", f"{duty:.0f}%", "of wall clock"),
        _stat_card("Spend", f"${total_usd:,.0f}", f"over {days}d"),
        _stat_card(
            "Crashed", f"{100 * all_bad / all_runs:.0f}%" if all_runs else "—",
            f"{all_bad} of {all_runs} runs",
        ),
        _stat_card("Waking hours", f"{100 * waking_min / profile_min:.0f}%",
                   f"of runtime, {WAKING_START:02d}–{WAKING_END:02d} local"),
        _stat_card("Tick timer", timer_value,
                   html.escape(timer_next[:28]) if timer_next else "—"),
    ])

    day_tabs = "".join(
        f'<a href="/cron?days={d}&show={html.escape(show)}" class="tab{" active" if days == d else ""}">{d}d</a>'
        for d in (7, 14, 30)
    )
    show_tabs = "".join(
        f'<a href="/cron?days={days}&show={s}" class="tab{" active" if show == s else ""}">{s.title()}</a>'
        for s in ("all", "enabled", "disabled")
    )

    banner = _msg(msg, bool(ok)) if msg else ""

    styles = """
    <style>
      .stat-cards { display:flex; gap:0.6rem; flex-wrap:wrap; margin-bottom:1.2rem; }
      .stat-card { background:#13131f; border:1px solid #1e1e3a; border-radius:5px;
                   padding:0.6rem 0.9rem; min-width:8rem; }
      .stat-card .stat-label { color:#8080a0; font-size:0.75rem; text-transform:uppercase;
                               letter-spacing:0.5px; margin-bottom:0.15rem; }
      .stat-card .stat-value { color:#d0d0e8; font-size:1.15rem; font-weight:600;
                               font-family:ui-monospace,monospace; }
      .stat-card .stat-note { color:#606080; font-size:0.7rem; margin-top:0.1rem; }
      #cron-table { border-collapse:collapse; width:100%; font-size:0.83rem; }
      #cron-table th { text-align:left; color:#8080a0; font-weight:500;
                       padding:0.35rem 0.55rem; border-bottom:1px solid #1e1e3a; white-space:nowrap; }
      #cron-table td { padding:0.45rem 0.55rem; border-bottom:1px solid #1e1e3a; white-space:nowrap; }
      #cron-table tr:hover { background:#13131f; }
      #cron-table a { color:#7ec7ff; text-decoration:none; }
      #cron-table a:hover { text-decoration:underline; }
      .lp { display:flex; align-items:flex-end; gap:2px; height:90px; margin:0.5rem 0 1.2rem; }
      .lp-col { flex:1; display:flex; flex-direction:column; justify-content:flex-end;
                align-items:center; height:100%; }
      .lp-bar { width:100%; border-radius:2px 2px 0 0; min-height:2px; }
      .lp-h { color:#505070; font-size:0.6rem; margin-top:2px; }
    </style>
    """

    body = f"""
{styles}
<h2>Cron — autonomous task queue</h2>
{banner}
<div class="stat-cards">{cards}</div>

<h3>When the work lands <span class="muted" style="font-weight:400;font-size:0.78rem">
  — completed-run minutes by local hour, last {min(days * 2, 30)} days.
  Red is {WAKING_START:02d}:00–{WAKING_END:02d}:00, when the machine is probably yours.</span></h3>
{_load_profile_html(profile)}

<div style="display:flex;gap:1rem;align-items:center;margin-bottom:1rem;flex-wrap:wrap">
  <div class="tabs" style="margin-bottom:0;border-bottom:none">{day_tabs}</div>
  <div class="tabs" style="margin-bottom:0;border-bottom:none">{show_tabs}</div>
</div>
{_search_bar("cron-table", placeholder="Filter tasks…")}
{table}
<p class="muted" style="font-size:0.78rem;margin-top:0.8rem">
  Runs are matched to tasks by <code>agent_sessions.title = 'task:&lt;name&gt;'</code>, so a
  renamed task starts its history over. Cadence counts from the end of a run, so period =
  cadence + run length. The queue only moves when <code>templedb-agent-tick.timer</code> fires.
</p>
"""
    return _base("Cron", body, "cron")


@router.get("/cron/{task}", response_class=HTMLResponse)
def cron_task_detail(task: str, limit: int = 30, msg: str = "", ok: int = 1):
    row = query_one(
        "SELECT * FROM agent_tasks WHERE name = ? OR id = ?", (task, task)
    )
    if not row:
        return _base("Cron", f"<h2>Cron</h2>{_msg(f'No task {task!r}.', False)}", "cron")
    t = dict(row)
    name = t["name"]

    history = [dict(r) for r in query_all(
        """
        SELECT r.id, r.status, r.started_at, r.completed_at, r.error_text,
               s.id AS session_id,
               (julianday(r.completed_at) - julianday(r.started_at)) * 1440 AS minutes,
               (SELECT SUM(w.cost_usd) FROM agent_work_log w WHERE w.run_id = r.id) AS usd,
               (SELECT SUM(w.num_turns) FROM agent_work_log w WHERE w.run_id = r.id) AS turns
          FROM agent_runs r
          JOIN agent_sessions s ON s.id = r.session_id
         WHERE s.title = ?
         ORDER BY r.id DESC LIMIT ?
        """,
        (f"task:{name}", limit),
    )]

    hist_rows = ""
    for h in history:
        # A swept completed_at makes an interrupted run's duration
        # meaningless, so it is shown struck through rather than hidden —
        # the number is in the table and it is wrong.
        dur = _fmt_minutes(h["minutes"])
        if h["status"] != "completed" and h["minutes"]:
            dur = (f'<span style="text-decoration:line-through;color:#606080" '
                   f'title="completed_at was stamped by the stale-claim sweep, not by the process exiting">'
                   f'{h["minutes"]:.0f}m</span>')
        err = ""
        if h["error_text"]:
            err = (f'<div class="muted" style="font-size:0.72rem;max-width:40rem;'
                   f'white-space:normal;word-break:break-word">'
                   f'{html.escape(h["error_text"][:200])}</div>')
        turns = _mono(h["turns"]) if h["turns"] else '<span class="muted">—</span>'
        hist_rows += (
            "<tr>"
            f'<td>{_mono(h["started_at"][5:16])}</td>'
            f'<td>{_status_pill(h["status"])}{err}</td>'
            f"<td>{dur}</td>"
            f"<td>{turns}</td>"
            f'<td>{_fmt_dollars(h["usd"])}</td>'
            f'<td><a href="/agent-sessions/{h["session_id"]}">#{h["session_id"]}</a></td>'
            "</tr>"
        )

    ok_runs = [h for h in history if h["status"] == "completed"]
    avg = sum(h["minutes"] or 0 for h in ok_runs) / len(ok_runs) if ok_runs else None
    spend = sum(h["usd"] or 0 for h in history)

    cards = "".join([
        _stat_card("Runs", f'{t["run_count"]}', f'{t["fail_count"]} failed'),
        _stat_card("Avg run", _fmt_minutes(avg), f"over last {len(ok_runs)} completed"),
        _stat_card("Limit", f'{t["max_runtime_sec"] // 60}m', "per run"),
        _stat_card("Spend", f"${spend:,.2f}", f"last {len(history)} runs"),
        _stat_card("Cadence", _fmt_cadence(t["cadence_sec"]), "from end of run"),
        _stat_card("Policy", _pill(t["policy"]), t["provider"] or "claude-code"),
    ])

    enabled = bool(t["enabled"])
    toggle = (
        f'<button hx-post="/cron/{html.escape(name)}/disable" hx-target="body">Disable</button>'
        if enabled else
        f'<button hx-post="/cron/{html.escape(name)}/enable" hx-target="body">Enable</button>'
    )
    # `task enable` means "enable AND make due now", which is also the only
    # run-now the CLI offers — so on an already-enabled task the same call
    # is a "run at next tick" button.
    arm = (
        f'<button hx-post="/cron/{html.escape(name)}/enable" hx-target="body" '
        f'hx-confirm="Make {html.escape(name)} due at the next tick?">Run next tick</button>'
        if enabled else ""
    )

    cadence_opts = "".join(
        f'<option value="{v}"{" selected" if t["cadence_sec"] == s else ""}>{lbl}</option>'
        for v, s, lbl in [
            ("hourly", 3600, "hourly"), ("7200", 7200, "2 hours"),
            ("10800", 10800, "3 hours"), ("21600", 21600, "6 hours"),
            ("43200", 43200, "12 hours"), ("daily", 86400, "daily"),
            ("172800", 172800, "2 days"), ("weekly", 604800, "weekly"),
        ]
    )
    notify_opts = "".join(
        f'<option value="{v}"{" selected" if t["notify"] == v else ""}>{v}</option>'
        for v in ("never", "error", "always")
    )

    body = f"""
<style>
  .stat-cards {{ display:flex; gap:0.6rem; flex-wrap:wrap; margin-bottom:1.2rem; }}
  .stat-card {{ background:#13131f; border:1px solid #1e1e3a; border-radius:5px;
               padding:0.6rem 0.9rem; min-width:8rem; }}
  .stat-card .stat-label {{ color:#8080a0; font-size:0.75rem; text-transform:uppercase;
                           letter-spacing:0.5px; margin-bottom:0.15rem; }}
  .stat-card .stat-value {{ color:#d0d0e8; font-size:1.15rem; font-weight:600;
                           font-family:ui-monospace,monospace; }}
  .stat-card .stat-note {{ color:#606080; font-size:0.7rem; margin-top:0.1rem; }}
  .hist {{ border-collapse:collapse; width:100%; font-size:0.83rem; }}
  .hist th {{ text-align:left; color:#8080a0; font-weight:500; padding:0.35rem 0.55rem;
             border-bottom:1px solid #1e1e3a; }}
  .hist td {{ padding:0.45rem 0.55rem; border-bottom:1px solid #1e1e3a; vertical-align:top; }}
  .hist tr:hover {{ background:#13131f; }}
  .hist a {{ color:#7ec7ff; text-decoration:none; }}
  .edit-form {{ background:#13131f; border:1px solid #1e1e3a; border-radius:5px;
               padding:0.8rem; margin-bottom:1.2rem; display:flex; gap:0.8rem;
               align-items:flex-end; flex-wrap:wrap; }}
  .edit-form label {{ display:flex; flex-direction:column; gap:0.2rem;
                     color:#8080a0; font-size:0.72rem; text-transform:uppercase; }}
  .edit-form select, .edit-form input {{ background:#0f0f1a; border:1px solid #2a2a4a;
    color:#d0d0e8; padding:0.3rem 0.5rem; border-radius:3px; font-family:monospace;
    font-size:0.82rem; }}
  .prompt-box {{ background:#0a0a14; border:1px solid #1e1e3a; border-radius:5px;
                padding:0.8rem; white-space:pre-wrap; font-size:0.78rem; color:#a0a0c0;
                max-height:28rem; overflow:auto; }}
</style>
<h2><a href="/cron" style="color:#808098;text-decoration:none">Cron</a> / {html.escape(name)}
  {"" if enabled else _pill("disabled", "#808080")}
  {_pill("running", "#7ec7ff") if t["claimed_at"] else ""}</h2>
{_msg(msg, bool(ok)) if msg else ""}
<div class="stat-cards">{cards}</div>

<div style="display:flex;gap:0.5rem;margin-bottom:1rem">{toggle}{arm}</div>

<form class="edit-form" hx-post="/cron/{html.escape(name)}/update" hx-target="body">
  <label>Cadence<select name="cadence">{cadence_opts}</select></label>
  <label>Timeout (min)<input name="timeout_min" type="number" min="1" max="720"
    value="{t["max_runtime_sec"] // 60}" style="width:6rem"></label>
  <label>Notify<select name="notify">{notify_opts}</select></label>
  <button type="submit">Save</button>
  <span class="muted" style="font-size:0.72rem">
    Runs <code>ai agent task update</code>. Does not touch the prompt.</span>
</form>

{f'<p>{_msg(t["last_error"][:400], False)}</p>' if t["last_error"] else ""}

<h3>Run history</h3>
<table class="hist"><thead><tr>
  <th>Started</th><th>Status</th><th>Duration</th><th>Turns</th><th>Cost</th><th>Session</th>
</tr></thead><tbody>{hist_rows or '<tr><td colspan="6" class="muted">No runs recorded.</td></tr>'}</tbody></table>

<h3 style="margin-top:1.5rem">Prompt
  <span class="muted" style="font-weight:400;font-size:0.78rem">
    — {len(t["prompt"]):,} chars, resent in full on every run</span></h3>
<div class="prompt-box">{html.escape(t["prompt"])}</div>
"""
    return _base(f"Cron — {name}", body, "cron")


def _task_action(task: str, *args: str) -> HTMLResponse:
    """Run a CLI mutation and re-render the detail page with its output."""
    code, out, err = _run("ai", "agent", "task", *args)
    text = (out or err or "").splitlines()
    summary = text[-1] if text else ("done" if code == 0 else f"exit {code}")
    return cron_task_detail(task, msg=summary, ok=1 if code == 0 else 0)


@router.post("/cron/{task}/enable", response_class=HTMLResponse)
def cron_enable(task: str):
    return _task_action(task, "enable", task)


@router.post("/cron/{task}/disable", response_class=HTMLResponse)
def cron_disable(task: str):
    return _task_action(task, "disable", task)


@router.post("/cron/{task}/update", response_class=HTMLResponse)
def cron_update(
    task: str,
    cadence: str = Form(""),
    timeout_min: int = Form(0),
    notify: str = Form(""),
):
    args = ["update", task]
    if cadence:
        args += ["--cadence", cadence]
    if timeout_min:
        args += ["--timeout", str(timeout_min * 60)]
    if notify:
        args += ["--notify", notify]
    if len(args) == 2:
        return cron_task_detail(task, msg="Nothing to change.", ok=0)
    return _task_action(task, *args)
