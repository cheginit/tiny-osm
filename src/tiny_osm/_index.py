"""Spatial indexes and sweeps over ring edges.

Box pairing, stabbing structures for point location, and the Bentley-Ottmann style sweep
that finds where edges touch or cross.
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import partial
from itertools import islice, pairwise, takewhile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

from tiny_osm._grid import _Box, _crossing, _on_segment, _Point, _Ring, _turn

# Pairs per box, past which `_touching_boxes` gives up on boxes that overlap heavily.
_BOX_PAIRS = 64


def _touching_boxes(boxes: list[_Box], *, bounded: bool = False) -> list[tuple[int, int]] | None:
    """Pairs of boxes ``(xmin, xmax, ymin, ymax)`` that overlap or touch.

    A sweep in x keeps the open boxes in rows about one box tall, so a box meets only the
    open boxes in its own rows. The sweep runs in y instead when boxes then cross fewer rows.
    When *bounded*, None past ``_BOX_PAIRS`` pairs per box.
    """

    def crossings(lo: int) -> tuple[int, int]:
        sizes = sorted(b[lo + 1] - b[lo] for b in boxes)
        span = max(b[lo + 1] for b in boxes) - min(b[lo] for b in boxes)
        size = max(sizes[len(sizes) // 2], span // len(boxes)) or 1
        return sum(b[lo + 1] // size - b[lo] // size for b in boxes), size

    (crossed, height), (crossed_in_y, width) = crossings(2), crossings(0)
    if crossed_in_y < crossed:
        boxes, height = [(y0, y1, x0, x1) for x0, x1, y0, y1 in boxes], width
    rows: dict[int, list[int]] = defaultdict(list)
    pairs: list[tuple[int, int]] = []
    limit = _BOX_PAIRS * len(boxes) + 4096 if bounded else len(boxes) ** 2
    for i in sorted(range(len(boxes)), key=lambda i: boxes[i][0]):
        x0, _, y0, y1 = boxes[i]
        first = y0 // height
        for row in range(first, y1 // height + 1):
            open_boxes = rows[row] = [j for j in rows[row] if boxes[j][1] >= x0]
            pairs += [
                (i, j)
                for j in open_boxes
                if boxes[j][2] <= y1
                and y0 <= boxes[j][3]
                and max(first, boxes[j][2] // height) == row  # the pair's first shared row
            ]
            open_boxes.append(i)
        if len(pairs) > limit:
            return None
    return pairs


class _Spans:
    """A centered interval tree over spans ``(lo, hi, item)``, for the items whose span holds x."""

    def __init__(self, spans: list[tuple[int, int, int]]) -> None:
        ends = sorted(x for lo, hi, _ in spans for x in (lo, hi))
        self.center = ends[len(ends) // 2] if ends else 0
        mid = [s for s in spans if s[0] <= self.center <= s[1]]
        self.by_lo = sorted(mid)
        self.by_hi = sorted(mid, key=lambda s: s[1], reverse=True)
        left = [s for s in spans if s[1] < self.center]
        right = [s for s in spans if s[0] > self.center]
        self.left = _Spans(left) if left else None
        self.right = _Spans(right) if right else None

    def holding(self, x: float) -> Iterator[int]:
        node: _Spans | None = self
        while node is not None:
            if x < node.center:
                yield from (s[2] for s in takewhile(lambda s: s[0] <= x, node.by_lo))
                node = node.left
            elif x > node.center:
                yield from (s[2] for s in takewhile(lambda s: s[1] >= x, node.by_hi))
                node = node.right
            else:
                yield from (s[2] for s in node.by_lo)
                node = None


class _Chains:
    """A ring cut into chains monotone in both x and y, so a chain's ends bound its box.

    Each chain lists its vertices by ascending x, with the ring index of its first vertex
    and the step, 1 or -1, to the next one's.  A monotone chain cannot cross itself.
    """

    def _add(self, ring: _Ring, start: int, end: int, kind: tuple[bool, bool]) -> None:
        self.kinds.append(kind)
        if kind[0]:
            self.chains.append((ring[start : end + 1], start, 1))
        else:
            self.chains.append((ring[start : end + 1][::-1], end, -1))

    def __init__(self, ring: _Ring) -> None:
        self.chains: list[tuple[_Ring, int, int]] = []
        # Whether x and y rise along each chain in ring order.
        self.kinds: list[tuple[bool, bool]] = []
        (x0, y0), (x1, y1) = ring[0], ring[1]
        kind, start = (x1 > x0, y1 > y0), 0
        for k in range(1, len(ring) - 1):
            (x0, y0), (x1, y1) = ring[k], ring[k + 1]
            if (x1 > x0, y1 > y0) != kind:
                self._add(ring, start, k, kind)
                kind, start = (x1 > x0, y1 > y0), k
        self._add(ring, start, len(ring) - 1, kind)
        self.closed = ring[0] == ring[-1]
        self.spans: _Spans | None = None
        # Every chain's x range, upright ones included, built on the first `holds`.
        self.columns: _Spans | None = None
        self.scans = 0

    def apart(self, c: int, d: int) -> bool:
        """Whether chains *c* and *d* follow one another and meet only where they join.

        Along two chains in which x rises, the one before the joint lies left of it and the
        one after it right of it; likewise for y.
        """
        n, gap = len(self.kinds), abs(c - d)
        if n < 3 or not (gap == 1 or (gap == n - 1 and self.closed)):
            return False
        (cx, cy), (dx, dy) = self.kinds[c], self.kinds[d]
        return (cx and dx) or (cy and dy)

    def holds(self, point: _Point) -> bool:
        """Whether *point* lies on the ring."""
        x, y = point
        if self.columns is None:
            self.columns = _Spans([(c[0][0][0], c[0][-1][0], i) for i, c in enumerate(self.chains)])
        for i in self.columns.holding(x):
            pts = self.chains[i][0]
            if min(pts[0][1], pts[-1][1]) <= y <= max(pts[0][1], pts[-1][1]):
                edges = pairwise(
                    islice(pts, max(bisect_left(pts, x, key=lambda p: p[0]) - 1, 0), None)
                )
                if any(
                    _on_segment(point, a, b) for a, b in takewhile(lambda e: e[0][0] <= x, edges)
                ):
                    return True
        return False

    def contains(self, point: _Point, scale: int = 1) -> bool:
        """Ray-casting test for the point *point* / *scale*, off the ring."""
        x, y = point
        self.scans += 1
        if self.spans is None and self.scans > 8:  # the tree pays off over many points
            spans = [(c[0][0][0], c[0][-1][0], i) for i, c in enumerate(self.chains)]
            self.spans = _Spans([s for s in spans if s[0] < s[1]])  # vertical ones never count
        inside = False
        for i in range(len(self.chains)) if self.spans is None else self.spans.holding(x / scale):
            pts = self.chains[i][0]
            if pts[0][0] * scale <= x < pts[-1][0] * scale:
                k = bisect_right(pts, x, key=lambda p: p[0] * scale) - 1
                (x0, y0), (x1, y1) = pts[k], pts[k + 1]
                if (y - y0 * scale) * (x1 - x0) < (y1 - y0) * (x - x0 * scale):
                    inside = not inside
        return inside


_Edge = tuple[int, int]  # a ring and the index of the edge's first vertex in it


_Segment = tuple[_Point, _Point, int, int]  # an edge not upright: left end, right end, ring, index


def _above(e: _Segment, t: _Segment) -> bool:
    """Whether segment *e* lies above *t*, where both span the x of the later left end.

    Segments through one point there compare by direction, and overlapping ones by index.
    """
    if e is t:
        return False
    (a, b, *ie), (c, d, *it) = e, t
    if a[0] >= c[0]:
        if turn := _turn(c, d, a):
            return turn > 0
    elif turn := _turn(a, b, c):
        return turn < 0
    if turn := (d[0] - c[0]) * (b[1] - a[1]) - (d[1] - c[1]) * (b[0] - a[0]):
        return turn > 0
    return ie > it


def _reaches(e: _Segment, t: _Segment) -> bool:
    """Whether segment *e* is *t* or lies above it (see `_above`)."""
    return e is t or _above(e, t)


def _crosses(e: _Segment, t: _Segment) -> bool:
    return _crossing(e[0], e[1], t[0], t[1]) is not None


# A block of `_Blocks` splits past twice this many items and merges under half of it.
_LOAD = 256


class _Blocks[T]:
    """A list in an order its caller keeps, stored in blocks of at most ``2 * _LOAD`` items.

    A position, a block and an index in it, comes from bisecting the blocks by their last
    items and then one block.  An insert or delete shifts the rest of one block, and a
    split or merge the list of blocks, so each costs O(log n + _LOAD + n / _LOAD) (the
    blocked list of G. Jenks's sortedcontainers).
    """

    def __init__(self) -> None:
        self.blocks: list[list[T]] = []

    def find(self, after: Callable[[T], bool]) -> tuple[int, int]:
        """The position of the first item for which *after* holds, as it does for all past it."""
        blocks = self.blocks
        b = bisect_left(blocks, True, key=lambda block: after(block[-1]))
        if b == len(blocks):
            return (b - 1, len(blocks[-1])) if blocks else (0, 0)
        return b, bisect_left(blocks[b], True, key=after)

    def walk(self, pos: tuple[int, int]) -> Iterator[T]:
        """The items from *pos* on."""
        blocks, (b, i) = self.blocks, pos
        while b < len(blocks):
            block = blocks[b]
            while i < len(block):
                yield block[i]
                i += 1
            b, i = b + 1, 0

    def before(self, pos: tuple[int, int]) -> T | None:
        """The item right before *pos*."""
        b, i = pos
        if i:
            return self.blocks[b][i - 1]
        return self.blocks[b - 1][-1] if b else None

    def insert(self, pos: tuple[int, int], item: T) -> tuple[T | None, T | None]:
        """Insert *item* at *pos*, and return the items now right below and above it."""
        below, above = self.before(pos), next(self.walk(pos), None)
        blocks, (b, i) = self.blocks, pos
        if not blocks:
            blocks.append([])
        block = blocks[b]
        block.insert(i, item)
        if len(block) > 2 * _LOAD:
            blocks[b : b + 1] = [block[:_LOAD], block[_LOAD:]]
        return below, above

    def pop(self, pos: tuple[int, int]) -> tuple[T | None, T | None]:
        """Remove the item at *pos*, and return the items that were right below and above it."""
        rest = self.walk(pos)
        next(rest)
        below, above = self.before(pos), next(rest, None)
        blocks, (b, i) = self.blocks, pos
        block = blocks[b]
        del block[i]
        if len(block) < _LOAD // 2 and len(blocks) > 1:
            c = min(b, len(blocks) - 2)
            merged = blocks[c] + blocks[c + 1]
            half = len(merged) // 2
            parts = [merged] if len(merged) <= 2 * _LOAD else [merged[:half], merged[half:]]
            blocks[c : c + 2] = parts
        elif not block:
            del blocks[b]
        return below, above


class _Sweep:
    """Segments that do not cross, from bottom to top along a vertical line swept in x.

    The line at x holds the segments whose x span ``[left, right)`` holds x.  Their order
    does not change while they are on it, so the line keeps them in a `_Blocks`.
    """

    def __init__(self) -> None:
        self.starts: dict[int, list[_Segment]] = defaultdict(list)
        self.ends: dict[int, list[_Segment]] = defaultdict(list)
        self.line: _Blocks[_Segment] = _Blocks()

    def add(self, p: _Point, q: _Point, ring: int, index: int) -> None:
        a, b = (p, q) if p < q else (q, p)
        self.starts[a[0]].append(segment := (a, b, ring, index))
        self.ends[b[0]].append(segment)

    def advance(self, x: int) -> bool:
        """Move the line to *x*, past every x with segment ends; False on a crossing.

        Segments become neighbors only here, and a crossing pair is neighbors just before
        the leftmost crossing, so testing each new pair of neighbors finds it.
        """
        line = self.line
        for s in self.ends.pop(x, []):
            pos = line.find(partial(_reaches, t=s))
            if next(line.walk(pos), None) is not s:
                return False  # only crossings leave the line out of order
            below, above = line.pop(pos)
            if below is not None and above is not None and _crosses(below, above):
                return False
        for s in self.starts.pop(x, []):
            below, above = line.insert(line.find(partial(_above, t=s)), s)
            if (below is not None and _crosses(below, s)) or (
                above is not None and _crosses(s, above)
            ):
                return False
        return True

    def around(self, p: _Point) -> tuple[_Segment | None, Iterator[_Segment]]:
        """The segment on the line right below *p*, and those through *p* from bottom to top."""
        line = self.line
        pos = line.find(lambda e: _turn(e[0], e[1], p) <= 0)
        return line.before(pos), takewhile(lambda e: not _turn(e[0], e[1], p), line.walk(pos))

    def between(self, p: _Point, q: _Point) -> Iterator[_Segment]:
        """The segments on the line that pass strictly between *p* and *q*, right above it."""
        pos = self.line.find(lambda e: _turn(e[0], e[1], p) < 0)
        return takewhile(lambda e: _turn(e[0], e[1], q) > 0, self.line.walk(pos))
