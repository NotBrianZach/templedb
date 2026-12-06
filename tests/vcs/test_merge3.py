"""The merge engine has to not lose lines.

`_merge_with_diff3` was not a diff3 implementation. It advanced three
cursors in lockstep inside one loop bounded by base, which is a zip of
three lists: correct when all three are the same length and differ only
by substitution, and wrong otherwise. Measured 2026-12-05 against
`git merge-file -p --diff3` on five hand-built cases — one agreement.

The case that mattered: ours appends two lines at EOF, theirs edits line
one. `while i_base < len(base_lines)` ends when base ends and nothing
drained `ours_lines[i_ours:]`, so the appended lines were never emitted
— and with no conflicts recorded the function returned success. No
warning, exit 0, two lines of content that one side wrote and nobody
deleted.

Armed at `cli/commands/file.py` for `file set --if-match` on a moved
base and for `intent apply` on a stale base_revision. It had fired four
times ever (intents 1270/1275/1282/1287, all on `regr-test`, all within
twenty minutes of the rebase feature shipping on 2026-10-27), so it had
never run on real content — while CLAUDE.md told every agent that
`--if-match` costs nothing because a moved base gets three-way merged.
Appending to a file is the most common edit an agent makes.

Three kinds of test here, because no one of them is enough:

  - the five regression cases, with git's verdict recorded inline;
  - a differential sweep against `git merge-file -p --diff3`, on the
    three facts that are decidable across implementations (did both
    report a conflict; is clean output identical; do the invariants
    hold) rather than on marker text, which differs by design;
  - property tests for the two invariants over random edit scripts.
    Both failure modes above are caught by a few hundred random
    triples. They were not caught because nothing generated any.
"""
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / 'src'))

from merge_resolver import merge3, ThreeWayMerge, FileVersion


BASE = "alpha\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"


def L(text):
    return text.splitlines(keepends=True)


def run(base, ours, theirs):
    merged, conflicts = merge3(L(base), L(ours), L(theirs))
    return ''.join(merged), conflicts


# ---------------------------------------------------------------------------
# The two invariants
# ---------------------------------------------------------------------------

def assert_no_invention(base, ours, theirs, merged, conflicts):
    """Every line of a clean result came from one of the three inputs.

    Only meaningful on clean output: a conflict region contains marker
    lines by construction, and _terminate may add a newline to keep a
    marker off the end of an unterminated line.
    """
    if conflicts:
        return
    allowed = set(L(base)) | set(L(ours)) | set(L(theirs))
    for line in L(merged):
        assert line in allowed, f"invented line {line!r}"


def assert_no_silent_loss(base, ours, theirs, merged, conflicts):
    """A line ours added is in the output, or inside a conflict region.

    Counted with multiplicity: `added` is the multiset difference, so
    duplicating an existing line counts as an addition and dropping one
    copy of it is caught. The old engine's EOF truncation shows up here
    as a missing append.
    """
    from collections import Counter

    def norm(text):
        # Trailing newlines are normalised away because _terminate adds
        # one to keep a conflict marker off the end of an unterminated
        # last line. That is a deliberate, marker-only change and it
        # must not read as content loss.
        return Counter(line.rstrip('\n') for line in L(text))

    for side in (ours, theirs):
        added = norm(side) - norm(base)
        present = norm(merged)
        for line, n in added.items():
            assert present[line] >= n, (
                f"lost {n - present[line]} of {n} copies of {line!r} "
                f"that a side added")


def check(base, ours, theirs):
    merged, conflicts = run(base, ours, theirs)
    assert_no_invention(base, ours, theirs, merged, conflicts)
    assert_no_silent_loss(base, ours, theirs, merged, conflicts)
    return merged, conflicts


# ---------------------------------------------------------------------------
# The five cases from the 2026-12-05 report, with git's verdict
# ---------------------------------------------------------------------------

