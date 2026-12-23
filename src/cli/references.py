#!/usr/bin/env python3
"""One addressing language for everything TempleDB knows about.

Today each command invents its own way of naming a thing:

    templedb impact templedb src/logger.py
    templedb context entity File/templedb/src/logger.py
    templedb claims explain 2604
    templedb provenance machine zMothership2

Four commands, four syntaxes, and the user has to know which subsystem
owns a fact before they can ask about it. This module is the shared
resolver that lets every command accept the same reference:

    file:src/logger.py        symbol:AgentService
    claim:2604                machine:zMothership2
    session:1927              commit:HEAD
    File/templedb/src/logger.py          (the graph's own form)
    src/logger.py                        (bare, inferred)

`EntityRef` is deliberately a *parsed* reference, not a resolved row.
Parsing cannot fail for want of a database, which matters because the
CLI parses arguments long before it decides whether this invocation
needs a connection, and because `--refs`-style piping (one canonical
ref per line) has to round-trip references to things that no longer
exist. Resolution — "is there an entity for this, and which one" — is a
separate step with a separate failure mode.

Three rules the shapes below follow, each learned from an existing bug
in this repo rather than chosen for elegance:

  * A bare path is resolved against ONE project, never guessed across
    all of them. `File` entities are keyed '<slug>/<path>', so a path
    with no slug is ambiguous, and guessing wrong attaches a question
    about one project to another project's file. Same reasoning
    `finding_promotion.resolve_refs` already follows.

  * `HEAD` is a *request to resolve*, not a revision. The entity graph
    stores observations, and "the current head" is a question about now
    — so it is carried as revision='HEAD' and resolved at use, never
    frozen at parse time into a hash that was head when the command
    started.

  * An unknown prefix is NOT an error. `inspect foo:bar` where `foo` is
    not a kind is far more likely to be a filename containing a colon,
    or a kind this build does not know yet, than a typo worth refusing.
    It parses as a bare reference and fails, if it fails, at resolution
    where the message can name what was actually searched.
"""
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

# Short names accepted on the CLI, mapped to the entity kinds the graph
# actually stores. The short form is what a human types; the kind is what
# `entities.kind` holds. Keeping both means `inspect file:x` and
# `inspect File/slug/x` are the same question.
PREFIX_TO_KIND: Dict[str, str] = {
    'file': 'File',
    'symbol': 'Symbol',
    'claim': 'Claim',
    'commit': 'Commit',
    'machine': 'Machine',
    'project': 'Project',
    'session': 'AgentSession',
    'vcs-session': 'Session',
    'deployment': 'Deployment',
    'generation': 'Generation',
    'report': 'Report',
    'intent': 'EditIntent',
    'decision': 'Decision',
    'build': 'AstBuild',
    'test-run': 'TestRun',
    'check': 'InvariantCheck',
    'tool-call': 'ToolCall',
    'store-path': 'StorePath',
    'derivation': 'Derivation',
    'checkout': 'Checkout',
    'finding': 'AgentFinding',
}

KIND_TO_PREFIX: Dict[str, str] = {v: k for k, v in PREFIX_TO_KIND.items()}

# Kinds whose external_ref is '<slug>/<rest>'. These are the ones a bare
# or project-relative reference can be completed for; everything else is
# globally keyed and a slug would corrupt the ref.
PROJECT_SCOPED_KINDS = frozenset({'File', 'Commit'})

# Kinds whose ref is a bare integer row id. Used to recognise
# `claim:2604` and to reject `claim:src/foo.py` early, where the error
# can still say what was expected.
NUMERIC_KINDS = frozenset({
    'Claim', 'EditIntent', 'TestRun', 'InvariantCheck', 'AgentSession',
    'Session', 'Deployment', 'Report',
})


