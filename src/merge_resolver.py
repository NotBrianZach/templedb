#!/usr/bin/env python3
"""
Merge Resolution System

Handles three-way merge conflicts with AI assistance and human override.
Supports merging changes from external git repos or between checkouts.
"""

import difflib
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

from logger import get_logger

logger = get_logger(__name__)


class ConflictType(Enum):
    """Types of merge conflicts"""
    BOTH_MODIFIED = "both_modified"  # Both sides modified same file
    MODIFY_DELETE = "modify_delete"   # One modified, other deleted
    BOTH_ADDED = "both_added"         # Both added same file path
    CONTENT_CONFLICT = "content_conflict"  # Line-level conflicts within file


@dataclass
class FileVersion:
    """Represents a version of a file"""
    content: str
    hash: str
    source: str  # 'ours', 'theirs', 'base'
    author: Optional[str] = None
    timestamp: Optional[str] = None


@dataclass
class MergeConflict:
    """Represents a merge conflict"""
    file_path: str
    conflict_type: ConflictType
    ours: Optional[FileVersion] = None
    theirs: Optional[FileVersion] = None
    base: Optional[FileVersion] = None
    conflict_markers: Optional[str] = None
    ai_suggestion: Optional[str] = None
    ai_confidence: Optional[str] = None
    ai_reasoning: Optional[str] = None


@dataclass
class MergeResult:
    """Result of a merge operation"""
    success: bool
    conflicts: List[MergeConflict]
    auto_merged: List[str]  # Files merged automatically
    error_message: Optional[str] = None


def _terminate(lines: List[str]) -> None:
    """Give the last line a newline so a marker cannot glue onto it.

    In place, and only ever called while emitting conflict markers —
    never on conflict-free output, which is why the no-invention
    invariant can be stated over that output without an exception. A
    file whose last line has no terminator is the one case where a
    marker and real content would otherwise share a line, and `<<<<<<<
    ours` in the middle of a line of code is worse than a newline this
    did not strictly have.
    """
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'


class _Side:
    """One side's diff against base, as opcodes plus its change ranges.

    `changes` is the list of base ranges this side did not carry through
    unchanged — `(lo, hi)` per non-equal opcode, zero-width for a pure
    insertion. Those ranges, not runs of modified base lines, are what
    hunks are built from: two changes that merely *touch* (ours deletes
    base line 3, theirs rewrites base line 2) are independent and must
    stay independent. Building hunks from runs of modified lines merges
    them, and the result is a conflict in code where the two sides never
    disagreed — which was failure case 3 in the 2026-12-05 measurement,
    and is the easiest thing to get wrong here.

    autojunk=False matters and is not a style choice. SequenceMatcher's
    default treats any line occurring in more than 1% of a sequence over
    200 lines as junk and refuses to match on it — which on real source
    files means blank lines, `}`, `)` and `import` lines stop anchoring
    the diff, and hunks grow to swallow the unanchored regions between
    them. A merge built on that reports conflicts in untouched code.
    """

    def __init__(self, base: List[str], side: List[str]):
        self.side = side
        self.ops = difflib.SequenceMatcher(
            None, base, side, autojunk=False).get_opcodes()
        self.changes = [(i1, i2) for tag, i1, i2, _, _ in self.ops
                        if tag != 'equal']

    def content_for(self, lo: int, hi: int) -> List[str]:
        """This side's content for the base range [lo, hi).

        Reconstructed from the opcodes rather than read off an index
        map. The map version cannot express the split above: once a hunk
        boundary falls inside the *other* side's changed region, there
        is no aligned index to look up, so the two formulations are not
        interchangeable.

        Callers must only pass ranges that contain whole changes of this
        side — which hunk construction guarantees, since it merges any
        change that overlaps the range. A partially-cut change would
        emit half a replacement.

        An insertion at boundary `hi` belongs to the next hunk, not this
        one; the exception is the zero-width hunk (lo == hi), which
        exists precisely to settle insertions at that boundary.
        """
        out: List[str] = []
        for tag, i1, i2, j1, j2 in self.ops:
            if tag == 'equal':
                a, b = max(i1, lo), min(i2, hi)
                if a < b:
                    out.extend(self.side[j1 + (a - i1):j1 + (b - i1)])
            elif i1 == i2:
                # Insertions at either boundary belong to this hunk, and
                # cannot be double-counted: _hunks merges any two ranges
                # that touch, so distinct hunks are strictly separated
                # (next lo > prev hi) and no boundary is shared. Every
                # insertion is itself a zero-width range in `changes`,
                # so it always lands inside exactly one hunk.
                if lo <= i1 <= hi:
                    out.extend(self.side[j1:j2])
            elif lo <= i1 and i2 <= hi:
                out.extend(self.side[j1:j2])
        return out


