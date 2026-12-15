"""Grid conversion and exact predicates for multipolygon assembly.

Relations are assembled on the OSM grid of 1e-7 degrees, in integer units, where every
predicate here (turn, containment, crossing point) is exact.
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from functools import cmp_to_key
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def _is_closed(coords: Sequence[Sequence[float]]) -> bool:
    """A ring needs at least 4 points (3 unique + closure) and equal endpoints."""
    return len(coords) >= 4 and coords[0] == coords[-1] and len({(x, y) for x, y in coords}) >= 3


# Relations are assembled on the OSM grid of 1e-7 degrees, in integer units, where every
# predicate is exact.
_Point = tuple[int, int]


_Ring = list[_Point]


def _grid_way(coords: list[list[float]]) -> _Ring:
    """*coords* on the 1e-7 degree grid, in integer units.

    Overpass sends at most 7 decimals, which round back to the same floats.  Repeats that
    snapping makes split off as degenerate loops in `_split_at_repeats`.
    """
    return [(round(x * 1e7), round(y * 1e7)) for x, y in coords]


_Box = tuple[int, int, int, int]


def _turn(o: _Point, a: _Point, b: _Point) -> int:
    """Twice the signed area of *o*, *a*, *b*: positive when *b* lies left of the line *o*-*a*."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _angle_key(p: _Point) -> Callable[[_Point], Any]:
    """A sort key that orders points counterclockwise around *p*, from the angle -pi."""
    px, py = p

    def compare(a: _Point, b: _Point) -> int:
        ax, ay, bx, by = a[0] - px, a[1] - py, b[0] - px, b[1] - py
        # Angles in (-pi, 0] come before angles in (0, pi].
        if (low := ay < 0 or (ay == 0 and ax > 0)) != (by < 0 or (by == 0 and bx > 0)):
            return -1 if low else 1
        cross = ax * by - ay * bx
        return (cross < 0) - (cross > 0)

    return cmp_to_key(compare)


def _area2(ring: _Ring) -> int:
    """Twice the shoelace area of a closed ring, positive when it runs counterclockwise."""
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in pairwise(ring))


def _on_segment(p: _Point, a: _Point, b: _Point) -> bool:
    """Return ``True`` if *p* lies on segment *a*-*b*."""
    (x, y), (x0, y0), (x1, y1) = p, a, b
    return (
        (x0 <= x <= x1 or x1 <= x <= x0)
        and (y0 <= y <= y1 or y1 <= y <= y0)
        and (x1 - x0) * (y - y0) == (y1 - y0) * (x - x0)
    )


def _in_pixel(p: _Point, a: _Point, b: _Point) -> bool:
    """Return ``True`` if segment *a*-*b* meets the pixel of the grid point *p*.

    The pixel of ``(x, y)`` is ``[x - 1/2, x + 1/2) x [y - 1/2, y + 1/2)``, so the pixels
    tile the plane.
    """
    (x, y), (x0, y0), (x1, y1) = p, a, b
    if not (min(x0, x1) <= x <= max(x0, x1) and min(y0, y1) <= y <= max(y0, y1)):
        return False
    u, v = x1 - x0, y1 - y0
    turn = 2 * (u * (y - y0) - v * (x - x0))
    # Twice the turn from a-b to the lower left, lower right, upper left, upper right corner.
    corners = (turn - u + v, turn - u - v, turn + u + v, turn + u - v)
    low, high = min(corners), max(corners)
    if low > 0 or high < 0:
        return False
    # A line through one corner only grazes the pixel, which holds just its lower left one.
    if corners.count(0) == 1 and 0 in (low, high):
        return corners[0] == 0
    return True


def _crossing(p1: _Point, p2: _Point, q1: _Point, q2: _Point) -> _Point | None:
    """The grid point nearest where segments *p1*-*p2* and *q1*-*q2* properly cross, if they do.

    A coordinate halfway between grid points rounds up, so the crossing lies in the point's
    pixel (see `_in_pixel`).
    """
    (ax, ay), (bx, by), (cx, cy), (dx, dy) = p1, p2, q1, q2
    ux, uy, vx, vy = bx - ax, by - ay, dx - cx, dy - cy
    den = vx * uy - vy * ux
    t = vx * (cy - ay) - vy * (cx - ax)
    s = ux * (cy - ay) - uy * (cx - ax)
    if den < 0:
        den, t, s = -den, -t, -s
    if not (0 < t < den and 0 < s < den):
        return None
    return ax + (2 * t * ux + den) // (2 * den), ay + (2 * t * uy + den) // (2 * den)


def _ring_box(ring: _Ring) -> _Box:
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return min(xs), max(xs), min(ys), max(ys)


def _by_angle(p: _Point, ends: list[_Point]) -> None:
    """Sort *ends* counterclockwise around *p*, from the angle -pi."""
    ends.sort(key=_angle_key(p))