@dataclass(frozen=True)
class EntityRef:
    """A parsed reference to something TempleDB may know about.

    `kind` is None when the reference did not name one and it has to be
    inferred from context (a bare path, or an id whose kind the command
    supplies). `project` is None when unknown rather than when global —
    `is_project_scoped` answers the second question.
    """
    kind: Optional[str]
    external_ref: str
    project: Optional[str] = None
    revision: Optional[str] = None
    #: The text this was parsed from, kept for error messages. A
    #: resolver that cannot echo what the user actually typed produces
    #: the "no such entity: File/None/None" class of message.
    raw: str = ''

    # ---- shape questions -------------------------------------------

    @property
    def is_project_scoped(self) -> bool:
        return self.kind in PROJECT_SCOPED_KINDS

    @property
    def is_complete(self) -> bool:
        """True when this can be looked up without further context."""
        if not self.kind or not self.external_ref:
            return False
        if self.is_project_scoped and not self.project:
            return False
        return True

    # ---- canonical forms -------------------------------------------

    @property
    def graph_ref(self) -> Optional[str]:
        """`entities.external_ref` for this reference, or None.

        None rather than a guess when the reference is incomplete: a
        project-scoped kind with no project has no external_ref, and
        fabricating '<None>/path' would turn a missing argument into a
        lookup miss and hide which of the two went wrong.
        """
        if not self.is_complete:
            return None
        if self.is_project_scoped:
            return f"{self.project}/{self.external_ref}"
        return self.external_ref

    def canonical(self) -> str:
        """The round-trippable form, as emitted by `--refs`.

        Project-scoped kinds use the graph's own `Kind/slug/rest` form
        rather than `file:slug/rest`, and the difference is not
        cosmetic: in the prefixed form the leading segment of a path is
        indistinguishable from a project slug without consulting the
        database, so `file:templedb/src/logger.py` round-trips to a
        reference whose path is 'templedb/src/logger.py' and whose
        project is whatever `-p` happened to be. Caught by
        test_canonical_is_reparseable.

        The prefixed form stays the HUMAN input form — `inspect
        file:src/logger.py` with the project from context is the whole
        point of it. This is the machine form, and machines need the
        scope spelled out.
        """
        if self.is_project_scoped and self.project:
            body = f"{self.kind}/{self.project}/{self.external_ref}"
        else:
            prefix = KIND_TO_PREFIX.get(self.kind or '', self.kind or '?')
            body = f"{prefix}:{self.external_ref}"
        if self.revision:
            body = f"{body}@{self.revision}"
        return body

    def __str__(self) -> str:                       # pragma: no cover
        return self.canonical()

    # ---- completion ------------------------------------------------

    def with_project(self, slug: Optional[str]) -> 'EntityRef':
        """Fill in the project, if this reference wants one and lacks it.

        Never overwrites an explicit project: a reference that named its
        own slug outranks `-p`, so that a piped ref cannot be silently
        re-pointed at whatever project the shell happens to be in.
        """
        if not slug or self.project or not self.is_project_scoped:
            return self
        return replace(self, project=slug)

    def with_kind(self, kind: Optional[str]) -> 'EntityRef':
        """Fill in an inferred kind, never overriding a stated one."""
        if not kind or self.kind:
            return self
        return replace(self, kind=kind)


def _split_revision(text: str) -> Tuple[str, Optional[str]]:
    """Separate a trailing '@<revision>'.

    Splitting on the last '@' is not enough, and the counter-example is
    ordinary: `node_modules/@scope/pkg.js` rpartitions into body
    'node_modules/' and "revision" 'scope/pkg.js', amputating most of
    the path. So the tail has to LOOK like a revision before it is
    treated as one — no slashes, and a shape `_looks_like_revision`
    recognises. A path is the common case and must survive unharmed;
    an unrecognised tail stays part of the reference, where the worst
    outcome is a lookup miss naming the full text.
    """
    if '@' not in text:
        return text, None
    body, _, rev = text.rpartition('@')
    if not body or not rev or '/' in rev:
        return text, None
    if not _looks_like_revision(rev):
        return text, None
    return body, rev


def parse(text: str, project: Optional[str] = None,
          default_kind: Optional[str] = None) -> EntityRef:
    """Parse one reference. Never raises; never touches the database.

    `project` is a default, applied only to project-scoped kinds that
    did not name one themselves. `default_kind` is the calling command's
    assumption for a bare reference — `impact` means a file, `why
    <id>` might mean a claim — and is likewise only a fallback.
    """
    raw = (text or '').strip()
    if not raw:
        return EntityRef(kind=None, external_ref='', project=project, raw=raw)

    body, revision = _split_revision(raw)

    # Form 1: the graph's own 'Kind/rest' — accepted so output from
    # `entity` commands can be fed straight back in.
    head, slash, rest = body.partition('/')
    if slash and head in KIND_TO_PREFIX:
        kind = head
        if kind in PROJECT_SCOPED_KINDS:
            slug, _, path = rest.partition('/')
            if path:
                return EntityRef(kind, path, slug, revision, raw)
            # 'File/foo' names no project; treat foo as the path and let
            # the caller's default supply the slug.
            return EntityRef(kind, rest, project, revision, raw)
        return EntityRef(kind, rest, None, revision, raw)

    # Form 2: 'prefix:body'. Checked before bare paths so 'file:x' wins,
    # and after the graph form so 'File/...' is not mistaken for it.
    prefix, colon, remainder = body.partition(':')
    if colon and prefix.lower() in PREFIX_TO_KIND:
        kind = PREFIX_TO_KIND[prefix.lower()]
        if kind in PROJECT_SCOPED_KINDS:
            # 'file:slug/path' only when the leading segment is a known
            # project is unknowable without the DB, so the rule is
            # positional instead: an explicit `-p`/project default owns
            # the slug, and the remainder is the path. A caller wanting
            # to name both uses the graph form, which is unambiguous.
            return EntityRef(kind, remainder, project, revision, raw)
        return EntityRef(kind, remainder, None, revision, raw)

    # Form 3: bare. A revision-looking token with no prefix is a commit
    # reference — 'why HEAD' has one sensible reading and refusing it
    # would be pedantry.
    if default_kind is None and _looks_like_revision(body):
        return EntityRef('Commit', body, project, revision, raw)

    ref = EntityRef(default_kind, body, None, revision, raw)
    return ref.with_project(project)