def _hunks(so: '_Side', st: '_Side') -> List[Tuple[int, int]]:
    """Base ranges where the two sides' changes have to be reconciled.

    Every change from either side, merged when the ranges overlap *or
    merely touch* (`lo <= prev_hi`). Touching has to merge, for two
    independent reasons:

      - Both sides inserting at the same boundary is a real collision.
        Those are zero-width ranges, so a strict-overlap test is false
        for them and they would be settled separately — emitting ours
        then theirs, a combination neither side wrote.
      - It is what `git merge-file` does, which matters because git is
        the oracle. Measured 2026-12-05: ours deleting base line 4 while
        theirs rewrites base line 3 is a *conflict* in git, and merges
        cleanly only once an untouched line separates them.

    The 2026-12-05 report records git as calling that adjacent case
    clean; it does not. Diverging the other way would be worse than a
    failed differential test — being more willing to auto-merge than
    git, in the engine behind `--if-match`, is the risk this whole
    change exists to remove.

    Touching-merges also makes hunks strictly separated (next lo > prev
    hi), which is what lets `content_for` claim insertions at both of
    its boundaries without double-counting.
    """
    hunks: List[Tuple[int, int]] = []
    for lo, hi in sorted(so.changes + st.changes):
        if hunks and lo <= hunks[-1][1]:
            hunks[-1] = (hunks[-1][0], max(hunks[-1][1], hi))
            continue
        hunks.append((lo, hi))
    return hunks


def merge3(
    base: List[str],
    ours: List[str],
    theirs: List[str],
    ours_label: str = 'ours',
    theirs_label: str = 'theirs',
) -> Tuple[List[str], List[Dict]]:
    """Longest-common-subsequence diff3.

    Returns (merged_lines, conflicts). `conflicts` is empty exactly when
    the merge is clean; each entry carries the three sides of one region
    so a caller can render or record them without re-deriving anything.

    Lines are expected with line endings kept (`splitlines(keepends=True)`).
    """
    so = _Side(base, ours)
    st = _Side(base, theirs)

    out: List[str] = []
    conflicts: List[Dict] = []

    def settle(b_slice, o_slice, t_slice):
        """Emit one hunk, or record it as a conflict.

        The three equality tests are the whole point of a three-way
        merge, and the third is the one a two-way diff cannot make: when
        both sides made the *same* edit there is nothing to choose
        between, so it is not a conflict. The old code reported those as
        conflicts whenever the lengths happened to line up.
        """
        if o_slice == b_slice:
            out.extend(t_slice)
            return
        if t_slice == b_slice:
            out.extend(o_slice)
            return
        if o_slice == t_slice:
            out.extend(o_slice)
            return

        # Genuinely divergent. Emit all three sides and invent nothing.
        # The `|||||||` base section is diff3's, and the reason to keep
        # it is that a conflict with no base is unresolvable without
        # going back to the database: you cannot tell an addition from a
        # deletion by looking at ours and theirs alone.
        _terminate(out)
        out.append(f'<<<<<<< {ours_label}\n')
        out.extend(o_slice)
        _terminate(out)
        out.append('||||||| base\n')
        out.extend(b_slice)
        _terminate(out)
        out.append('=======\n')
        out.extend(t_slice)
        _terminate(out)
        out.append(f'>>>>>>> {theirs_label}\n')
        conflicts.append({
            'line': len(out),
            'base': ''.join(b_slice),
            'ours': ''.join(o_slice),
            'theirs': ''.join(t_slice),
        })

    # Walk base once, emitting the untouched stretches between hunks
    # verbatim. `lo == hi` is the pure-insertion hunk: content that
    # corresponds to no base line at all, which the old loop had nowhere
    # to put because it only ever stepped forward through base — and is
    # why an append (an insertion at boundary len(base)) vanished.
    pos = 0
    for lo, hi in _hunks(so, st):
        out.extend(base[pos:lo])
        settle(base[lo:hi], so.content_for(lo, hi), st.content_for(lo, hi))
        pos = hi
    out.extend(base[pos:])

    return out, conflicts


