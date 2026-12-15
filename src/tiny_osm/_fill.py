"""Even-odd fill: noding of member rings, face labeling, and inner-ring holding.

Nodes rings at their contacts, labels the faces of the planar graph by crossing parity,
and assigns the inner rings to the outer rings that enclose them.
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from collections import Counter, defaultdict
from heapq import heappop, heappush
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

from tiny_osm._grid import (
    _area2,
    _Box,
    _by_angle,
    _crossing,
    _in_pixel,
    _on_segment,
    _Point,
    _Ring,
    _ring_box,
)
from tiny_osm._index import _Chains, _Edge, _Segment, _Sweep, _touching_boxes
from tiny_osm._logging import logger
from tiny_osm._stitch import _split_at_repeats

_RingEdge = tuple[int, int, _Point, _Point]


_Crossing = tuple[_Edge, _Edge, _Point, bool]


class _Contacts:
    """Where the *members* rings meet: vertices on edges, crossings, and touching rings.

    A ring may also be an open way.  An edge takes the vertices that lie on it.  Given the
    rings' *crossings*, the rings are snap rounded: each vertex and rounded crossing is the
    center of a hot pixel, and an edge passes through the center of every hot pixel it
    meets.  Edges then meet only at their ends or overlap whole (J. D. Hobby, 1999,
    Practical segment intersection with finite precision output).
    """

    def __init__(self, outers: int, crossings: list[_Crossing] | None = None) -> None:
        self.outers = outers
        self.snap = crossings is not None
        self.takes = _in_pixel if self.snap else _on_segment
        # Points to insert in an edge, each with a source ring.  The rings are all kept when
        # snap rounding, so each edge then holds each hot pixel once, with its own ring.
        self.splits: dict[_Edge, set[tuple[_Point, int]]] = defaultdict(set)
        # Ring pairs (a <= b) that touch or cross; (a, a) when a ring touches itself.
        self.links: set[tuple[int, int]] = set()
        # The rings through each vertex that two rings share.
        self.meets: dict[_Point, set[int]] = defaultdict(set)
        # The vertices of each ring that lie on an outer ring other than itself.
        self.on: dict[int, set[_Point]] = defaultdict(set)
        # The edges that properly cross, their rounded crossing, and whether it is exact.
        self.crossings: list[_Crossing] = []
        # The rounded crossings on each edge.
        self.hot: dict[_Edge, set[_Point]] = defaultdict(set)
        for e, f, point, _ in crossings or []:
            self.hot[e].add(point)
            self.hot[f].add(point)
            self.splits[e].add((point, e[0]))
            self.splits[f].add((point, f[0]))
            self.links.add((min(e[0], f[0]), max(e[0], f[0])))

    def _insert(self, first: _RingEdge, second: _RingEdge) -> bool:
        """Mark the points of *second* that the edge *first* takes for insertion in it."""
        (a, ea, p1, p2), (b, eb, q1, q2) = first, second
        found = False
        for q in (q1, q2, *self.hot[b, eb]) if self.snap else (q1, q2):
            if q not in (p1, p2) and self.takes(q, p1, p2):
                self.splits[a, ea].add((q, a if self.snap else b))
                if a < self.outers:
                    self.on[b].add(q)
                found = True
        return found

    def _meet(self, first: _RingEdge, second: _RingEdge) -> None:
        (a, ea, p1, p2), (b, eb, q1, q2) = first, second
        link = self._insert(first, second) | self._insert(second, first)
        shared = [p for p in (p1, p2) if p in (q1, q2)]
        if shared and a != b:
            if a < self.outers:
                self.on[b].update(shared)
            if b < self.outers:
                self.on[a].update(shared)
            for p in shared:
                self.meets[p].update((a, b))
            link = True
        elif not (shared or link or self.snap) and (point := _crossing(p1, p2, q1, q2)):
            # A crossing on the grid lies on both edges; one off it needs snap rounding.
            exact = _on_segment(point, p1, p2) and _on_segment(point, q1, q2)
            self.crossings.append(((a, ea), (b, eb), point, exact))
            # A crossing within a role is a meeting, whether or not a member put a vertex there.
            if (a < self.outers) == (b < self.outers):
                self.meets[point].update((a, b))
            link = True
        if link:
            self.links.add((min(a, b), max(a, b)))

    def _walk(self, first: tuple[int, int], second: tuple[int, int], chains: list[_Chains]) -> None:
        """Meet every edge of one chain with each edge of the other whose box touches it."""
        (a, ca), (b, cb) = first, second
        (pa, fa, sa), (pb, fb, sb) = chains[a].chains[ca], chains[b].chains[cb]
        # Whether y falls along each chain, so its ends bound a stretch of it.
        fall_a, fall_b = pa[-1][1] < pa[0][1], pb[-1][1] < pb[0][1]
        stack = [(0, len(pa) - 1, 0, len(pb) - 1)]
        while stack:
            i, j, k, m = stack.pop()
            (ax0, ay0), (ax1, ay1), (bx0, by0), (bx1, by1) = pa[i], pa[j], pb[k], pb[m]
            if fall_a:
                ay0, ay1 = ay1, ay0
            if fall_b:
                by0, by1 = by1, by0
            if ax1 < bx0 or bx1 < ax0 or ay1 < by0 or by1 < ay0:
                continue
            if j - i > 1 and j - i >= m - k:
                mid = (i + j) // 2
                stack += [(i, mid, k, m), (mid, j, k, m)]
            elif m - k > 1:
                mid = (k + m) // 2
                stack += [(i, j, k, mid), (i, j, mid, m)]
            else:
                ea = fa + i if sa == 1 else fa - i - 1
                eb = fb + k if sb == 1 else fb - k - 1
                self._meet((a, ea, pa[i], pa[j]), (b, eb, pb[k], pb[m]))

    def boxed(
        self, chains: list[_Chains], members: Iterable[int], *, bounded: bool = False
    ) -> bool:
        """Meet the edges of chains whose boxes touch; False when *bounded* and they overlap."""
        boxes: list[_Box] = []
        owners: list[tuple[int, int]] = []
        for r in members:
            for c, (pts, _, _) in enumerate(chains[r].chains):
                ya, yb = pts[0][1], pts[-1][1]
                boxes.append((pts[0][0], pts[-1][0], min(ya, yb), max(ya, yb)))
                owners.append((r, c))
        pairs = _touching_boxes(boxes, bounded=bounded) if len(boxes) > 1 else []
        for u, v in pairs or []:
            (a, c), (b, d) = owners[u], owners[v]
            # Snapping can bend a chain through a pixel by the joint, so the pair still meets.
            if a != b or self.snap or not chains[a].apart(c, d):
                self._walk(owners[u], owners[v], chains)
        return pairs is not None

    def _touch(self, edge: _Edge, point: _Point, rings: list[int]) -> None:
        """Mark *point*, a vertex of *rings*, for insertion in *edge*, which it lies inside."""
        r = edge[0]
        for b in rings:
            self.splits[edge].add((point, b))
            self.links.add((min(r, b), max(r, b)))
            if r < self.outers and r != b:
                self.on[b].add(point)

    def _share(self, point: _Point, rings: list[int]) -> None:
        """Record *point* as a vertex that the *rings* share."""
        self.meets[point].update(rings)
        outers = [r for r in rings if r < self.outers]
        for r in rings:
            if outers and outers != [r]:
                self.on[r].add(point)

    def _column(
        self,
        sweep: _Sweep,
        points: list[_Point],
        walls: list[tuple[int, int, int, int]],
        at: dict[_Point, list[int]],
    ) -> bool:
        """Move *sweep* to the *points* and upright *walls* of one x, and find what they touch."""
        x = points[0][0]
        if not sweep.advance(x):
            return False
        for y0, y1, _, _ in walls:
            if any(a[0] < x for a, *_ in sweep.between((x, y0), (x, y1))):
                return False  # an edge crosses the wall
        active: list[tuple[int, int, int]] = []
        w = 0
        for p in points:
            for a, _, r, k in sweep.around(p)[1]:
                if a != p:
                    self._touch((r, k), p, at[p])
            while w < len(walls) and walls[w][0] < p[1]:
                heappush(active, (walls[w][1], *walls[w][2:]))
                w += 1
            while active and active[0][0] <= p[1]:
                heappop(active)
            for _, r, k in active:
                self._touch((r, k), p, at[p])
        return True

    def shared(self, rings: list[_Ring], members: Iterable[int]) -> dict[_Point, list[int]]:
        """Record the vertices that rings share, and return the rings through each vertex."""
        at: dict[_Point, list[int]] = defaultdict(list)
        for r in members:
            ring = rings[r]
            for p in ring[:-1] if ring[0] == ring[-1] else ring:
                at[p].append(r)
        for p, rs in at.items():
            if len(rs) > 1:
                self._share(p, rs)
        return at

    def swept(self, rings: list[_Ring], members: Iterable[int]) -> bool:
        """Find the contacts by a sweep from left to right; False when two edges cross.

        The sweep keeps the edges that cross the sweep line from bottom to top and tests
        only neighbors for a crossing (M. I. Shamos and D. Hoey, 1976, Geometric
        intersection problems).  With none, the edges through a vertex are neighbors too.
        """
        members = list(members)
        at = self.shared(rings, members)
        walls: dict[int, list[tuple[int, int, int, int]]] = defaultdict(list)
        sweep = _Sweep()
        for r in members:
            for k, (p, q) in enumerate(pairwise(rings[r])):
                if p[0] == q[0]:
                    walls[p[0]].append((min(p[1], q[1]), max(p[1], q[1]), r, k))
                else:
                    sweep.add(p, q, r, k)
        columns: dict[int, list[_Point]] = defaultdict(list)
        for p in at:
            columns[p[0]].append(p)
        return all(
            self._column(sweep, sorted(columns[x]), sorted(walls.get(x, [])), at)
            for x in sorted(columns)
        )


# A face's state: 0 when an odd number of rings surround it, and k + 1 for each block k of
# outer rings (see `_blocks`) an odd number of whose rings do.  A set stays as small as the
# nesting, however many outer rings there are.
_State = frozenset[int]


def _roots(n: int, pairs: Iterable[Sequence[int]]) -> list[int]:
    """The component of each of *n* items, named by one of them, once *pairs* join them."""
    parent = list(range(n))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i

    for a, *rest in pairs:
        for b in rest:
            parent[root(a)] = root(b)
    return [root(i) for i in range(n)]


def _cycles_from(
    graph: list[list[int]], start: int, order: list[int], low: list[int]
) -> list[list[int]]:
    """The biconnected components with a cycle that a depth-first search from *start* finds."""
    order[start] = low[start] = count = 0
    path, stack = [start], [(start, iter(graph[start]))]
    found: list[list[int]] = []
    while stack:
        u, around = stack[-1]
        for w in around:
            if order[w] < 0:
                count += 1
                order[w] = low[w] = count
                path.append(w)
                stack.append((w, iter(graph[w])))
                break
            low[u] = min(low[u], order[w])
        else:
            stack.pop()
            if not stack:
                break
            parent = stack[-1][0]
            low[parent] = min(low[parent], low[u])
            if low[u] >= order[parent]:
                # The component hangs from the parent; one edge alone holds no cycle.
                component = [parent]
                while component[-1] != u:
                    component.append(path.pop())
                if len(component) > 2:
                    found.append(component)
    return found


def _blocks(n: int, shared: list[list[int]]) -> list[int]:
    """The block of each of *n* rings, given the rings through each vertex that some share.

    Rings lie in one block when a cycle of their edges runs through both, so rings that
    touch at one vertex stay apart.  No stitching of their ways changes the blocks.  Two
    rings share a block when one biconnected component of the graph of rings and shared
    vertices holds both, found by Tarjan's lowpoints.
    """
    graph: list[list[int]] = [[] for _ in range(n)]
    graph += [list(rs) for rs in shared]
    for k, rs in enumerate(shared, n):
        for r in rs:
            graph[r].append(k)
    order, low = [-1] * len(graph), [0] * len(graph)
    joined: list[list[int]] = []
    for start in range(n):
        if order[start] < 0:
            joined += [[v for v in c if v < n] for c in _cycles_from(graph, start, order, low)]
    return _roots(n, joined)


def _filled(state: _State) -> bool:
    """A face is filled inside an odd number of rings, one of them an outer ring."""
    return 0 in state and len(state) > 1


class _Graph:
    """Edges with each vertex's neighbors in cyclic angle order, and the cycles around faces.

    A directed edge's face lies on its left, so the next edge of a face is the sharpest
    left turn: the edge nearest clockwise of the reversed one.
    """

    def __init__(self, edges: list[tuple[_Point, _Point]]) -> None:
        self.around: dict[_Point, list[_Point]] = defaultdict(list)
        for p, q in edges:
            self.around[p].append(q)
            self.around[q].append(p)
        self.slot: dict[tuple[_Point, _Point], int] = {}
        for p, ends in self.around.items():
            if len(ends) > 2:  # two ends are in cyclic order either way
                _by_angle(p, ends)
            for i, q in enumerate(ends):
                self.slot[p, q] = i
        self.face: dict[tuple[_Point, _Point], int] = {}
        self.cycles: list[list[tuple[_Point, _Point]]] = []
        for first in self.slot:
            edge, cycle = first, []
            while edge not in self.face:
                self.face[edge] = len(self.cycles)
                cycle.append(edge)
                p, q = edge
                edge = (q, self.around[q][self.slot[q, p] - 1])
            if cycle:
                self.cycles.append(cycle)

    def rings(self, bounding: set[tuple[_Point, _Point]]) -> list[_Ring]:
        """Simple rings of the *bounding* edges, each turning sharpest left where they meet."""
        rings: list[_Ring] = []
        seen: set[tuple[_Point, _Point]] = set()
        for first in self.slot:
            if first not in bounding or first in seen:
                continue
            edge, ring = first, []
            while edge not in seen:
                seen.add(edge)
                p, q = edge
                ring.append(p)
                ends, i = self.around[q], self.slot[q, p] - 1
                while (q, ends[i % len(ends)]) not in bounding:
                    i -= 1
                edge = (q, ends[i % len(ends)])
            rings += _split_at_repeats([*ring, ring[0]])
        return rings


def _faces(paths: list[tuple[list[_Point], _State]], outside: _State) -> list[_Ring]:
    """Rings around the filled faces of closed, noded *paths*, the filled side on the left.

    Crossing a path flips a face's state by the path's set, and *outside* is the state of
    the face left of the lowest vertex.  Rings that meet at a vertex come back apart.
    """
    flips: dict[tuple[_Point, _Point], _State] = defaultdict(frozenset)
    for pts, change in paths:
        for p, q in pairwise(pts):
            if p != q:
                edge = (p, q) if p < q else (q, p)
                flips[edge] = flips[edge] ^ change
    graph = _Graph(list(flips))
    # Every neighbor of the lowest vertex lies right of it, so the last turns furthest left.
    low = min(graph.around)
    _by_angle(low, ends := list(graph.around[low]))
    state = {graph.face[low, ends[-1]]: outside}
    queue = list(state)
    for c in queue:
        for p, q in graph.cycles[c]:
            if (other := graph.face[q, p]) not in state:
                state[other] = state[c] ^ flips[(p, q) if p < q else (q, p)]
                queue.append(other)
    face = graph.face
    return graph.rings(
        {e for e in face if _filled(state[face[e]]) and not _filled(state[face[e[1], e[0]]])}
    )


def _noded(ring: _Ring, r: int, contacts: _Contacts, kept: list[bool]) -> list[_Point]:
    """*ring* with the points of kept rings on its edges, in order along each edge."""
    pts = [ring[0]]
    for k, (a, b) in enumerate(pairwise(ring)):
        if extra := contacts.splits.get((r, k)):
            (ax, ay), ux, uy = a, b[0] - a[0], b[1] - a[1]
            on = {p for p, source in extra if kept[source]} - {a, b}
            # Along the edge, the points' pixels and so their projections come in order.
            pts += sorted(on, key=lambda p: (p[0] - ax) * ux + (p[1] - ay) * uy)
        pts.append(b)
    return pts


def _distinct(ways: list[_Ring], outers: int) -> tuple[list[_Ring], int, list[list[_Edge]]]:
    """Each role's edges of *ways* once, as chains, the outer chains first.

    Also returns the number of outer chains and, for each way, the chain edge of each of
    its edges, so parallel copies of an edge share one.
    """
    first: dict[tuple[bool, _Point, _Point], _Edge] = {}
    chains: list[_Ring] = []
    edges: list[list[_Edge]] = []
    n = 0
    for w, way in enumerate(ways):
        role, chain, mine = w < outers, [way[0]], []
        for p, q in pairwise(way):
            key = (role, p, q) if p < q else (role, q, p)
            if key not in first:
                first[key] = (len(chains), len(chain) - 1)
                chain.append(q)
            elif len(chain) > 1:
                chains.append(chain)
                chain = [q]
            else:
                chain = [q]
            mine.append(first[key])
        chains += [chain] if len(chain) > 1 else []
        edges.append(mine)
        n = len(chains) if role else n
    return chains, n, edges


def _node(ways: list[_Ring], outers: int) -> tuple[list[_Ring], bool]:
    """Split each of *ways* at the vertices of its role's ways that lie inside its edges.

    The first *outers* ways are outer and the rest inner.  Edges that cross stay whole for
    the fill to handle.  Also returns whether no edges cross and no vertex lies inside an
    edge of the other role, so the rings stitched from the noded ways meet only at shared
    vertices.  Contacts are found on each role's distinct edges (see `_distinct`), so
    parallel copies of an edge do not multiply them.
    """
    rings, n, edges = _distinct(ways, outers)
    chains = [_Chains(ring) for ring in rings]
    everyone = range(len(rings))
    contacts = _Contacts(n)
    if not contacts.boxed(chains, everyone, bounded=True):
        contacts = _Contacts(n)
        if not contacts.swept(rings, everyone):
            contacts = _Contacts(n)
            contacts.boxed(chains, everyone)
    outer = [r < n for r in everyone]
    inner = [not o for o in outer]
    apart = not contacts.crossings
    for (r, _), points in contacts.splits.items():
        apart = apart and all(outer[r] == outer[source] for _, source in points)
    # Each way's edges take the points of their distinct edge; the sets are shared.
    splits = contacts.splits
    contacts.splits = defaultdict(set)
    for w, mine in enumerate(edges):
        for k, e in enumerate(mine):
            if e in splits:
                contacts.splits[w, k] = splits[e]
    noded = list(ways)
    for w, _ in contacts.splits:
        if noded[w] is ways[w]:
            noded[w] = _noded(ways[w], w, contacts, outer if w < outers else inner)
    return noded, apart


def _over(edge: _Segment, rings: list[_Ring], shells: int, around: list[int | None]) -> int | None:
    """The smallest shell around the face right above *edge* (see `_enclosing`)."""
    a, _, r, k = edge
    return r if r < shells and rings[r][k] == a else around[r]


def _enclosing(rings: list[_Ring], shells: int) -> list[int | None] | None:
    """The smallest of the first *shells* rings around each ring; None when two edges cross.

    Vertical edges are not swept, so a crossing with one goes unseen; callers pass noded
    rings, which never cross.

    The shells run counterclockwise and the rest, the holes, clockwise, and the rings meet
    only at shared vertices.  At a ring's lowest vertex, the face right below its lowest
    edge there is the face right above the edge before it on the sweep line.  That face
    lies in the edge's ring when the ring is a shell whose inside is above the edge, and
    else in the smallest shell around that ring, which the sweep has already found.
    """
    sweep = _Sweep()
    for r, ring in enumerate(rings):
        for k, (p, q) in enumerate(pairwise(ring)):
            if p[0] != q[0]:
                sweep.add(p, q, r, k)
    lows = [min(ring) for ring in rings]
    firsts: dict[int, set[_Point]] = defaultdict(set)
    for p in lows:
        firsts[p[0]].add(p)
    around: list[int | None] = [None] * len(rings)
    found = [False] * len(rings)
    for x in sorted({p[0] for ring in rings for p in ring}):
        if not sweep.advance(x):
            return None
        for v in sorted(firsts.get(x, ())):
            prev, through = sweep.around(v)
            for edge in through:
                if lows[r := edge[2]] == v and not found[r]:
                    found[r] = True
                    around[r] = None if prev is None else _over(prev, rings, shells, around)
                prev = edge
    return around


def _with_holes(
    shells: list[tuple[_Ring, _Chains | None]], holes: list[_Ring], relation_id: int
) -> list[list[_Ring]]:
    """Give each hole to the smallest shell around it."""
    polygons = [[shell] for shell, _ in shells]
    if len(shells) == 1:
        polygons[0] += holes
        return polygons
    # Twice the midpoint of each hole's first edge, which lies off every shell.
    points = [(h[0][0] + h[1][0], h[0][1] + h[1][1]) for h in holes]
    boxes = [
        (2 * x0, 2 * x1, 2 * y0, 2 * y1) for x0, x1, y0, y1 in (_ring_box(s) for s, _ in shells)
    ]
    boxes += [(x, x, y, y) for x, y in points]
    owner: list[int | None] = [None] * len(holes)
    areas: dict[int, int] = {}
    chains: dict[int, _Chains] = {}
    pairs = _touching_boxes(boxes, bounded=True) if holes else []
    if pairs is None:
        # Boxes that overlap heavily would take a quadratic number of containment tests.
        rings = [shell for shell, _ in shells]
        if (around := _enclosing([*rings, *holes], len(rings))) is not None:
            owner, pairs = around[len(rings) :], []
    for i, j in (_touching_boxes(boxes) if pairs is None else pairs) or []:
        s, h = min(i, j), max(i, j) - len(shells)
        if s >= len(shells) or h < 0:
            continue
        if s not in chains:
            shell, index = shells[s]
            chains[s] = index or _Chains(shell)
            areas[s] = abs(_area2(shell))
        if chains[s].contains(points[h], 2) and ((o := owner[h]) is None or areas[s] < areas[o]):
            owner[h] = s
    for hole, s in zip(holes, owner, strict=True):
        if s is None:
            logger.debug(f"relation {relation_id}: a hole of the even-odd fill has no shell")
        else:
            polygons[s].append(hole)
    return polygons


class _EvenOdd:
    """The even-odd fill of a relation's outer rings and the inner rings they hold.

    The outer rings cover the points inside an odd number of the rings of one block of
    outer rings.  The inner rings of a block are held together when each of their corners
    lies on an outer ring or in the outer cover, and dropped together otherwise.  The fill
    is clipped to the outer cover.  Neither choice depends on how the ways stitch, since
    every ring of every stitching lies in one block (see `_blocks`).
    """

    def _covered(self, point: _Point, outers: list[int]) -> bool:
        """Whether *point*, off the outer rings, lies in the cover of the *outers*."""
        state: _State = frozenset()
        for o in outers:
            x0, x1, y0, y1 = self.boxes[o]
            inside = x0 <= point[0] <= x1 and y0 <= point[1] <= y1
            if inside and self.chains[o].contains(point):
                if self.alone[o]:
                    return True
                state ^= self.flip[o]
        return any(state)

    def _find_contacts(self, *, apart: bool) -> list[list[int]]:
        """Find the contacts of the rings, and return the rings whose boxes touch each ring.

        When the boxes overlap so heavily that comparing them takes quadratic work, a sweep
        finds the contacts and no boxes are compared.  Edges that cross stop the sweep, and
        then the boxes are compared all the same.  Rings *apart* but for shared vertices
        need only those.
        """
        everyone, n = range(len(self.rings)), self.outers
        pairs = _touching_boxes(self.boxes, bounded=True) if len(self.rings) > 1 else []
        self.contacts = _Contacts(n)
        if apart:
            self.contacts.shared(self.rings, everyone)
            self.swept = pairs is None
        elif pairs is None or not self.contacts.boxed(self.chains, everyone, bounded=True):
            self.contacts = _Contacts(n)
            self.swept = self.contacts.swept(self.rings, everyone)
            if self.swept:
                return [[] for _ in self.rings]
            self.contacts = _Contacts(n)
            self.contacts.boxed(self.chains, everyone)
            pairs = _touching_boxes(self.boxes) if len(self.rings) > 1 else []
        partners: list[list[int]] = [[] for _ in self.rings]
        for i, j in pairs or []:
            partners[i].append(j)
            partners[j].append(i)
        return partners

    def _locate(self, members: list[int], points: list[_Point]) -> dict[_Point, _State]:
        """The state at each of *points* from the *members* rings that surround it.

        Each point lies off those rings, or is the lowest vertex of a group of them that
        meet, where it takes the state outside the group.  A sweep keeps the state right
        above each edge on its line, which is the state above the edge right below it,
        flipped by the edge's ring.  That state holds along the edge until a vertex lies on
        it, so the sweep sets it again for the edges through each vertex, from bottom to
        top.  A point takes the state above the edge right below it.
        """
        rings, flip = self.rings, self.flip
        sweep = _Sweep()
        vertices: dict[int, set[_Point]] = defaultdict(set)
        for r in members:
            for k, (p, q) in enumerate(pairwise(rings[r])):
                vertices[p[0]].add(p)
                if p[0] != q[0]:
                    sweep.add(p, q, r, k)
        queries: dict[int, list[_Point]] = defaultdict(list)
        for p in points:
            queries[p[0]].append(p)
        outside: _State = frozenset()
        above: dict[_Edge, _State] = {}
        states: dict[_Point, _State] = {}
        for x in sorted(vertices.keys() | queries.keys()):
            for *_, r, k in sweep.ends.get(x, ()):
                del above[r, k]  # keeps one state per edge on the line
            sweep.advance(x)
            for v in sorted(vertices.get(x, ())):
                below, through = sweep.around(v)
                state = outside if below is None else above[below[2], below[3]]
                for _, _, r, k in through:
                    above[r, k] = state = state ^ flip[r]
            for p in queries.get(x, []):
                below = sweep.around(p)[0]
                states[p] = outside if below is None else above[below[2], below[3]]
        return states

    def _held(self, roots: list[int]) -> list[bool]:
        """Whether each inner ring's block lies in the outer cover, by its corners.

        A corner is a vertex where the ring turns or meets another ring, or a point where
        it crosses an inner ring, itself included.  A vertex inside a straight stretch is left out, so one that noding
        put there for edges that cancel holds nothing back.
        """
        n, on, meets = self.outers, self.contacts.on, self.contacts.meets
        # Only the vertices of an inner ring that touches an outer ring can lie apart.
        touching = {b for a, b in self.contacts.links if a < n <= b}
        touching.update(r for rs in meets.values() if min(rs) < n for r in rs)
        crossed: dict[int, set[_Point]] = defaultdict(set)
        for e, f, point, _ in self.contacts.crossings:
            # No vertex lies at a crossing, so the contact search cannot place it on an outer ring.
            outers = (o for o in self.partners[e[0]] if o < n)
            if e[0] >= n <= f[0] and not any(self.chains[o].holds(point) for o in outers):
                crossed[e[0]].add(point)
                crossed[f[0]].add(point)
        tested = {
            i: [
                p
                for a, p, b in zip([ring[-2], *ring[:-2]], ring[:-1], ring[1:], strict=True)
                if p not in on[i] and (p in meets or not _on_segment(p, a, b))
            ]
            + [p for p in crossed[i] if p not in on[i]]
            if i in touching
            else ring[:1]
            for i, ring in enumerate(self.rings[n:], n)
        }
        held: dict[int, bool] = {}
        if self.swept:
            states = self._locate(list(range(n)), [p for ps in tested.values() for p in ps])
            for i, points in tested.items():
                held[roots[i]] = held.get(roots[i], True) and all(any(states[p]) for p in points)
        else:
            for i, points in tested.items():
                if held.get(roots[i], True):
                    outers = [o for o in self.partners[i] if o < n]
                    held[roots[i]] = all(self._covered(p, outers) for p in points)
        return [i < n or held[roots[i]] for i in range(len(self.rings))]

    def __init__(
        self,
        outers: list[_Ring],
        inners: list[_Ring],
        relation_id: int,
        *,
        noded: bool = True,
        apart: bool = False,
    ) -> None:
        self.relation_id = relation_id
        self.outers = n = len(outers)
        self.rings = rings = [*outers, *inners]
        self.chains = [_Chains(ring) for ring in rings]
        self.boxes = [_ring_box(ring) for ring in rings]
        self.swept = False
        self.partners = self._find_contacts(apart=apart)
        # Rings stitched from ways that `_node` has not split need it when a vertex of a role
        # lies inside an edge of that role.
        splits = self.contacts.splits.items()
        self.renode = not noded and any(
            (r < n) == (source < n) for (r, _), points in splits for _, source in points
        )
        if self.renode:
            return
        # The blocks of the outer rings and of the inner rings.
        shared: list[list[int]] = []
        for m in self.contacts.meets.values():
            shared += [[r for r in m if r < n], [r for r in m if r >= n]]
        roots = _blocks(len(rings), [rs for rs in shared if len(rs) > 1])
        sizes = Counter(roots)
        self.alone = [sizes[roots[o]] == 1 for o in range(n)]
        # The flip in state on crossing each ring.
        inner = frozenset({0})
        self.flip = [frozenset({0, roots[r] + 1}) if r < n else inner for r in range(len(rings))]
        self.kept = kept = self._held(roots)
        if not all(kept):
            logger.debug(f"relation {relation_id}: dropped inner rings outside the outer rings")
        crossings = [c for c in self.contacts.crossings if kept[c[0][0]] and kept[c[1][0]]]
        # Rounding a crossing off the grid moves it, so the kept rings are snap rounded.
        if not all(exact for *_, exact in crossings):
            self.contacts = _Contacts(n, crossings)
            self.contacts.boxed(self.chains, [r for r in range(len(rings)) if kept[r]])
        else:
            for e, f, point, _ in self.contacts.crossings:
                self.contacts.splits[e].add((point, f[0]))
                self.contacts.splits[f].add((point, e[0]))

    def _joins(self, mask: list[bool]) -> list[Sequence[int]]:
        """Rings in *mask* that touch: pairs, and the rings through each shared vertex."""
        joins: list[Sequence[int]] = [(a, b) for a, b in self.contacts.links if mask[a] and mask[b]]
        for rs in self.contacts.meets.values():
            ms = [r for r in rs if mask[r]]
            joins += [ms] if len(ms) > 1 else []
        return joins

    def _outside(self, point: _Point, members: set[int]) -> _State:
        """The state at *point*, off every ring in *members*, from the other kept rings."""
        state: _State = frozenset()
        for b in {b for a in members for b in self.partners[a]} - members:
            x0, x1, y0, y1 = self.boxes[b]
            inside = x0 <= point[0] <= x1 and y0 <= point[1] <= y1
            if self.kept[b] and inside and self.chains[b].contains(point):
                state ^= self.flip[b]
        return state

    def _groups(self) -> tuple[list[list[int]], set[int]]:
        """Kept rings grouped by the links between them, and the rings with any link."""
        kept = self.kept
        pairs = self._joins(kept)
        groups: dict[int, list[int]] = defaultdict(list)
        for i, root in enumerate(_roots(len(self.rings), pairs)):
            if kept[i]:
                groups[root].append(i)
        return list(groups.values()), {r for pair in pairs for r in pair}

    def polygons(self) -> list[list[_Ring]]:
        """Polygons, shell first, of the fill."""
        shells: list[tuple[_Ring, _Chains | None]] = []
        holes: list[_Ring] = []
        groups, linked = self._groups()
        outside = None
        if self.swept:
            lows = [min(min(self.rings[r]) for r in members) for members in groups]
            states = self._locate([r for members in groups for r in members], lows)
            outside = [states[p] for p in lows]
        for k, members in enumerate(groups):
            if len(members) == 1 and members[0] not in linked:
                # A ring that meets no other is a shell or a hole whole, or bounds nothing.
                (r,) = members
                ring = self.rings[r]
                state = self._outside(ring[0], {r}) if outside is None else outside[k]
                if _filled(state) != _filled(inside := state ^ self.flip[r]):
                    ccw = _area2(ring) > 0
                    if _filled(inside):
                        shells.append((ring if ccw else ring[::-1], self.chains[r]))
                    else:
                        holes.append(ring[::-1] if ccw else ring)
                continue
            paths = [
                (_noded(self.rings[r], r, self.contacts, self.kept), self.flip[r]) for r in members
            ]
            low = min(p for pts, _ in paths for p in pts)
            state = self._outside(low, set(members)) if outside is None else outside[k]
            for loop in _faces(paths, state):
                area = _area2(loop)
                if area > 0:
                    shells.append((loop, None))
                elif area < 0:
                    holes.append(loop)
        return _with_holes(shells, holes, self.relation_id)


def _polygon_geometry(polygons: list[list[_Ring]]) -> dict[str, Any] | None:
    """A Polygon or MultiPolygon of grid *polygons* in degrees; None when there are none."""
    # Dividing by 1e7 gives back each input float of at most 7 decimals.
    coordinates = [
        [[[x / 1e7, y / 1e7] for x, y in ring] for ring in polygon] for polygon in polygons
    ]
    if not coordinates:
        return None
    if len(coordinates) == 1:
        return {"type": "Polygon", "coordinates": coordinates[0]}
    return {"type": "MultiPolygon", "coordinates": coordinates}