def _looks_like_revision(text: str) -> bool:
    """HEAD, HEAD~3, or a hex blob long enough to be a hash."""
    if text == 'HEAD' or text.startswith('HEAD~') or text.startswith('HEAD^'):
        return True
    if len(text) >= 7 and all(c in '0123456789abcdefABCDEF' for c in text):
        return True
    return False


def parse_many(items, project: Optional[str] = None,
               default_kind: Optional[str] = None) -> List[EntityRef]:
    """Parse a list of references, dropping blanks.

    Blank-dropping is what makes `--refs | --stdin` safe: a trailing
    newline from any upstream command would otherwise parse as an empty
    reference and resolve to nothing, which reads as a missing entity
    rather than as an artefact of piping.
    """
    out: List[EntityRef] = []
    for item in items or ():
        ref = parse(item, project=project, default_kind=default_kind)
        if ref.external_ref:
            out.append(ref)
    return out


# ── resolution ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Resolved:
    """A reference and what it turned out to be.

    `entity_id` None with `reason` set is the normal "nothing here"
    answer, not an exception: commands routinely ask about files that
    exist in git but have never been projected into the graph, and that
    is information rather than failure.
    """
    ref: EntityRef
    entity_id: Optional[int] = None
    label: Optional[str] = None
    reason: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.entity_id is not None


def resolve(ref: EntityRef, default_kind: Optional[str] = None) -> Resolved:
    """Look one reference up in the entity graph.

    Tries the stated kind, then — for a bare reference — the kinds a
    bare string plausibly names, in a fixed order so the answer does not
    depend on dict ordering. File first: a bare argument on this CLI is
    overwhelmingly a path.
    """
    ref = ref.with_kind(default_kind)
    if not ref.external_ref:
        return Resolved(ref, reason='empty reference')

    try:
        import entity_projection
    except Exception as exc:                        # pragma: no cover
        return Resolved(ref, reason=f'entity graph unavailable: {exc}')

    candidates: List[EntityRef] = []
    if ref.kind:
        candidates.append(ref)
    else:
        for kind in ('File', 'Symbol', 'Machine', 'Project'):
            candidates.append(ref.with_kind(kind))

    tried: List[str] = []
    for cand in candidates:
        graph_ref = cand.graph_ref
        if graph_ref is None:
            tried.append(
                f"{cand.kind} (needs a project; pass -p or use "
                f"{cand.kind}/<slug>/{cand.external_ref})")
            continue
        tried.append(f"{cand.kind}/{graph_ref}")
        try:
            eid = entity_projection.entity_id(cand.kind, graph_ref)
        except Exception:
            eid = None
        if eid:
            return Resolved(cand, entity_id=eid, label=_label(eid))
    return Resolved(ref, reason='no entity matched ' + '; '.join(tried))


def _label(entity_id: int) -> Optional[str]:
    try:
        from db_utils import query_one
        row = query_one("SELECT label FROM entities WHERE id = ?",
                        (entity_id,))
        return row['label'] if row else None
    except Exception:
        return None


def resolve_many(refs: List[EntityRef],
                 default_kind: Optional[str] = None) -> List[Resolved]:
    return [resolve(r, default_kind=default_kind) for r in refs]


# ---------------------------------------------------------------------
# "What can I reference?"
#
# Lives here rather than in a command because more than one command
# needs it and this module already owns the reference language. Copying
# it into each caller is the mistake `scanner.classify_path` records
# twice over: a second private copy of one rule is how `.rs` files ended
# up classified as `api_route`.
# ---------------------------------------------------------------------

