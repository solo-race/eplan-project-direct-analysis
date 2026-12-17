"""Small helpers for comparison with a corresponding vector drawing."""

from collections.abc import Iterable, Iterator
from math import hypot

from .model import Function

Point = tuple[float, float]


def vertical_ends(
    drawings: Iterable[dict], height_pt: float, *, color: tuple[float, float, float] | None = None
) -> Iterator[Point]:
    """Consume PyMuPDF page.get_drawings() for an unrotated, uncropped 1:1 page.

    Output is in mm from the lower left. Pass a stroke color to restrict
    evidence to a wire layer, if the export distinguishes it by color.
    """
    scale = 25.4 / 72
    for path in drawings:
        if color is not None and path.get("color") != color:
            continue
        for item in path["items"]:
            if item[0] != "l":
                continue
            (x0, y0), (x1, y1) = item[1:3]
            if abs(x0 - x1) < 0.1 and abs(y0 - y1) > 0.1:
                yield x0 * scale, (height_pt - y0) * scale
                yield x1 * scale, (height_pt - y1) * scale


def missing_pins(
    function: Function, offsets: Iterable[Point], ends: Iterable[Point], *, tolerance: float
) -> list[Point]:
    """Return expected absolute points with no nearby line end. Offsets depend on the symbol."""
    if function.x is None or function.y is None:
        raise ValueError("The function has no coordinates")
    if tolerance < 0:
        raise ValueError("Negative tolerance")
    points = tuple(ends)
    missing = []
    for dx, dy in offsets:
        x, y = function.x + dx, function.y + dy
        if not any(hypot(x - a, y - b) <= tolerance for a, b in points):
            missing.append((x, y))
    return missing