class ThreeWayMerge:
    """Performs three-way merge with conflict detection"""

    def __init__(self):
        pass

    def merge_files(
        self,
        file_path: str,
        ours: FileVersion,
        theirs: FileVersion,
        base: Optional[FileVersion] = None
    ) -> Tuple[bool, Optional[str], Optional[MergeConflict]]:
        """
        Perform three-way merge on a single file.

        Args:
            file_path: Path to file being merged
            ours: Our version
            theirs: Their version
            base: Common ancestor version (if available)

        Returns:
            Tuple of (success, merged_content, conflict)
        """
        # If no base, can't do three-way merge
        if not base:
            return self._two_way_merge(file_path, ours, theirs)

        # If either version matches base, take the other
        if ours.hash == base.hash:
            logger.debug(f"{file_path}: Taking theirs (ours unchanged)")
            return True, theirs.content, None

        if theirs.hash == base.hash:
            logger.debug(f"{file_path}: Taking ours (theirs unchanged)")
            return True, ours.content, None

        # Both changed - need to merge
        return self._merge_with_diff3(file_path, ours, theirs, base)

    def _two_way_merge(
        self,
        file_path: str,
        ours: FileVersion,
        theirs: FileVersion
    ) -> Tuple[bool, Optional[str], Optional[MergeConflict]]:
        """Two-way merge when no base is available"""

        # If identical, no conflict
        if ours.hash == theirs.hash:
            return True, ours.content, None

        # Otherwise, it's a conflict
        conflict = MergeConflict(
            file_path=file_path,
            conflict_type=ConflictType.BOTH_MODIFIED,
            ours=ours,
            theirs=theirs,
            base=None
        )

        # Generate conflict markers
        conflict.conflict_markers = self._generate_conflict_markers(
            file_path, ours.content, theirs.content, None
        )

        return False, conflict.conflict_markers, conflict

    def _merge_with_diff3(
        self,
        file_path: str,
        ours: FileVersion,
        theirs: FileVersion,
        base: FileVersion
    ) -> Tuple[bool, Optional[str], Optional[MergeConflict]]:
        """Three-way merge using the diff3 algorithm.

        What was here before advanced three cursors in lockstep inside
        one loop bounded by `base`, which is a zip of three lists rather
        than a merge. It was correct in exactly one case — all three the
        same length, differing only by substitution — and wrong in three
        measurable ways (reproduced 2026-12-05 against
        `git merge-file -p --diff3`):

          (a) every branch incremented all three indices, so a single
              insertion on one side shifted that side's cursor
              permanently out of alignment and every comparison after it
              was between unrelated lines. That is where the nonsense
              conflict regions came from — `delta` paired against `ECHO`
              with neither side having touched either.
          (b) `while i_base < len(base_lines)` with no drain of
              `ours_lines[i_ours:]`, so **lines appended at EOF were
              never emitted** — and with `conflicts` empty the function
              returned success. Append two lines, merge, get silence and
              exit 0. Appending is the most common edit an agent makes,
              and CLAUDE.md tells every agent that `--if-match` "costs
              you nothing" because a moved base is three-way merged
              rather than refused. This was the engine behind that
              promise.
          (c) the two `unified_diff` results were computed and then
              never read. The information needed for a correct merge was
              produced and discarded two lines above the broken loop.

        The replacement aligns on *stable* regions — base lines that
        neither side deleted or replaced — which is what makes it a
        merge: between two stable lines each side's edit is recovered as
        a whole, so an insertion on one side and an edit on the other
        land in different hunks instead of desyncing a cursor.

        Two invariants, both violated by the old code and both property
        tested:

          1. **No invention.** Every line of a conflict-free result
             appears in base, ours or theirs. (a) violated this by
             construction once the indices drifted.
          2. **No silent loss.** A line present in ours and absent from
             base is either in the output or inside a conflict region.
             (b) violated this.
        """
        ours_lines = ours.content.splitlines(keepends=True)
        theirs_lines = theirs.content.splitlines(keepends=True)
        base_lines = base.content.splitlines(keepends=True)

        merged_lines, conflicts = merge3(base_lines, ours_lines, theirs_lines)

        if not conflicts:
            return True, ''.join(merged_lines), None

        conflict = MergeConflict(
            file_path=file_path,
            conflict_type=ConflictType.CONTENT_CONFLICT,
            ours=ours,
            theirs=theirs,
            base=base,
            conflict_markers=''.join(merged_lines)
        )

        return False, ''.join(merged_lines), conflict

    def _generate_conflict_markers(
        self,
        file_path: str,
        ours_content: str,
        theirs_content: str,
        base_content: Optional[str]
    ) -> str:
        """Generate conflict markers for manual resolution"""

        lines = [
            f"<<<<<<< ours\n",
            ours_content,
            f"\n=======\n",
            theirs_content,
            f"\n>>>>>>> theirs\n"
        ]

        if base_content:
            lines.insert(3, f"\n||||||| base\n")
            lines.insert(4, base_content)

        return ''.join(lines)