class TestReportCases:

    def test_1_both_substitute_a_different_line(self):
        """git: clean. Old engine: clean — the one case it got right."""
        ours = "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = "alpha\nbravo\ncharlie\ndelta\nECHO\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == "ALPHA\nbravo\ncharlie\ndelta\nECHO\nfoxtrot\n"

    def test_2_insert_plus_a_later_edit(self):
        """git: clean. Old engine: false conflict, and dropped foxtrot.

        The conflict it emitted paired `delta` against `ECHO` — two
        lines neither side touched together — because one insertion had
        permanently desynced the cursors.
        """
        ours = "alpha\nbravo\nNEW\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = "alpha\nbravo\ncharlie\ndelta\nECHO\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == "alpha\nbravo\nNEW\ncharlie\ndelta\nECHO\nfoxtrot\n"

    def test_3_delete_plus_an_adjacent_edit_conflicts_like_git(self):
        """The report has this one wrong, and it is worth pinning.

        It records git as calling "ours deletes a line; theirs edits
        another" clean. Measured 2026-12-05, `git merge-file -p --diff3`
        *conflicts* when the two lines are adjacent — deleting base line
        4 while the other side rewrites base line 3 is one region to
        git, not two. The old engine also conflicted here, but for the
        wrong reason and with a nonsense region (`echo` paired against
        `DELTA`, two lines neither side touched together).

        Matching git rather than being more permissive is deliberate.
        This engine sits behind `file set --if-match`; auto-merging
        something git would refuse is the failure direction that costs
        work.
        """
        ours = "alpha\nbravo\ncharlie\necho\nfoxtrot\n"       # delta gone
        theirs = "alpha\nbravo\nCHARLIE\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert len(conflicts) == 1
        assert conflicts[0]['base'] == 'charlie\ndelta\n'
        assert conflicts[0]['ours'] == 'charlie\n'
        assert conflicts[0]['theirs'] == 'CHARLIE\ndelta\n'

    def test_3b_delete_plus_a_separated_edit_is_clean(self):
        """The same shape with an untouched line between: git clean."""
        ours = "alpha\nbravo\ncharlie\necho\nfoxtrot\n"       # delta gone
        theirs = "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == "ALPHA\nbravo\ncharlie\necho\nfoxtrot\n"

    def test_4_append_at_eof_is_not_silently_dropped(self):
        """The data-loss case. Old engine: success=True, golf/hotel gone.

        This is the regression that matters most: it reported success.
        An append is an insertion at boundary len(base), which the old
        loop could not reach because it terminated when base did.
        """
        ours = BASE + "golf\nhotel\n"
        theirs = "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == ("ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
                          "golf\nhotel\n")

    def test_5_both_edit_the_same_line_conflicts_with_a_base_section(self):
        """git: conflict with a ||||||| base section. Old engine: no base.

        Without the base section you cannot tell an addition from a
        deletion by reading ours and theirs, which makes the conflict
        unresolvable without going back to the database.
        """
        ours = "alpha\nbravo\nOURS\ndelta\necho\nfoxtrot\n"
        theirs = "alpha\nbravo\nTHEIRS\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert len(conflicts) == 1
        assert '<<<<<<< ours' in merged
        assert '||||||| base' in merged
        assert '>>>>>>> theirs' in merged
        assert conflicts[0]['base'] == 'charlie\n'
        assert conflicts[0]['ours'] == 'OURS\n'
        assert conflicts[0]['theirs'] == 'THEIRS\n'


