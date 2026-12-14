#!/usr/bin/env python3
"""`templedb context eval` — targeted retrieval versus repository exploration.

Two arms, four metrics, computed identically for both, from the database
alone. No model is called and no agent is launched: the comparison is of
what each arm *makes available*, which is a property of the text, not of
whoever reads it.

    arm `context`  — `agent_context.assemble(...)` at the given budget
    arm `explore`  — the status quo: `agent/context.py`'s project
                     basket (project prompt, file tree, recent commits),
                     which is what `templedb ai agent` hands a session
                     today, plus the task prompt itself, which is all
                     `ai agent tick` gives an unattended run

**What this does not measure.** It cannot show that a model reading the
bundle completes more tasks or repeats fewer mistakes. That needs the
same task run both ways by a real agent, many times, and this harness
deliberately launches nothing. What it measures is whether the facts a
run demonstrably needed — the way it failed last time, the todo it left,
the question it never got answered — are *present and citable* in the
arm's output, and what they cost in tokens. Presence is necessary for
use and is not sufficient for it. The report says so in its own footer.

Reproducibility: every number is a pure function of (database content,
`CONTEXT_ENGINE_VERSION`, `EVAL_VERSION`, budget). Re-running against an
unchanged database reproduces the report exactly; the report carries all
four so a stale number is identifiable rather than merely wrong.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from services.agent_context import (
    CONTEXT_ENGINE_VERSION, DEFAULT_BUDGET_TOKENS, TOKEN_ESTIMATOR_VERSION,
    _json_load, _tables_present, assemble, render,
)

EVAL_VERSION = "1.0.0"

# Two findings are "the same mistake found twice" when their normalised
# 5-gram shingle sets overlap this much. Tuned by hand against the
# `janitor` and `doctor-red-fixer` histories: 0.5 clustered unrelated
# doctor findings together (they share a lot of boilerplate), 0.7 split
# genuine restatements apart. 0.6 is a judgement and is published here
# so a different corpus can argue with it.
SHINGLE_JACCARD_THRESHOLD = 0.60
_SHINGLE_N = 5

_WORD = re.compile(r'[a-z0-9_]+')


def _tokens_of(text: str) -> int:
    """The same estimator the budget uses, so arms are comparable."""
    return math.ceil(len(text or '') / 4)


def _norm_words(text: str) -> List[str]:
    return _WORD.findall((text or '').lower())


def _shingles(text: str) -> Set[Tuple[str, ...]]:
    words = _norm_words(text)
    if len(words) < _SHINGLE_N:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + _SHINGLE_N])
            for i in range(len(words) - _SHINGLE_N + 1)}


def _jaccard(a: Set[Any], b: Set[Any]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ── ground truth ─────────────────────────────────────────────────────

@dataclass
class Fact:
    """One thing a run about this subject demonstrably needed to know.

    Derived from the database *independently of either arm* — that is
    the whole point. `probe` is a distinctive substring; an arm "carries"
    the fact when the probe appears in its text. Probes are chosen to be
    specific enough that an accidental match is unlikely and short enough
    that a reasonable paraphrase still contains them: an identifier, a
    check name, a row id, never a whole sentence.
    """
    key: str
    category: str          # failure | todo | question | conflict | recurrence
    probe: str
    cite: str

    def to_dict(self) -> Dict[str, Any]:
        return {'key': self.key, 'category': self.category,
                'probe': self.probe, 'cite': self.cite}


def _probe_from(text: str, fallback: str) -> str:
    """The longest distinctive-looking token in a string.

    Identifiers, paths and check names survive paraphrase; ordinary
    prose does not, so a fact whose text carries no identifier falls
    back to its row reference and will only ever be matched by an arm
    that cites rows. That asymmetry is real and is reported, not hidden:
    an arm that cannot cite cannot carry such a fact.
    """
    candidates = [w for w in re.findall(r'[A-Za-z_][A-Za-z0-9_./-]{7,}', text or '')
                  if ('_' in w or '/' in w or '.' in w)]
    if candidates:
        return max(candidates, key=len)
    words = [w for w in _norm_words(text) if len(w) >= 8]
    return max(words, key=len) if words else fallback


def ground_truth_task(name: str) -> List[Fact]:
    from db_utils import query_all, query_one
    facts: List[Fact] = []
    if not _tables_present(['agent_tasks'])[0]:
        return facts
    task = query_one("SELECT * FROM agent_tasks WHERE name = ?", (name,))
    if not task:
        return facts

    sessions = query_all(
        "SELECT id FROM agent_sessions WHERE title = ? ORDER BY id DESC",
        (f"task:{name}",))
    sids = [s['id'] for s in sessions]

    # --- failures the task actually had -----------------------------
    if task.get('last_error'):
        facts.append(Fact(
            key='task-last-error', category='failure',
            probe=_probe_from(task['last_error'], str(task['id'])),
            cite=f"agent_tasks#{task['id']}"))
    if sids and _tables_present(['agent_runs'])[0]:
        ph = ','.join('?' * len(sids))
        for row in query_all(
                f"""SELECT id, error_text FROM agent_runs
                    WHERE session_id IN ({ph})
                      AND status NOT IN ('completed','running')
                      AND error_text IS NOT NULL
                    ORDER BY id DESC LIMIT 5""", tuple(sids)):
            facts.append(Fact(
                key=f"run-{row['id']}-error", category='failure',
                probe=_probe_from(row['error_text'], str(row['id'])),
                cite=f"agent_runs#{row['id']}"))

    # --- work the task left open ------------------------------------
    if sids and _tables_present(['agent_session_sections'])[0]:
        ph = ','.join('?' * len(sids))
        for section, category, limit in (('todo', 'todo', 10),
                                         ('open-questions', 'question', 6)):
            for row in query_all(
                    f"""SELECT id, entry_json FROM agent_session_sections
                        WHERE session_id IN ({ph}) AND section = ?
                        ORDER BY id DESC LIMIT ?""",
                    tuple(sids) + (section, limit * 4)):
                entry = _json_load(row['entry_json']) or {}
                text = (entry.get('text') or '').strip()
                if not text:
                    continue
                if section == 'todo' and entry.get('done'):
                    continue
                if section == 'open-questions' and entry.get('answered'):
                    continue
                facts.append(Fact(
                    key=f"{section}-{row['id']}", category=category,
                    probe=_probe_from(text, str(row['id'])),
                    cite=f"agent_session_sections#{row['id']}"))
                if sum(1 for f in facts if f.category == category) >= limit:
                    break

    # --- conflicts live right now -----------------------------------
    if _tables_present(['invariant_checks'])[0]:
        for row in query_all(
                """SELECT ic.id, ic.check_name FROM invariant_checks ic
                   JOIN (SELECT check_name, MAX(id) mid FROM invariant_checks
                         GROUP BY check_name) l ON l.mid = ic.id
                   WHERE ic.status != 'ok' ORDER BY ic.issue_count DESC
                   LIMIT 6"""):
            facts.append(Fact(
                key=f"violated-{row['check_name']}", category='conflict',
                probe=row['check_name'],
                cite=f"invariant_checks#{row['id']}"))

    facts.extend(recurrence_facts(sids))
    return facts


def recurrence_facts(session_ids: Sequence[int]) -> List[Fact]:
    """Findings restated in two or more distinct sessions.

    A mistake found twice by two runs of the same task is the signal
    this whole stage exists to address: the second run did not know what
    the first had already established. Clustering is per-task, so the
    count is small enough for the O(n²) comparison to be honest rather
    than sampled.
    """
    from db_utils import query_all
    if not session_ids or not _tables_present(['agent_session_sections'])[0]:
        return []
    ph = ','.join('?' * len(session_ids))
    rows = query_all(
        f"""SELECT id, session_id, entry_json FROM agent_session_sections
            WHERE session_id IN ({ph}) AND section = 'findings'
            ORDER BY id""", tuple(session_ids))
    entries: List[Tuple[int, int, str, Set[Tuple[str, ...]]]] = []
    for row in rows:
        text = ((_json_load(row['entry_json']) or {}).get('text') or '').strip()
        if len(_norm_words(text)) < _SHINGLE_N:
            continue
        entries.append((row['id'], row['session_id'], text, _shingles(text)))

    clusters: List[List[Tuple[int, int, str, Set[Tuple[str, ...]]]]] = []
    for entry in entries:
        for cluster in clusters:
            if _jaccard(entry[3], cluster[0][3]) >= SHINGLE_JACCARD_THRESHOLD:
                cluster.append(entry)
                break
        else:
            clusters.append([entry])

    facts: List[Fact] = []
    for cluster in clusters:
        sessions = {c[1] for c in cluster}
        if len(sessions) < 2:
            continue
        first = cluster[0]
        facts.append(Fact(
            key=f"recurrence-{first[0]}", category='recurrence',
            probe=_probe_from(first[2], str(first[0])),
            cite=(f"agent_session_sections#{first[0]} "
                  f"(restated in {len(sessions)} sessions, "
                  f"{len(cluster)} entries)")))
    return facts


# ── arms ─────────────────────────────────────────────────────────────

@dataclass
class Arm:
    name: str
    text: str
    citations: List[Dict[str, Any]] = field(default_factory=list)
    note: str = ''

    @property
    def tokens(self) -> int:
        return _tokens_of(self.text)


def arm_context(subject_kind: str, ref: str, budget: int) -> Arm:
    bundle = assemble(subject_kind, ref, budget_tokens=budget)
    citations = [i.citation.to_dict() for i in bundle.items]
    return Arm('context', render(bundle), citations,
               note=f"budget {budget}, engine {CONTEXT_ENGINE_VERSION}")


def arm_explore(subject_kind: str, ref: str, slug: Optional[str],
                prompt: str = '') -> Arm:
    """The status quo, reconstructed rather than imagined.

    `ai agent tick` passes `agent_tasks.prompt` and nothing else; an
    interactive `templedb ai agent` session additionally gets the
    project basket from `src/agent/context.py`. The generous reading of
    the baseline is both, so that is what this arm is — anything less
    would be comparing against a strawman.

    `file_tree` is forced on. The basket defaults it off, but an agent
    that has to find things by exploring is exactly an agent that reads
    the tree, and leaving it out would understate the baseline's cost.
    """
    parts: List[str] = []
    if prompt:
        parts.append("### Task prompt (all `ai agent tick` supplies)\n\n"
                     + prompt)
    if slug:
        try:
            from agent.context import CONTEXT_TYPES, gather_context, serialize_context
            items = {k: v['default'] for k, v in CONTEXT_TYPES.items()}
            items['file_tree'] = True
            items['recent_commits'] = True
            parts.append(serialize_context(
                gather_context([{'slug': slug, 'items': items}])))
        except Exception as exc:                  # pragma: no cover
            parts.append(f"(project basket unavailable: {exc})")
    return Arm('explore', "\n\n---\n\n".join(p for p in parts if p),
               citations=[],
               note='project basket + task prompt; emits no row citations')


# ── metrics ──────────────────────────────────────────────────────────

def _carries(arm: Arm, fact: Fact) -> bool:
    probe = (fact.probe or '').lower()
    if not probe:
        return False
    return probe in (arm.text or '').lower()


def _resolve_citation(cite: Dict[str, Any]) -> bool:
    """Does this citation still point at a live row?

    A bundle whose citations do not resolve is worse than one with no
    citations: it invites a reader to check and then wastes the check.
    `(engine)` entries are generated, not retrieved, and are counted
    separately rather than scored as resolving — claiming a citation
    resolves when there was never a row would inflate the number the
    metric exists to protect.
    """
    from db_utils import query_one
    table = cite.get('table')
    row_id = cite.get('row_id')
    if not table or table.startswith('(') or row_id is None:
        return False
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', table):
        return False
    if not _tables_present([table])[0]:
        return False
    try:
        row = query_one(f"SELECT 1 AS ok FROM {table} WHERE id = ?", (row_id,))
    except Exception:
        return False
    return bool(row)


@dataclass
class ArmReport:
    arm: str
    tokens: int
    citations_emitted: int
    citations_resolved: int
    generated_citations: int
    coverage: Dict[str, Dict[str, int]]
    note: str = ''

    def recall(self, category: Optional[str] = None) -> Optional[float]:
        if category:
            block = self.coverage.get(category)
            if not block or not block['total']:
                return None
            return block['carried'] / block['total']
        total = sum(b['total'] for b in self.coverage.values())
        carried = sum(b['carried'] for b in self.coverage.values())
        return (carried / total) if total else None

    def to_dict(self) -> Dict[str, Any]:
        overall = self.recall()
        return {
            'arm': self.arm,
            'note': self.note,
            'tokens': self.tokens,
            'citations': {
                'emitted': self.citations_emitted,
                'resolved': self.citations_resolved,
                'generated_not_a_row': self.generated_citations,
                'resolution_rate': (
                    None if not self.citations_emitted
                    else round(self.citations_resolved
                               / self.citations_emitted, 4)),
            },
            'coverage': {
                cat: {
                    **block,
                    'recall': (None if not block['total']
                               else round(block['carried'] / block['total'], 4)),
                }
                for cat, block in sorted(self.coverage.items())
            },
            'overall_recall': None if overall is None else round(overall, 4),
            'tokens_per_fact_carried': (
                None if not sum(b['carried'] for b in self.coverage.values())
                else round(self.tokens
                           / sum(b['carried'] for b in self.coverage.values()),
                           1)),
        }


def score_arm(arm: Arm, facts: Sequence[Fact]) -> ArmReport:
    coverage: Dict[str, Dict[str, int]] = {}
    for fact in facts:
        block = coverage.setdefault(fact.category, {'total': 0, 'carried': 0})
        block['total'] += 1
        if _carries(arm, fact):
            block['carried'] += 1
    generated = sum(1 for c in arm.citations
                    if str(c.get('table', '')).startswith('('))
    real = [c for c in arm.citations if not str(c.get('table', '')).startswith('(')]
    resolved = sum(1 for c in real if _resolve_citation(c))
    return ArmReport(
        arm=arm.name, tokens=arm.tokens,
        citations_emitted=len(real), citations_resolved=resolved,
        generated_citations=generated, coverage=coverage, note=arm.note)


def observed_exploration_cost(name: str) -> Dict[str, Any]:
    """What the blind status quo actually cost, from the record.

    Not an arm — the measured price of the thing the `explore` arm only
    approximates, and the reason it belongs here is that the arm's own
    token count understates it by however much the agent then spent
    reading files.

    **`input_tokens` is deliberately not reported as a token cost.** The
    column is populated from the Claude Code `result` event's
    `usage.input_tokens` (`agent/providers/claude_code.py:720`), which
    counts only *uncached* input: `cache_read_input_tokens` and
    `cache_creation_input_tokens` are separate keys and neither is
    stored. Across this task's runs the column reads 28-72 against
    8,000-22,000 output tokens, which is not a plausible ratio for a
    40-turn agent run. Reporting a median of 58 as "the cost of
    exploration" would have been a fabricated headline off a real
    column, so the number is carried under `uncached_input_tokens` with
    its meaning attached and the cost story is told by `cost_usd`, which
    the same event reports as a total and which is sound.
    """
    from db_utils import query_all
    if not _tables_present(['agent_work_log', 'agent_sessions'])[0]:
        return {'available': False, 'reason': 'agent_work_log absent'}
    rows = query_all(
        """SELECT w.input_tokens, w.output_tokens, w.num_turns,
                  w.files_read, w.cost_usd
           FROM agent_work_log w JOIN agent_sessions s ON s.id = w.session_id
           WHERE s.title = ?""", (f"task:{name}",))
    if not rows:
        return {'available': False,
                'reason': f"no work-log rows for sessions titled task:{name}"}
    uncached = [r['input_tokens'] for r in rows if r.get('input_tokens')]
    outputs = [r['output_tokens'] for r in rows if r.get('output_tokens')]
    reads = [len(_json_load(r.get('files_read')) or []) for r in rows]
    turns = [r['num_turns'] for r in rows if r.get('num_turns')]
    costs = [r['cost_usd'] for r in rows if r.get('cost_usd')]
    return {
        'available': True,
        'runs': len(rows),
        'median_files_read': (int(statistics.median(reads)) if reads else None),
        'max_files_read': max(reads) if reads else None,
        'median_turns': int(statistics.median(turns)) if turns else None,
        'median_output_tokens': (int(statistics.median(outputs))
                                 if outputs else None),
        'median_cost_usd': (round(statistics.median(costs), 4)
                            if costs else None),
        'total_cost_usd': round(sum(r['cost_usd'] or 0 for r in rows), 4),
        'uncached_input_tokens': {
            'median': int(statistics.median(uncached)) if uncached else None,
            'what_it_is': ('usage.input_tokens from the provider result '
                           'event: UNCACHED input only. Cache reads and '
                           'cache creation are not stored, so this is not '
                           'the run\'s input size and must not be compared '
                           'with an arm token count.'),
        },
        'caveat': ('cost_usd and num_turns are sound; input_tokens is '
                   'not a measure of context size — see '
                   'uncached_input_tokens.what_it_is'),
    }


def completion_record(name: str) -> Dict[str, Any]:
    from db_utils import query_one
    if not _tables_present(['agent_tasks'])[0]:
        return {'available': False}
    row = query_one("SELECT * FROM agent_tasks WHERE name = ?", (name,))
    if not row:
        return {'available': False}
    runs = row['run_count'] or 0
    fails = row['fail_count'] or 0
    return {
        'available': True,
        'run_count': runs,
        'fail_count': fails,
        'completion_rate': (round((runs - fails) / runs, 4) if runs else None),
        'last_status': row.get('last_status'),
        'caveat': ("`fail_count` counts runs that did not reach "
                   "status=completed. A run that completed while doing "
                   "nothing useful counts as a success here — this is "
                   "process completion, not task success."),
    }


# ── the report ───────────────────────────────────────────────────────

def evaluate_task(name: str, budget: int = DEFAULT_BUDGET_TOKENS
                  ) -> Dict[str, Any]:
    from db_utils import query_one
    task = (query_one("SELECT * FROM agent_tasks WHERE name = ?", (name,))
            if _tables_present(['agent_tasks'])[0] else None)
    if not task:
        return {'subject': f"task:{name}", 'error': 'no such task'}

    facts = ground_truth_task(name)
    arms = [
        arm_context('task', name, budget),
        arm_explore('task', name, task.get('project_slug'),
                    prompt=task.get('prompt') or ''),
    ]
    reports = [score_arm(a, facts) for a in arms]
    by_name = {r.arm: r for r in reports}

    ctx, exp = by_name.get('context'), by_name.get('explore')
    delta: Dict[str, Any] = {}
    if ctx and exp:
        c_recall, e_recall = ctx.recall(), exp.recall()
        delta = {
            'token_ratio': (round(ctx.tokens / exp.tokens, 4)
                            if exp.tokens else None),
            'recall_delta': (None if (c_recall is None or e_recall is None)
                             else round(c_recall - e_recall, 4)),
            'recurrence_recall': {
                'context': ctx.recall('recurrence'),
                'explore': exp.recall('recurrence'),
            },
            'failure_recall': {
                'context': ctx.recall('failure'),
                'explore': exp.recall('failure'),
            },
        }

    return {
        'eval_version': EVAL_VERSION,
        'engine_version': CONTEXT_ENGINE_VERSION,
        'token_estimator': TOKEN_ESTIMATOR_VERSION,
        'budget_tokens': budget,
        'shingle_jaccard_threshold': SHINGLE_JACCARD_THRESHOLD,
        'subject': f"task:{name}",
        'project_slug': task.get('project_slug'),
        'ground_truth': {
            'facts': len(facts),
            'by_category': {
                cat: sum(1 for f in facts if f.category == cat)
                for cat in sorted({f.category for f in facts})
            },
            'derivation': ('derived from the database independently of '
                           'either arm; an arm "carries" a fact when the '
                           "fact's distinctive probe token appears in its "
                           'text'),
            'items': [f.to_dict() for f in facts],
        },
        'arms': [r.to_dict() for r in reports],
        'delta': delta,
        'observed_exploration_cost': observed_exploration_cost(name),
        'completion_record': completion_record(name),
        'limitations': [
            'This measures availability and cost of facts, not agent '
            'behaviour. It cannot show that a model reading the bundle '
            'completes more work or repeats fewer mistakes; that needs '
            'the same task run both ways by a real agent, which this '
            'harness deliberately does not do.',
            'Probe matching is substring matching on a distinctive '
            'token. A fact whose text contains no identifier falls back '
            'to a row reference, which only a citing arm can ever carry '
            '— so recall is structurally friendlier to the `context` arm '
            'for those facts. The per-category breakdown is where to '
            'look: `conflict` probes are check names and are fair to '
            'both arms.',
            'Ground truth is what the database recorded. A mistake no '
            'run ever wrote down is in neither the ground truth nor any '
            'arm, and this harness cannot see it.',
            'The `explore` arm is a reconstruction of the status quo, '
            'not a replay of it. The observed cost block is the replay, '
            'and it is an upper bound.',
        ],
    }


def evaluate_all_tasks(budget: int = DEFAULT_BUDGET_TOKENS,
                       project_slug: Optional[str] = None) -> Dict[str, Any]:
    from db_utils import query_all
    if not _tables_present(['agent_tasks'])[0]:
        return {'error': 'agent_tasks absent from this database'}
    where, params = '', ()
    if project_slug:
        where, params = 'WHERE project_slug = ?', (project_slug,)
    names = [r['name'] for r in query_all(
        f"SELECT name FROM agent_tasks {where} ORDER BY name", params)]
    per = [evaluate_task(n, budget) for n in names]
    usable = [p for p in per if 'error' not in p]

    def _agg(arm: str, key: str) -> Optional[float]:
        vals = []
        for p in usable:
            for a in p['arms']:
                if a['arm'] == arm and a.get(key) is not None:
                    vals.append(a[key])
        return round(statistics.mean(vals), 4) if vals else None

    return {
        'eval_version': EVAL_VERSION,
        'engine_version': CONTEXT_ENGINE_VERSION,
        'budget_tokens': budget,
        'tasks_evaluated': len(usable),
        'aggregate': {
            'mean_overall_recall': {
                'context': _agg('context', 'overall_recall'),
                'explore': _agg('explore', 'overall_recall'),
            },
            'mean_tokens': {
                'context': _agg('context', 'tokens'),
                'explore': _agg('explore', 'tokens'),
            },
            'statement': ('means over tasks, unweighted. A task with two '
                          'ground-truth facts counts as much as one with '
                          'forty.'),
        },
        'tasks': per,
    }


def render_eval(report: Dict[str, Any]) -> str:
    out: List[str] = []
    if report.get('error'):
        return f"eval failed: {report['error']}"
    if 'tasks' in report:
        out.append(f"context eval — {report['tasks_evaluated']} task(s), "
                   f"budget {report['budget_tokens']}")
        agg = report['aggregate']
        out.append(f"  mean recall   context={agg['mean_overall_recall']['context']} "
                   f"explore={agg['mean_overall_recall']['explore']}")
        out.append(f"  mean tokens   context={agg['mean_tokens']['context']} "
                   f"explore={agg['mean_tokens']['explore']}")
        out.append('')
        for task in report['tasks']:
            if 'error' in task:
                out.append(f"  {task['subject']}: {task['error']}")
                continue
            arms = {a['arm']: a for a in task['arms']}
            out.append(
                f"  {task['subject']:<28} facts={task['ground_truth']['facts']:<4}"
                f" recall ctx={arms['context']['overall_recall']} "
                f"exp={arms['explore']['overall_recall']}  tokens "
                f"ctx={arms['context']['tokens']} exp={arms['explore']['tokens']}")
        out.append('')
        out.append(agg['statement'])
        return '\n'.join(out)

    out.append(f"context eval — {report['subject']}")
    out.append('═' * 48)
    gt = report['ground_truth']
    out.append(f"ground truth: {gt['facts']} fact(s) "
               f"{json.dumps(gt['by_category'])}")
    out.append(f"derivation: {gt['derivation']}")
    out.append('')
    for arm in report['arms']:
        out.append(f"── arm `{arm['arm']}`  ({arm['note']})")
        out.append(f"   tokens              {arm['tokens']} "
                   f"(est. {report['token_estimator']})")
        cit = arm['citations']
        out.append(f"   citations           {cit['resolved']}/{cit['emitted']} "
                   f"resolve to a live row"
                   + (f" (+{cit['generated_not_a_row']} generated, not rows)"
                      if cit['generated_not_a_row'] else ''))
        out.append(f"   overall recall      {arm['overall_recall']}")
        for cat, block in arm['coverage'].items():
            out.append(f"     {cat:<12} {block['carried']}/{block['total']}"
                       f"  recall {block['recall']}")
        out.append(f"   tokens/fact carried {arm['tokens_per_fact_carried']}")
        out.append('')
    if report.get('delta'):
        d = report['delta']
        out.append("── delta (context relative to explore)")
        out.append(f"   token ratio      {d['token_ratio']}")
        out.append(f"   recall delta     {d['recall_delta']}")
        out.append(f"   failure recall   {d['failure_recall']}")
        out.append(f"   recurrence       {d['recurrence_recall']}")
        out.append('')
    oec = report['observed_exploration_cost']
    out.append("── observed cost of the status quo (not an arm)")
    if oec.get('available'):
        out.append(f"   {oec['runs']} recorded run(s): median "
                   f"{oec['median_turns']} turns, "
                   f"{oec['median_files_read']} files read (max "
                   f"{oec['max_files_read']}), "
                   f"{oec['median_output_tokens']} output tokens, "
                   f"${oec['median_cost_usd']}/run, "
                   f"${oec['total_cost_usd']} total")
        out.append(f"   caveat: {oec['caveat']}")
    else:
        out.append(f"   unavailable: {oec.get('reason')}")
    out.append('')
    cr = report['completion_record']
    if cr.get('available'):
        out.append("── completion record")
        out.append(f"   {cr['run_count']} run(s), {cr['fail_count']} failed, "
                   f"rate {cr['completion_rate']}, last {cr['last_status']}")
        out.append(f"   caveat: {cr['caveat']}")
        out.append('')
    out.append("── limitations")
    for lim in report['limitations']:
        out.append(f"   • {lim}")
    return '\n'.join(out)