class AIMergeAssistant:
    """Provides AI-assisted merge suggestions"""

    def __init__(self, llm_client=None):
        """
        Initialize AI merge assistant

        Args:
            llm_client: Optional LLM client (Claude, GPT, etc.)
                       If None, will attempt to use MCP or environment
        """
        self.llm_client = llm_client

    def suggest_resolution(self, conflict: MergeConflict) -> MergeConflict:
        """
        Ask AI to suggest merge resolution

        Args:
            conflict: Conflict to resolve

        Returns:
            Updated conflict with AI suggestion
        """

        if not self.llm_client:
            logger.warning("No LLM client available for AI merge assistance")
            return conflict

        # Build prompt for AI
        prompt = self._build_merge_prompt(conflict)

        try:
            # Call LLM
            response = self.llm_client.complete(prompt)

            # Parse response
            suggestion = self._parse_ai_response(response)

            # Update conflict with suggestion
            conflict.ai_suggestion = suggestion.get('merged_content')
            conflict.ai_confidence = suggestion.get('confidence')
            conflict.ai_reasoning = suggestion.get('reasoning')

            logger.info(f"AI suggestion for {conflict.file_path}: {conflict.ai_confidence} confidence")

        except Exception as e:
            logger.error(f"AI merge suggestion failed: {e}")

        return conflict

    def _build_merge_prompt(self, conflict: MergeConflict) -> str:
        """Build prompt for AI merge assistance"""

        prompt_parts = [
            "You are assisting with a merge conflict resolution.",
            f"File: {conflict.file_path}",
            "",
            "## Conflict Details",
            ""
        ]

        if conflict.base:
            prompt_parts.extend([
                "### Base Version (common ancestor):",
                "```",
                conflict.base.content,
                "```",
                ""
            ])

        if conflict.ours:
            author_info = f" (by {conflict.ours.author})" if conflict.ours.author else ""
            prompt_parts.extend([
                f"### Our Version{author_info}:",
                "```",
                conflict.ours.content,
                "```",
                ""
            ])

        if conflict.theirs:
            author_info = f" (by {conflict.theirs.author})" if conflict.theirs.author else ""
            prompt_parts.extend([
                f"### Their Version{author_info}:",
                "```",
                conflict.theirs.content,
                "```",
                ""
            ])

        prompt_parts.extend([
            "## Task",
            "",
            "Please suggest a merged version that:",
            "1. Preserves intent from both versions where possible",
            "2. Resolves conflicts by choosing the most appropriate version",
            "3. Maintains code correctness and style",
            "",
            "Respond in JSON format:",
            "```json",
            "{",
            '  "merged_content": "... merged file content ...",',
            '  "confidence": "low|medium|high",',
            '  "reasoning": "explanation of merge decisions"',
            "}",
            "```"
        ])

        return '\n'.join(prompt_parts)

    def _parse_ai_response(self, response: str) -> Dict:
        """Parse AI response into structured format"""
        import json
        import re

        # Try to extract JSON from response
        json_match = re.search(r'```json\s*(\{.*?\})\s*```', response, re.DOTALL)

        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        # Fallback: return response as reasoning
        return {
            'merged_content': None,
            'confidence': 'low',
            'reasoning': response
        }