def sample_ref(kind: str, project: Optional[str] = None) -> str:
    """One real, paste-ready external_ref for a kind.

    A real sample rather than a `<id>` placeholder, because the
    placeholder is wrong for half these kinds: only NUMERIC_KINDS are
    row ids, so `machine:<id>` and `finding:<id>` would both be lies.
    Showing what is actually in the column cannot be wrong about its own
    shape.

    Prefers a ref with something after the last ':' -- Symbol refs are
    '<slug>:<file>:<name>' and the shortest one often has an empty name,
    which reads as a formatting bug rather than as a symbol.
    """
    from db_utils import query_one
    where, params = "kind = ?", [kind]
    if project and kind in PROJECT_SCOPED_KINDS:
        where += " AND external_ref LIKE ? || '/%'"
        params.append(project)
    elif project:
        where += " AND external_ref LIKE ? || ':%'"
        params.append(project)
    row = query_one(
        f"SELECT external_ref FROM entities WHERE {where} "
        f"AND external_ref NOT LIKE '%:' "
        f"ORDER BY length(external_ref) LIMIT 1", tuple(params))
    if not row:
        row = query_one(
            f"SELECT external_ref FROM entities WHERE {where} "
            f"ORDER BY length(external_ref) LIMIT 1", tuple(params))
    return row['external_ref'] if row else '<ref>'


#: Kinds that are not keyed by project, so no -p narrows them. Shown
#: separately because telling a reader to pass -p for a `claim:` would
#: be wrong.
GLOBAL_LISTABLE_KINDS = ('Claim', 'Machine', 'Report', 'EditIntent',
                         'Decision', 'TestRun', 'AgentFinding')


def print_available(command: str, project: Optional[str] = None,
                    note: Optional[str] = None) -> None:
    """Print what can be referenced, for a command given no reference.

    Counts come from the graph rather than from a fixed list, so this
    cannot drift into advertising kinds that were never ingested -- a
    kind nobody has ingested is exactly the one a reader would otherwise
    waste a command discovering.
    """
    from db_utils import query_all

    print(f"\n  templedb {command} — no reference given.\n")
    if note:
        print(f"  {note}\n")

    if project:
        rows = query_all(
            """SELECT kind, COUNT(*) AS n FROM entities
                WHERE external_ref LIKE ? || '/%'
                   OR external_ref LIKE ? || ':%'
             GROUP BY kind ORDER BY n DESC""",
            (project, project))
        if rows:
            print(f"  In project {project}:")
            for r in rows:
                prefix = KIND_TO_PREFIX.get(r['kind'], r['kind'])
                sample = sample_ref(r['kind'], project)
                # Strip the slug that -p re-adds, so the example is
                # paste-ready rather than illustrative.
                if sample and r['kind'] in PROJECT_SCOPED_KINDS:
                    sample = sample[len(project) + 1:]
                print(f"    {r['n']:>6}  {prefix}:{sample}")
            print()
        else:
            print(f"  Project {project} has no entities in the graph yet — "
                  f"try `templedb ingest all`.\n")
    else:
        # Only when the caller has not already said how to supply one.
        # `impact` takes its project POSITIONALLY, so printing "-p
        # <slug>" underneath its own note contradicted it.
        if not note:
            print(f"  No project scope. `-p <slug>` or run from a project "
                  f"root to list a project's files and commits.")
        slugs = query_all(
            "SELECT slug FROM projects WHERE slug IS NOT NULL "
            "ORDER BY slug LIMIT 8")
        if slugs:
            names = ', '.join(s['slug'] for s in slugs)
            print(f"  Projects: {names}"
                  f"{' …' if len(slugs) == 8 else ''}")
        print()

    # Only kinds with rows: an empty kind is a dead end dressed as an
    # option.
    globals_ = query_all(
        "SELECT kind, COUNT(*) AS n FROM entities WHERE kind IN (%s) "
        "GROUP BY kind HAVING n > 0 ORDER BY n DESC"
        % ','.join('?' * len(GLOBAL_LISTABLE_KINDS)),
        GLOBAL_LISTABLE_KINDS)
    if globals_:
        print(f"  Not project-scoped (no -p needed):")
        for r in globals_:
            prefix = KIND_TO_PREFIX.get(r['kind'], r['kind'])
            print(f"    {r['n']:>6}  {prefix}:{sample_ref(r['kind'], None)}")
        print()

    print(f"  Reference forms: file:src/logger.py  symbol:AgentService  "
          f"claim:2604")
    print(f"                   machine:zMothership2  commit:HEAD  "
          f"Kind/slug/path")
    print(f"  Every prefix: {', '.join(sorted(PREFIX_TO_KIND))}\n")
