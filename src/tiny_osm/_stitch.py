"""Ring stitching: parity of shared edges, bridges, and walks of member ways into rings.

Splits chains at repeated vertices, keeps edges of odd multiplicity, and walks the
remaining paths into closed rings.
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

from tiny_osm._grid import _angle_key, _is_closed, _Point, _Ring, _turn
from tiny_osm._logging import logger


def _split_at_repeats(ring: _Ring) -> list[_Ring]:
    """Split a closed chain that passes through a vertex twice into simple rings."""
    loops: list[_Ring] = []
    stack: _Ring = []
    position: dict[_Point, int] = {}
    for point in ring:
        if point in position:
            start = position[point]
            loops.append([*stack[start:], point])
            for p in stack[start + 1 :]:
                del position[p]
            del stack[start + 1 :]
        else:
            position[point] = len(stack)
            stack.append(point)
    return loops


def _loops(chain: _Ring) -> list[_Ring]:
    """Split closed *chain* at repeated vertices."""
    return [ring for ring in _split_at_repeats(chain) if _is_closed(ring)]


def _odd_edges(ways: list[_Ring]) -> list[_Ring]:
    """The edges that *ways* hold an odd number of times, once each, as ways.

    Edges given twice, by two ways or by one, cancel, as they do in the even-odd fill, so
    on noded ways (see `_node`) overlapping and repeated paths leave one edge set, however
    the members split them.
    """
    count = Counter((p, q) if p < q else (q, p) for way in ways for p, q in pairwise(way))
    odd: list[_Ring] = []
    for way in ways:
        chain = [way[0]]
        for p, q in pairwise(way):
            edge = (p, q) if p < q else (q, p)
            if p != q and count[edge] % 2:
                count[edge] = 0  # the first copy stands for the rest
                chain.append(q)
            elif p != q:
                odd += [chain] if len(chain) > 1 else []
                chain = [q]
        odd += [chain] if len(chain) > 1 else []
    return odd


def _pieces(ways: list[_Ring]) -> tuple[list[_Ring], set[_Point]]:
    """The odd edges of *ways* (see `_odd_edges`) cut at their junctions, and the junctions.

    A junction is a vertex with other than two edge ends.  A point repeated in a row counts
    once.
    """
    ways = [way for way in ways if len(way) > 1]
    ends = Counter(p for way in ways for p in (way[0], way[-1]))
    twos = [(p, q) if p < q else (q, p) for p, q in (way for way in ways if len(way) == 2)]
    if (
        len(set().union(*ways)) == sum(map(len, ways)) - 2 * len(ways) + len(ends)
        and all(way[0] != way[1] and way[-2] != way[-1] for way in ways)
        and all(len(way) > 3 or way[0] != way[-1] for way in ways)
        and len(set(twos)) == len(twos)
    ):
        # No point repeats but where ways end, and no way runs out and back over one edge, so
        # no edge repeats and only ends can be junctions.
        junction = {p for p, k in ends.items() if k != 2}
        pieces = ways
    else:
        ways = _odd_edges(ways)
        degree: Counter[_Point] = Counter()
        for way in ways:
            degree.update(way)
            degree.update(way[1:-1])
        junction = {p for p, d in degree.items() if d != 2}
        pieces = []
        for way in ways:
            start = 0
            for i in range(1, len(way) - 1) if not junction.isdisjoint(way[1:-1]) else ():
                if way[i] in junction:
                    pieces.append(way[start : i + 1])
                    start = i
            pieces.append(way[start:])
    return pieces, junction


def _paths(ways: list[_Ring]) -> tuple[list[_Ring], list[_Ring]]:
    """The edges of *ways* as paths between junctions, and as cycles through none."""
    pieces, junction = _pieces(ways)
    # End 2 * i is the start of piece i and 2 * i + 1 its end; two meet at each other vertex.
    meet: dict[_Point, list[int]] = defaultdict(list)
    for i, piece in enumerate(pieces):
        for e, p in ((2 * i, piece[0]), (2 * i + 1, piece[-1])):
            if p not in junction:
                meet[p].append(e)
    used = [False] * len(pieces)

    def follow(e: int, stop: Callable[[_Point], bool]) -> _Ring:
        """The pieces joined from end *e* on, until *stop* holds at the tail."""
        path: _Ring = []
        while True:
            used[e >> 1] = True
            piece = pieces[e >> 1]
            path += piece[len(path) > 0 :] if e % 2 == 0 else piece[-1 - (len(path) > 0) :: -1]
            e ^= 1
            if stop(path[-1]):
                return path
            a, b = meet[path[-1]]
            e = b if a == e else a

    paths = [
        follow(e, junction.__contains__)
        for e in range(2 * len(pieces))
        if not used[e >> 1] and pieces[e >> 1][-(e % 2)] in junction
    ]
    cycles = [follow(2 * i, pieces[i][0].__eq__) for i in range(len(pieces)) if not used[i]]
    return paths, cycles


def _bridges(paths: list[_Ring]) -> set[int]:
    """The *paths* that lie on no cycle, found by Tarjan's lowpoints without recursion.

    Parallel paths each lie on the cycle they make together.
    """
    graph: dict[_Point, list[tuple[_Point, int]]] = defaultdict(list)
    for k, path in enumerate(paths):
        if path[0] != path[-1]:
            graph[path[0]].append((path[-1], k))
            graph[path[-1]].append((path[0], k))
    order: dict[_Point, int] = {}
    low: dict[_Point, int] = {}
    # The tree edge into each vertex and the vertex it comes from; a root is its own parent.
    tree: dict[_Point, tuple[int, _Point]] = {}
    bridges: set[int] = set()
    for root, ends in graph.items():
        if root in order:
            continue
        order[root] = low[root] = len(order)
        tree[root] = (-1, root)
        stack = [(root, iter(ends))]
        while stack:
            u, around = stack[-1]
            for w, k in around:
                if w not in order:
                    order[w] = low[w] = len(order)
                    tree[w] = (k, u)
                    stack.append((w, iter(graph[w])))
                    break
                if k != tree[u][0]:
                    low[u] = min(low[u], order[w])
            else:
                stack.pop()
                k, parent = tree[u]
                low[parent] = min(low[parent], low[u])
                if low[u] > order[parent]:
                    bridges.add(k)
    return bridges


def _from_lowest(cycle: _Ring) -> _Ring:
    """Closed *cycle*, which repeats no vertex, from its lowest vertex, counterclockwise there."""
    i = cycle.index(min(cycle))
    ring = [*cycle[i:-1], *cycle[:i], cycle[i]]
    # Every other vertex lies right of the lowest, so the first edge turns least left.
    return ring[::-1] if _turn(ring[0], ring[1], ring[-2]) < 0 else ring


class _Walks:
    """Paths between junctions, walked into rings where only the geometry picks each turn.

    A walk starts at the lowest junction with an unused path, on the first of those
    counterclockwise from the angle -pi, and at each junction takes the unused path nearest
    clockwise of the one it arrived on: the sharpest left turn from the direction of travel.
    A walk stuck at its tail goes on from its head.  It splits where it passes a vertex
    twice; an open walk keeps those loops, and the rest is dropped.
    """

    def __init__(self, paths: list[_Ring]) -> None:
        self.paths = paths
        # End 2k leaves path k at its start and 2k + 1 at its end; slots hold them by junction.
        self.at: dict[_Point, list[int]] = defaultdict(list)
        for k, path in enumerate(paths):
            self.at[path[0]].append(2 * k)
            self.at[path[-1]].append(2 * k + 1)
        self.slots: list[int] = []
        self.slot = [0] * (2 * len(paths))
        # Each slot points at the slot clockwise of it, or past it to one not yet used.
        self.before: list[int] = []
        for p, ends in self.at.items():
            key = _angle_key(p)
            ends.sort(key=lambda e: key(paths[e >> 1][1] if e % 2 == 0 else paths[e >> 1][-2]))
            n = len(self.slots)
            self.before += [n + len(ends) - 1, *range(n, n + len(ends) - 1)]
            for e in ends:
                self.slot[e] = len(self.slots)
                self.slots.append(e)
        self.used = [False] * len(self.slots)
        self.free = {p: len(ends) for p, ends in self.at.items()}

    def right_of(self, e: int) -> int:
        """The unused end nearest clockwise of end *e* at its junction."""
        before, used = self.before, self.used
        i = root = before[self.slot[e]]
        while used[root]:
            root = before[root]
        while used[i]:
            before[i], i = root, before[i]
        return self.slots[root]

    def walk(self, e: int, stop: _Point | None) -> _Ring:
        """The points from end *e* on, until the walk reaches *stop* or finds no unused end."""
        pts = [self.paths[e >> 1][-(e % 2)]]
        while True:
            path = self.paths[e >> 1]
            pts += path[1:] if e % 2 == 0 else path[-2::-1]
            for end, p in ((e, pts[-len(path)]), (e ^ 1, pts[-1])):
                self.used[self.slot[end]] = True
                self.free[p] -= 1
            if pts[-1] == stop or not self.free[pts[-1]]:
                return pts
            e = self.right_of(e ^ 1)

    def rings(self, relation_id: int, role: str, *, log: bool = True) -> list[_Ring]:
        rings: list[_Ring] = []
        for start in sorted(self.at):
            i = self.slot[self.at[start][0]]
            while self.free[start]:
                while self.used[i]:
                    i += 1
                chain = self.walk(self.slots[i], start)
                if chain[-1] != start and self.free[start]:
                    chain = [*self.walk(self.right_of(self.slots[i]), None)[:0:-1], *chain]
                loops = _loops(chain)
                rings += loops
                if log and chain[0] != chain[-1]:
                    # Each kept loop takes its points but the one where it leaves the path.
                    rest = len(chain) - sum(len(loop) - 1 for loop in loops)
                    logger.debug(
                        f"relation {relation_id}: dropped an open {role} path of {rest} points"
                    )
        return rings


def _assemble_rings(
    ways: list[_Ring], relation_id: int = 0, role: str = "outer", *, log: bool = True
) -> list[_Ring]:
    """Stitch one role's noded ways (see `_node`) into closed rings.

    The rings depend only on the edges that an odd number of ways hold, not on member
    order, way direction, or where the ways end.  Edges that lie on no cycle, such as a
    spur, are logged and dropped.  A cycle through no junction is a ring, and the other
    paths are walked into rings by `_Walks`.  Each ring runs counterclockwise from its
    lowest vertex, and the rings come sorted.  Dropped material is logged when *log* holds.
    """
    paths, cycles = _paths(ways)
    if bridges := _bridges(paths):
        if log:
            logger.debug(f"relation {relation_id}: dropped {role} paths on no ring: {len(bridges)}")
        paths, more = _paths([path for k, path in enumerate(paths) if k not in bridges])
        cycles += more
    # A cycle repeats no vertex, so one of four points has three distinct ones.
    rings = [cycle for cycle in cycles if len(cycle) > 3] + _Walks(paths).rings(
        relation_id, role, log=log
    )
    return sorted(map(_from_lowest, rings))
