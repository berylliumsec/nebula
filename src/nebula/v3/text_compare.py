"""Bounded text comparison for the browser research tools.

``difflib`` compares character by character in quadratic time or worse, and by
default ignores every character that is common in a long text, which scores two
almost equal texts as unrelated. Similarity here is the longest sequence of
characters both texts have in the same order, and the work is bounded without
guessing: a share that could not be computed exactly is a lower bound and says
so.
"""

from __future__ import annotations

import difflib
from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence

# Character pairs an exact comparison may examine, over the whole call.
EXACT_CELLS = 6_000_000_000
BLOCK = 16
# Line pairs with equal text that an exact line diff may examine.
DIFF_PAIRS = 5_000_000
DIFF_LINES = 2_000


def _common_prefix(left: Sequence, right: Sequence, start: int, other: int) -> int:
    """How far ``left[start:]`` and ``right[other:]`` agree."""
    limit = min(len(left) - start, len(right) - other)
    done, step = 0, 64
    while done < limit:
        size = min(step, limit - done)
        a, b = start + done, other + done
        if left[a : a + size] == right[b : b + size]:
            done += size
            step *= 2
        elif size == 1:
            break
        else:
            step = size // 2
    return done


def _trim(left: Sequence, right: Sequence) -> tuple[int, int]:
    """Lengths of the common prefix and of the common suffix after it."""
    prefix = _common_prefix(left, right, 0, 0)
    a, b = left[prefix:], right[prefix:]
    return prefix, _common_prefix(a[::-1], b[::-1], 0, 0)


def _longest_common(left: str, right: str) -> int:
    """Length of the longest common subsequence.

    Bit-parallel dynamic programming (Hyyrö 2004): one integer holds a row, so
    each step compares one character with the whole other text.
    """
    if len(left) > len(right):
        left, right = right, left
    size = len(right)
    rows = {character: bytearray(size // 8 + 1) for character in set(left)}
    for at, character in enumerate(right):
        row = rows.get(character)
        if row is not None:
            row[at >> 3] |= 1 << (at & 7)
    masks = {key: int.from_bytes(row, "little") for key, row in rows.items()}
    full = (1 << size) - 1
    state = full
    for character in left:
        hit = state & masks[character]
        state = ((state + hit) | (state - hit)) & full
    return size - state.bit_count()


class _Similarity:
    def __init__(self) -> None:
        self.cells = EXACT_CELLS
        self.exact = True

    def matched(self, left: str, right: str, *, split: bool = True) -> int:
        """Characters the two texts share in the same order."""
        prefix, suffix = _trim(left, right)
        left = left[prefix : len(left) - suffix]
        right = right[prefix : len(right) - suffix]
        total = prefix + suffix
        if not left or not right:
            return total
        if len(left) * len(right) <= self.cells:
            self.cells -= len(left) * len(right)
            return total + _longest_common(left, right)
        self.exact = False
        if split:
            anchors = self._anchors(left, right)
            if anchors:
                a = b = 0
                for start, other, size in anchors:
                    total += self.matched(left[a:start], right[b:other]) + size
                    a, b = start + size, other + size
                return total + self.matched(left[a:], right[b:])
        return total + self._in_order(left, right)

    @staticmethod
    def _anchors(left: str, right: str) -> list[tuple[int, int, int]]:
        """Blocks that occur once in ``right``'s grid, in order in both texts."""
        grid = range(0, len(right) - BLOCK + 1, BLOCK)
        counts = Counter(right[at : at + BLOCK] for at in grid)
        where = {
            right[at : at + BLOCK]: at
            for at in grid
            if counts[right[at : at + BLOCK]] == 1
        }
        hits: dict[int, int] = {}
        repeated: set[int] = set()
        for at in range(len(left) - BLOCK + 1):
            other = where.get(left[at : at + BLOCK])
            if other is None:
                continue
            if other in hits:
                repeated.add(other)
            hits[other] = at
        pairs = sorted(
            (at, other) for other, at in hits.items() if other not in repeated
        )
        # Longest increasing run of positions in the right text.
        tails: list[int] = []
        ends: list[int] = []
        previous: list[int] = []
        for index, (_at, other) in enumerate(pairs):
            slot = bisect_left(tails, other)
            previous.append(ends[slot - 1] if slot else -1)
            if slot == len(tails):
                tails.append(other)
                ends.append(index)
            else:
                tails[slot], ends[slot] = other, index
        chain: list[tuple[int, int]] = []
        index = ends[-1] if ends else -1
        while index >= 0:
            chain.append(pairs[index])
            index = previous[index]
        found: list[tuple[int, int, int]] = []
        a = b = 0
        for start, other in reversed(chain):
            if start < a or other < b:
                continue
            size = _common_prefix(left, right, start, other)
            found.append((start, other, size))
            a, b = start + size, other + size
        return found

    @staticmethod
    def _in_order(left: str, right: str) -> int:
        """Match repeated blocks left to right; each text is read once."""
        where: dict[str, list[int]] = {}
        for at in range(len(right) - BLOCK, -1, -1):
            # Popped from the end, so the nearest later position is last.
            where.setdefault(right[at : at + BLOCK], []).append(at)
        total = a = b = 0
        while a <= len(left) - BLOCK:
            places = where.get(left[a : a + BLOCK])
            while places and places[-1] < b:
                places.pop()
            if not places:
                a += 1
                continue
            size = _common_prefix(left, right, a, places[-1])
            b = places[-1] + size
            a += size
            total += size
        return total


def similarity(left: str, right: str) -> tuple[float, bool]:
    """Share of both texts that matches in order, and whether it is exact.

    1.0 means equal and 0.0 nothing in common. When the texts differ too much
    to compare every character, the share is a lower bound.
    """
    if not left and not right:
        return 1.0, True
    measure = _Similarity()
    matched = measure.matched(left, right)
    return 2.0 * matched / (len(left) + len(right)), measure.exact


def line_diff(left: str, right: str, limit: int) -> tuple[list[str], bool]:
    """A unified diff of at most ``limit`` lines, and whether it is cut short."""
    a, b = left.splitlines(), right.splitlines()
    prefix, suffix = _trim(a, b)
    counts = Counter(b[prefix : len(b) - suffix])
    pairs = sum(counts[line] for line in a[prefix : len(a) - suffix])
    cut = pairs > DIFF_PAIRS
    if cut:
        # Texts that repeat the same lines throughout: show where they start
        # to differ instead of aligning every repetition with every other.
        a, b = a[: prefix + DIFF_LINES], b[: prefix + DIFF_LINES]
    diff: list[str] = []
    for line in difflib.unified_diff(
        a, b, fromfile="left", tofile="right", lineterm=""
    ):
        if len(diff) == limit:
            return diff, True
        diff.append(line)
    return diff, cut