class MergeResolver:
    """High-level merge resolver with AI assistance"""

    def __init__(self, llm_client=None):
        """
        Initialize merge resolver

        Args:
            llm_client: Optional LLM client for AI assistance
        """
        self.three_way = ThreeWayMerge()
        self.ai_assistant = AIMergeAssistant(llm_client)

    def resolve_conflicts(
        self,
        conflicts: List[MergeConflict],
        strategy: str = 'ai-assisted'
    ) -> List[MergeConflict]:
        """
        Resolve conflicts using specified strategy

        Args:
            conflicts: List of conflicts to resolve
            strategy: Resolution strategy:
                     - 'ai-assisted': AI suggests, human reviews
                     - 'ours': Always take our version
                     - 'theirs': Always take their version
                     - 'manual': No automatic resolution

        Returns:
            List of conflicts with resolutions
        """

        resolved = []

        for conflict in conflicts:
            if strategy == 'ai-assisted':
                conflict = self.ai_assistant.suggest_resolution(conflict)
            elif strategy == 'ours':
                if conflict.ours:
                    conflict.ai_suggestion = conflict.ours.content
                    conflict.ai_confidence = 'high'
                    conflict.ai_reasoning = 'Using our version (strategy: ours)'
            elif strategy == 'theirs':
                if conflict.theirs:
                    conflict.ai_suggestion = conflict.theirs.content
                    conflict.ai_confidence = 'high'
                    conflict.ai_reasoning = 'Using their version (strategy: theirs)'

            resolved.append(conflict)

        return resolved

    def merge_file_versions(
        self,
        file_path: str,
        ours_content: str,
        ours_hash: str,
        theirs_content: str,
        theirs_hash: str,
        base_content: Optional[str] = None,
        base_hash: Optional[str] = None,
        metadata: Optional[Dict] = None
    ) -> Tuple[bool, Optional[str], Optional[MergeConflict]]:
        """
        Merge two versions of a file

        Args:
            file_path: Path to file
            ours_content: Our version content
            ours_hash: Our version hash
            theirs_content: Their version content
            theirs_hash: Their version hash
            base_content: Base version content (optional)
            base_hash: Base version hash (optional)
            metadata: Additional metadata (authors, timestamps, etc.)

        Returns:
            Tuple of (success, merged_content, conflict)
        """

        metadata = metadata or {}

        ours = FileVersion(
            content=ours_content,
            hash=ours_hash,
            source='ours',
            author=metadata.get('ours_author'),
            timestamp=metadata.get('ours_timestamp')
        )

        theirs = FileVersion(
            content=theirs_content,
            hash=theirs_hash,
            source='theirs',
            author=metadata.get('theirs_author'),
            timestamp=metadata.get('theirs_timestamp')
        )

        base = None
        if base_content and base_hash:
            base = FileVersion(
                content=base_content,
                hash=base_hash,
                source='base',
                author=metadata.get('base_author'),
                timestamp=metadata.get('base_timestamp')
            )

        return self.three_way.merge_files(file_path, ours, theirs, base)