class TestMergeShapes:
    """Cases the five do not cover."""

    def test_one_side_unchanged_takes_the_other_wholesale(self):
        ours = BASE
        theirs = "alpha\nbravo\nCHARLIE\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == theirs

    def test_the_same_edit_on_both_sides_is_not_a_conflict(self):
        """The test a two-way diff cannot make.

        Both sides made the identical change, so there is nothing to
        choose between. The old engine reported these as conflicts
        whenever the lengths lined up.
        """
        same = "alpha\nbravo\nSHARED\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, same, same)
        assert conflicts == []
        assert merged == same

    def test_both_append_different_lines_at_eof_conflicts(self):
        """Two insertions at the same boundary have to collide.

        Emitting ours-then-theirs would be a combination neither side
        wrote — invention, not a merge.
        """
        merged, conflicts = check(BASE, BASE + "golf\n", BASE + "hotel\n")
        assert len(conflicts) == 1
        assert 'golf\n' in merged and 'hotel\n' in merged

    def test_both_insert_the_same_line_at_the_same_point(self):
        both = "alpha\nbravo\nNEW\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, both, both)
        assert conflicts == []
        assert merged == both

    def test_insertions_at_different_points_both_land(self):
        ours = "FIRST\nalpha\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = BASE + "LAST\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == ("FIRST\nalpha\nbravo\ncharlie\ndelta\necho\n"
                          "foxtrot\nLAST\n")

    def test_prepend_on_one_side_and_edit_a_separated_line_on_the_other(self):
        """An insertion at boundary 0 and an edit of base line 1.

        Separated by base line 0, which neither side touched, so the
        two are independent hunks and both apply.
        """
        ours = "ZERO\nalpha\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = "alpha\nBRAVO\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert conflicts == []
        assert merged == ("ZERO\nalpha\nBRAVO\ncharlie\ndelta\necho\n"
                          "foxtrot\n")

    def test_an_insertion_touching_the_other_sides_edit_conflicts(self):
        """Insert at boundary 0 against a rewrite of base line 0.

        They touch, so they are one decision — and `content_for` has to
        claim the insertion at the hunk's left boundary or it vanishes.
        """
        ours = "ZERO\nalpha\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert len(conflicts) == 1
        assert conflicts[0]['ours'] == 'ZERO\nalpha\n'
        assert conflicts[0]['theirs'] == 'ALPHA\n'

    def test_an_insertion_at_a_hunks_right_boundary_is_not_dropped(self):
        """ours rewrites base line 0; theirs inserts right after it.

        The insertion's range is (1,1) and the rewrite's is (0,1), so
        they touch and merge into (0,1) — a hunk whose right boundary is
        exactly where the insertion sits. An insertion rule of
        `lo <= i1 < hi` silently drops it, which is the original
        EOF-truncation bug moved one boundary left.
        """
        ours = "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        theirs = "alpha\nAFTER\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
        merged, conflicts = check(BASE, ours, theirs)
        assert 'AFTER\n' in merged, "the insertion at the right boundary"

    def test_empty_base_with_both_sides_adding(self):
        merged, conflicts = check("", "a\n", "b\n")
        assert len(conflicts) == 1

    def test_empty_base_with_both_sides_adding_the_same_thing(self):
        merged, conflicts = check("", "a\n", "a\n")
        assert conflicts == []
        assert merged == "a\n"

    def test_everything_deleted_on_one_side(self):
        merged, conflicts = check(BASE, "", BASE)
        assert conflicts == []
        assert merged == ""

    def test_no_trailing_newline_keeps_markers_off_the_last_line(self):
        """A marker sharing a line with code is worse than a newline.

        _terminate only ever runs while emitting markers, which is why
        the no-invention invariant holds over clean output without an
        exception for it.
        """
        merged, conflicts = check("a", "b", "c")
        assert len(conflicts) == 1
        for marker in ('<<<<<<< ours', '||||||| base', '=======',
                       '>>>>>>> theirs'):
            assert any(line.strip() == marker for line in merged.splitlines()), \
                f"{marker} is not alone on its line"

    def test_a_clean_merge_of_unterminated_input_invents_nothing(self):
        """The converse: no conflict, so no newline should appear."""
        merged, conflicts = check("a\nb", "a\nb", "a\nB")
        assert conflicts == []
        assert merged == "a\nB"

    def test_repeated_lines_do_not_desync(self):
        """Blank and repeated lines are what autojunk would discard.

        SequenceMatcher's default refuses to match on any line occurring
        in more than 1% of a sequence over 200 lines, which on source
        files means blank lines and `}` stop anchoring the diff and
        hunks swallow untouched code. merge3 passes autojunk=False.
        """
        base = "".join(f"x\n\n" for _ in range(200)) + "tail\n"
        ours = base.replace("tail\n", "TAIL\n")
        theirs = "head\n" + base
        merged, conflicts = check(base, ours, theirs)
        assert conflicts == []
        assert merged == "head\n" + base.replace("tail\n", "TAIL\n")


class TestThreeWayMergeWiring:
    """The class the two live call sites actually use."""

    def _merge(self, base, ours, theirs):
        m = ThreeWayMerge()
        return m.merge_files(
            'f.txt',
            FileVersion(content=ours, hash='o', source='ours'),
            FileVersion(content=theirs, hash='t', source='theirs'),
            FileVersion(content=base, hash='b', source='base'))

    def test_the_append_case_through_merge_files(self):
        """The shape `file set --if-match` and `intent apply` hit."""
        ok, merged, conflict = self._merge(
            BASE, BASE + "golf\nhotel\n",
            "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n")
        assert ok is True
        assert conflict is None
        assert merged.endswith("golf\nhotel\n")

    def test_a_real_conflict_still_reports_failure(self):
        ok, merged, conflict = self._merge(
            BASE, "alpha\nOURS\ncharlie\ndelta\necho\nfoxtrot\n",
            "alpha\nTHEIRS\ncharlie\ndelta\necho\nfoxtrot\n")
        assert ok is False
        assert conflict is not None
        assert '<<<<<<< ours' in merged

    def test_identical_hashes_short_circuit_before_the_engine(self):
        """merge_files takes the other side when one matches base."""
        m = ThreeWayMerge()
        ok, merged, conflict = m.merge_files(
            'f.txt',
            FileVersion(content=BASE, hash='same', source='ours'),
            FileVersion(content="x\n", hash='t', source='theirs'),
            FileVersion(content=BASE, hash='same', source='base'))
        assert ok is True
        assert merged == "x\n"


# ---------------------------------------------------------------------------
# Differential against git merge-file
# ---------------------------------------------------------------------------

GIT = shutil.which('git')


def git_merge_file(base, ours, theirs):
    """(clean, output) from `git merge-file -p --diff3`.

    Exit 0 means clean; a positive exit is the number of conflicts.
    """
    with tempfile.TemporaryDirectory() as d:
        p = {}
        for name, text in (('base', base), ('ours', ours), ('theirs', theirs)):
            p[name] = os.path.join(d, name)
            Path(p[name]).write_text(text)
        r = subprocess.run(
            [GIT, 'merge-file', '-p', '--diff3',
             p['ours'], p['base'], p['theirs']],
            capture_output=True, text=True)
        if r.returncode < 0:
            pytest.skip(f"git merge-file died: {r.stderr}")
        return r.returncode == 0, r.stdout


def _random_edit(lines, rng):
    """One insert, delete or replace at a random offset."""
    out = list(lines)
    if not out:
        return [f"new{rng.randrange(100)}\n"]
    op = rng.choice(('insert', 'delete', 'replace'))
    i = rng.randrange(len(out))
    if op == 'insert':
        out.insert(i, f"ins{rng.randrange(100)}\n")
    elif op == 'delete':
        del out[i]
    else:
        out[i] = f"rep{rng.randrange(100)}\n"
    return out


def _triples(n, seed=20261205):
    """n (base, ours, theirs) triples from random edit scripts."""
    rng = random.Random(seed)
    for _ in range(n):
        base = [f"line{i}\n" for i in range(rng.randrange(1, 12))]
        ours, theirs = list(base), list(base)
        for _ in range(rng.randrange(1, 4)):
            ours = _random_edit(ours, rng)
        for _ in range(rng.randrange(1, 4)):
            theirs = _random_edit(theirs, rng)
        yield ''.join(base), ''.join(ours), ''.join(theirs)


class TestInvariantsOverRandomTriples:
    """The two invariants, over 400 random triples.

    Not compared against git here — just the invariants, which hold
    regardless of how an implementation chooses to draw hunk
    boundaries. Both of the old engine's failure modes fall out of this
    within a few dozen triples.
    """

    def test_invariants_hold(self):
        for base, ours, theirs in _triples(400):
            merged, conflicts = run(base, ours, theirs)
            assert_no_invention(base, ours, theirs, merged, conflicts)
            assert_no_silent_loss(base, ours, theirs, merged, conflicts)


@pytest.mark.skipif(not GIT, reason="git not on PATH")
class TestDifferentialAgainstGit:
    """Three decidable facts, not byte equality.

    Marker text and labels differ by design — `ours`/`theirs` against
    git's filenames — so a golden-output test would compare the one
    thing that is allowed to differ. What is comparable: whether both
    call it clean, and whether clean output agrees.
    """

    def test_clean_output_agrees_with_git(self):
        disagreements = []
        for base, ours, theirs in _triples(300):
            mine, conflicts = run(base, ours, theirs)
            git_clean, git_out = git_merge_file(base, ours, theirs)
            mine_clean = not conflicts
            if mine_clean != git_clean:
                disagreements.append(
                    ('verdict', base, ours, theirs, mine_clean, git_clean))
            elif mine_clean and mine != git_out:
                disagreements.append(
                    ('content', base, ours, theirs, mine, git_out))
        assert not disagreements, (
            f"{len(disagreements)} disagreement(s) with git merge-file; "
            f"first: {disagreements[0]!r}")

    def test_the_five_report_cases_agree_with_git(self):
        cases = [
            ("ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n",
             "alpha\nbravo\ncharlie\ndelta\nECHO\nfoxtrot\n"),
            ("alpha\nbravo\nNEW\ncharlie\ndelta\necho\nfoxtrot\n",
             "alpha\nbravo\ncharlie\ndelta\nECHO\nfoxtrot\n"),
            ("alpha\nbravo\ncharlie\necho\nfoxtrot\n",
             "alpha\nbravo\nCHARLIE\ndelta\necho\nfoxtrot\n"),
            (BASE + "golf\nhotel\n",
             "ALPHA\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"),
            ("alpha\nbravo\nOURS\ndelta\necho\nfoxtrot\n",
             "alpha\nbravo\nTHEIRS\ndelta\necho\nfoxtrot\n"),
        ]
        for n, (ours, theirs) in enumerate(cases, 1):
            mine, conflicts = run(BASE, ours, theirs)
            git_clean, git_out = git_merge_file(BASE, ours, theirs)
            assert (not conflicts) == git_clean, f"case {n}: verdict differs"
            if git_clean:
                assert mine == git_out, f"case {n}: clean output differs"


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
