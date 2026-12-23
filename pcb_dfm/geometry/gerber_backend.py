"""
Gerber/Excellon parse backend (gerbonara).

The internal parse seam for #3: convert a Gerber layer into our ``Polygon``
model in millimetres, backed by gerbonara (maintained, pure-Python, proper
RS-274X incl. arcs/regions/apertures). Every graphic object is reduced to its
filled outline the same way — ``to_primitives('mm')`` → ``to_arc_poly()`` →
tessellate the segments — so lines get proper (round) end caps, flashes get
their true aperture shape, and *arcs are exact* rather than chord-approximated
as the old pcb-tools path required.

Coordinates come out in mm (gerbonara does the inch↔mm conversion), so callers
must NOT convert again.
"""

from __future__ import annotations

import functools
import math
import os
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from .excellon_fallback import parse_excellon_mm
from .primitives import Point2D, Polygon


def _cache_by_path_mtime(fn):
    """Memoize a ``(path) -> list`` parse by the file's path and mtime.

    A single run parses the same Gerber several times over: the geometry build
    reads each layer, and then trace/edge checks re-read the copper and outline
    from the file (their centreline/edge form is not in the polygon geometry).
    On the reference board top_copper was parsed FOUR times. The results depend
    only on the file, so this returns the first parse to every later caller of
    the same unchanged file -- transparently, with the same objects.

    Keyed by mtime as well as path so a file edited between runs (temp
    extraction dirs reuse names) is never served stale. Bounded so a
    long-running process cannot grow the cache without limit. Callers treat the
    returned list as read-only (they build their own structures from it), so
    sharing one list object is safe.
    """
    @functools.lru_cache(maxsize=128)
    def _cached(path_str: str, _mtime: int):
        return fn(Path(path_str))

    @functools.wraps(fn)
    def wrapper(path: Path):
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return fn(Path(path))  # uncacheable (missing) -- just run it
        return _cached(str(path), mtime)

    return wrapper

try:
    from gerbonara import ExcellonFile, GerberFile
    from gerbonara.utils import MM
    GERBONARA_AVAILABLE = True
except Exception:  # pragma: no cover - defensive
    GerberFile = None  # type: ignore
    ExcellonFile = None  # type: ignore
    MM = None  # type: ignore
    GERBONARA_AVAILABLE = False


def _tool_diameter_mm(tool) -> float:
    """Tool diameter in mm.

    NOTE the unit trap: ``obj.converted('mm')`` converts an object's
    *coordinates* but NOT its shared aperture/tool, whose ``.diameter`` stays in
    the file's native unit. On an inch-native drill file that silently yields
    values 25.4x too small, so convert the tool explicitly.
    """
    if tool is None:
        return 0.0
    try:
        return float(MM(tool.diameter, tool.unit))
    except Exception:
        return 0.0

_ARC_SEGMENTS = 24  # tessellation steps for a full circle


def _tessellate_arc(p1: Tuple[float, float], p2: Tuple[float, float],
                    center: Tuple[float, float], clockwise: bool,
                    full_circle_steps: int = _ARC_SEGMENTS) -> List[Tuple[float, float]]:
    """Points along the arc from p1 to p2 about ``center`` (excluding p1)."""
    cx, cy = center
    a1 = math.atan2(p1[1] - cy, p1[0] - cx)
    a2 = math.atan2(p2[1] - cy, p2[0] - cx)
    r = math.hypot(p1[0] - cx, p1[1] - cy)
    # Sweep in the correct direction.
    sweep = a2 - a1
    if clockwise:
        while sweep > 0:
            sweep -= 2 * math.pi
        if sweep == 0:
            sweep = -2 * math.pi
    else:
        while sweep < 0:
            sweep += 2 * math.pi
        if sweep == 0:
            sweep = 2 * math.pi
    steps = max(2, int(round(full_circle_steps * abs(sweep) / (2 * math.pi))))
    pts: List[Tuple[float, float]] = []
    for i in range(1, steps + 1):
        a = a1 + sweep * (i / steps)
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _arcpoly_points(arc_poly, flip_handedness: bool = False) -> List[Tuple[float, float]]:
    """Flatten a gerbonara ArcPoly outline into (x, y) points, tessellating arcs.

    gerbonara 1.5's ``ArcPoly.approximate_arcs()`` is broken (calls a generator
    property as a method), so we walk ``.segments`` ourselves. Each segment is
    ``(p1, p2, (clockwise, center))``; a straight edge has ``clockwise is None``
    (and ``center == (None, None)``).

    ``flip_handedness`` inverts the sense of ``clockwise``. gerbonara reports
    the two kinds of outline arc in *different* frames, verified against
    hand-written Gerber of known area (tests/test_arc_tessellation.py):

      - arcs from an **aperture** outline (a Flash's shape, and the round end
        caps of a stroked Line) arrive in gerbonara's inverted frame -> flip
      - arcs from the **file's own path** (a Region boundary drawn with
        G02/G03) are already in the Gerber y-up frame -> do not flip

    Getting this backwards is silent and severe: a 180 degree round end cap
    swept the wrong way folds *into* the stroke instead of bulging out of it,
    turning every stroked trace into a bowtie whose boundary runs through the
    segment's own axis. That read as ~0 mm clearance all over pour-heavy boards
    (#14) -- an annular ring of exactly 0.0 on generous 60 mil pads, and
    spurious near-zero spacing and mask clearance. A region arc swept the wrong
    way is equally wrong in the other direction: a 90 degree corner becomes a
    270 degree sweep, tripling the polygon's area.

    Known limitation: a stroked **Arc** mixes both (aperture caps, path body),
    and we treat it as path-derived -- the body dominates and the caps are a
    sub-aperture-width detail. gerbonara 1.5's ArcPoly for a stroked arc is in
    any case malformed (a segment's two endpoints sit at different radii from
    its own stated centre), so its caps cannot be reproduced faithfully.
    """
    pts: List[Tuple[float, float]] = []
    for seg in arc_poly.segments:
        p1, p2, (clockwise, center) = seg[0], seg[1], seg[2]
        if not pts:
            pts.append((float(p1[0]), float(p1[1])))
        if clockwise is None:
            pts.append((float(p2[0]), float(p2[1])))
        else:
            cw = bool(clockwise) != flip_handedness
            pts.extend(_tessellate_arc((float(p1[0]), float(p1[1])),
                                       (float(p2[0]), float(p2[1])),
                                       (float(center[0]), float(center[1])),
                                       cw))
    return pts


# Object types whose outline arcs come from an *aperture* definition, and so
# arrive in gerbonara's inverted frame. See _arcpoly_points.
_APERTURE_DERIVED = ("Flash", "Line")


def _object_polygons_mm(obj) -> List[Polygon]:
    polys: List[Polygon] = []
    try:
        prims = obj.to_primitives("mm")
    except Exception:
        return polys
    flip = type(obj).__name__ in _APERTURE_DERIVED
    for prim in prims:
        try:
            arc_poly = prim.to_arc_poly()
        except Exception:
            continue
        pts = _arcpoly_points(arc_poly, flip_handedness=flip)
        if len(pts) >= 3:
            polys.append(Polygon(vertices=[Point2D(x=x, y=y) for x, y in pts]))
    return polys


@_cache_by_path_mtime
def gerber_polygons_mm(path: Path) -> List[Polygon]:
    """Parse a Gerber file and return filled outline polygons in mm."""
    if not GERBONARA_AVAILABLE:
        return []
    # Real-world artwork commonly draws pours with zero-size apertures, and
    # gerbonara warns once per occurrence (hundreds per board). The resulting
    # degenerate polygons are filtered downstream, so silence the noise rather
    # than emit thousands of warnings per run.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
        except Exception:
            return []

        dark: List[Polygon] = []
        clear: List[Polygon] = []
        for i, obj in enumerate(gf.objects):
            target = dark if getattr(obj, "polarity_dark", True) else clear
            pieces = _object_polygons_mm(obj)
            if len(pieces) > 1 and type(obj).__name__ == "Flash":
                flash = (str(path), i)
                for piece in pieces:
                    piece.flash = flash
            target.extend(pieces)
    return _apply_clear_polarity(dark, clear)


def _apply_clear_polarity(dark: List[Polygon], clear: List[Polygon]) -> List[Polygon]:
    """Fold clear-polarity (negative) regions into the copper as holes.

    A clear object -- a plane antipad, a cut-out -- removes the copper beneath it.
    Ignoring polarity (the old behaviour) rendered an antipad as *extra* copper,
    so a via in it read as buried-in-copper (0 mm clearance) and a netlist point
    in it leaked into the plane's net. Here each clear polygon becomes a HOLE in
    the dark polygon that contains it, so the void reads as a void.

    Order is not tracked (a dark object re-painted over a clear is rare and not
    modelled); antipads/clearances -- clears painted last -- are the case that
    matters and are handled exactly.
    """
    if not clear:
        return dark
    for c in clear:
        cb = c.bounds()
        ccx, ccy = 0.5 * (cb.min_x + cb.max_x), 0.5 * (cb.min_y + cb.max_y)
        for d in dark:
            db = d.bounds()
            if (db.min_x <= cb.min_x and db.max_x >= cb.max_x
                    and db.min_y <= cb.min_y and db.max_y >= cb.max_y
                    and d.contains_point(ccx, ccy)):
                d.holes.append(list(c.vertices))
                break
    return dark


@dataclass
class Trace:
    """A drawn conductor segment in mm (``width_mm`` is the aperture width)."""
    x1_mm: float
    y1_mm: float
    x2_mm: float
    y2_mm: float
    width_mm: float


def _aperture_width_mm(aperture) -> float:
    """Aperture width in mm.

    Same unit trap as drill tools: an aperture keeps the file's native unit even
    when the owning object is converted, so convert it explicitly.
    """
    if aperture is None:
        return 0.0
    try:
        return float(aperture.equivalent_width(MM))
    except Exception:
        return 0.0


@_cache_by_path_mtime
def gerber_traces_mm(path: Path) -> List[Trace]:
    """Drawn segments (traces) with their aperture width, in mm.

    Covers gerbonara ``Line`` *and* ``Arc`` objects — pcb-tools only exposed
    lines, so arc-routed traces were previously invisible to width/spacing
    checks. An arc contributes its endpoints (chord) for position; its width is
    exact.
    """
    if not GERBONARA_AVAILABLE:
        return []
    out: List[Trace] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
        except Exception:
            return []
        for obj in gf.objects:
            if not (hasattr(obj, "x1") and hasattr(obj, "y2")):
                continue  # Flash / Region: not a drawn segment
            try:
                m = obj.converted("mm")
                width = _aperture_width_mm(getattr(obj, "aperture", None))
                out.append(Trace(
                    x1_mm=float(m.x1), y1_mm=float(m.y1),
                    x2_mm=float(m.x2), y2_mm=float(m.y2), width_mm=width,
                ))
            except Exception:
                continue
    return out


@dataclass
class ApertureInfo:
    """One aperture definition, normalized to mm."""
    code: str                      # D-code, e.g. "D10"
    shape: str                     # circle|rectangle|obround|polygon|macro|unknown
    min_dim_mm: Optional[float]    # smallest positive dimension, None if none
    max_dim_mm: Optional[float]    # largest positive dimension, None if none
    detail: str


def _aperture_dims_mm(ap) -> Tuple[str, List[float], List[str]]:
    """(shape, positive dimensions in mm, notes) for a gerbonara aperture."""
    name = type(ap).__name__
    unit = getattr(ap, "unit", None)
    notes: List[str] = []

    def conv(v, label):
        if v is None:
            return None
        try:
            mm = float(MM(v, unit))
        except Exception:
            return None
        if mm <= 0.0:
            notes.append(f"{label}<=0")
            return None
        return mm

    if "Circle" in name:
        shape, raw = "circle", [("diameter", getattr(ap, "diameter", None))]
    elif "Rectangle" in name:
        shape, raw = "rectangle", [("w", getattr(ap, "w", None)), ("h", getattr(ap, "h", None))]
    elif "Obround" in name:
        shape, raw = "obround", [("w", getattr(ap, "w", None)), ("h", getattr(ap, "h", None))]
    elif "Polygon" in name:
        shape, raw = "polygon", [("diameter", getattr(ap, "diameter", None))]
    elif "Macro" in name:
        # A macro has no scalar size; fall back to its rendered bounding box.
        shape, raw = "macro", []
        try:
            (x0, y0), (x1, y1) = ap.bounding_box(unit)
            raw = [("bbox_w", abs(x1 - x0)), ("bbox_h", abs(y1 - y0))]
        except Exception:
            notes.append("macro bounding box unavailable")
    else:
        shape, raw = "unknown", []
        notes.append(f"unhandled aperture type {name}")

    dims = [d for d in (conv(v, k) for k, v in raw) if d is not None]
    return shape, dims, notes


def gerber_apertures_mm(path: Path) -> Optional[List[ApertureInfo]]:
    """Aperture definitions normalized to mm, or None if the file won't parse.

    gerbonara exposes a *typed* aperture model, so shapes and dimensions are
    read directly instead of sniffing numeric attributes off an untyped object.
    Dimensions are converted explicitly: an aperture keeps the file's native
    unit, so an inch-native file would otherwise report mm values 25.4x small.
    """
    if not GERBONARA_AVAILABLE:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
            aps = list(gf.apertures())
        except Exception:
            return None

    out: List[ApertureInfo] = []
    for ap in aps:
        shape, dims, notes = _aperture_dims_mm(ap)
        num = getattr(ap, "original_number", None)
        code = f"D{num}" if num is not None else "(unnumbered)"
        if dims:
            detail = f"extracted {len(dims)} dim(s), min={min(dims):.4f}mm, max={max(dims):.4f}mm"
        else:
            detail = "no positive dimension found"
        if notes:
            detail += f" ({', '.join(notes)})"
        out.append(ApertureInfo(
            code=code, shape=shape,
            min_dim_mm=min(dims) if dims else None,
            max_dim_mm=max(dims) if dims else None,
            detail=detail,
        ))
    return out


def gerber_aperture_use_bbox_mm(path: Path, code: str):
    """Bounding box (min_x, min_y, max_x, max_y) in mm of the first object drawn
    with aperture ``code`` (e.g. ``"D10"``), or None.

    Lets a finding about an aperture *definition* be pinned to somewhere that
    aperture is actually used, so violation markers still land on the board.
    """
    if not GERBONARA_AVAILABLE:
        return None
    try:
        num = int(str(code).lstrip("Dd"))
    except (TypeError, ValueError):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
        except Exception:
            return None
        for obj in gf.objects:
            ap = getattr(obj, "aperture", None)
            if ap is None or getattr(ap, "original_number", None) != num:
                continue
            try:
                (x0, y0), (x1, y1) = obj.bounding_box(MM)
                return (float(x0), float(y0), float(x1), float(y1))
            except Exception:
                return None
    return None


@_cache_by_path_mtime
def gerber_flash_polygons_mm(path: Path) -> List[Polygon]:
    """Filled outlines of *flashed* features only (pads), in mm.

    Flashes are aperture placements — pads — as opposed to drawn Line/Arc
    conductors. Keeping them separate matters on a copper layer, where counting
    traces as pads would skew pad-matching checks.
    """
    if not GERBONARA_AVAILABLE:
        return []
    polys: List[Polygon] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
        except Exception:
            return []
        for obj in gf.objects:
            # A Flash has a position but no second endpoint.
            if hasattr(obj, "x1") or not hasattr(obj, "x"):
                continue
            polys.extend(_object_polygons_mm(obj))
    return polys


@_cache_by_path_mtime
def gerber_edges_mm(path: Path):
    """Outline edges in mm as ``(p_start, p_end, kind, radius, direction)``.

    ``kind`` is ``"line"`` or ``"arc"``; arcs carry their true radius and
    ``"clockwise"``/``"counterclockwise"`` direction. This is the shape the
    outline/contour checks consume, and it is where gerbonara pays off most:
    the pcb-tools path chord-approximated arcs, so a curved board edge or a
    filleted corner lost its radius entirely.
    """
    if not GERBONARA_AVAILABLE:
        return []
    # (start, end, kind, radius, direction) -- radius/direction are None for lines
    edges: List[
        Tuple[Tuple[float, float], Tuple[float, float], str, Optional[float], Optional[str]]
    ] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            gf = GerberFile.open(str(path))
        except Exception:
            return []
        for obj in gf.objects:
            try:
                m = obj.converted("mm")
            except Exception:
                continue
            if not (hasattr(m, "x1") and hasattr(m, "y2")):
                continue  # Flash / Region: not an edge
            start, end = (float(m.x1), float(m.y1)), (float(m.x2), float(m.y2))
            if hasattr(m, "clockwise") and hasattr(m, "cx"):
                center = getattr(m, "center", None)
                if isinstance(center, (tuple, list)) and len(center) == 2:
                    cx, cy = float(center[0]), float(center[1])
                else:  # fall back to the absolute centre fields
                    cx, cy = float(m.cx), float(m.cy)
                radius = math.hypot(start[0] - cx, start[1] - cy)
                direction = "clockwise" if bool(m.clockwise) else "counterclockwise"
                edges.append((start, end, "arc", radius, direction))
            else:
                edges.append((start, end, "line", None, None))
    return edges


def _outline_line_segments_mm(
    path: Path,
) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """Outline geometry as fine ``(start, end)`` line segments, arcs tessellated.

    Chaining needs plain line segments; an arc edge is expanded into short
    chords about its true centre so a curved board edge keeps its shape.
    """
    segs: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    for start, end, kind, radius, direction in gerber_edges_mm(path):
        if kind != "arc" or radius is None or radius <= 0.0 or direction is None:
            segs.append((start, end))
            continue
        # Recover the arc centre from the two endpoints, radius and direction.
        mx, my = 0.5 * (start[0] + end[0]), 0.5 * (start[1] + end[1])
        dx, dy = end[0] - start[0], end[1] - start[1]
        chord = math.hypot(dx, dy)
        if chord <= 0.0 or chord > 2.0 * radius:
            segs.append((start, end))  # degenerate: fall back to the chord
            continue
        h = math.sqrt(max(0.0, radius * radius - 0.25 * chord * chord))
        ux, uy = -dy / chord, dx / chord  # unit normal to the chord
        # Two candidate centres; the direction (in the Gerber y-up frame) picks one.
        clockwise = direction == "clockwise"
        sign = -1.0 if clockwise else 1.0
        cx, cy = mx + sign * h * ux, my + sign * h * uy
        pts = [start] + _tessellate_arc(start, end, (cx, cy), clockwise)
        for i in range(len(pts) - 1):
            segs.append((pts[i], pts[i + 1]))
    return segs


def _poly_area_2d(pts: List[Tuple[float, float]]) -> float:
    s = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) * 0.5


def outline_contours_mm(path: Path, tol: float = 1e-3) -> List[List[Tuple[float, float]]]:
    """Closed contours of the board outline in mm, largest area first.

    The outline layer is stroked (often with a zero-width aperture), so it
    arrives as a bag of individual segments rather than closed shapes. We chain
    them end-to-end into loops and keep only the CLOSED ones.

    Open chains -- dimension lines, registration/plot marks, unclosed text --
    are dropped, so a stray mark that sits just outside the board is not mistaken
    for the board edge. That false "edge" was measured against its own stray
    copper twin and reported 0.000 mm clearance (#18). The board boundary is the
    largest-area closed contour; smaller closed contours are internal cutouts
    and slots, which are also real edges.
    """
    segs = _outline_line_segments_mm(path)
    if not segs:
        return []

    def key(p: Tuple[float, float]) -> Tuple[int, int]:
        return (round(p[0] / tol), round(p[1] / tol))

    adj: dict = {}
    for idx, (a, b) in enumerate(segs):
        adj.setdefault(key(a), []).append((idx, a, b))
        adj.setdefault(key(b), []).append((idx, b, a))

    used: set = set()
    contours: List[List[Tuple[float, float]]] = []
    for idx0, (a0, b0) in enumerate(segs):
        if idx0 in used:
            continue
        used.add(idx0)
        chain = [a0]
        cur = b0
        start_key = key(a0)
        closed = False
        for _ in range(len(segs) + 1):
            chain.append(cur)
            if key(cur) == start_key and len(chain) > 2:
                closed = True
                break
            nxt = None
            for (i2, _p, q) in adj.get(key(cur), []):
                if i2 not in used:
                    nxt = (i2, q)
                    break
            if nxt is None:
                break
            used.add(nxt[0])
            cur = nxt[1]
        if closed and len(chain) >= 4:
            contours.append(chain[:-1])  # drop the repeated closing point

    contours.sort(key=_poly_area_2d, reverse=True)
    return contours


def outline_open_endpoints_mm(path: Path, tol: float = 1e-3) -> List[Tuple[float, float]]:
    """Endpoints where the outline does not connect -- the gaps in an open profile.

    Each outline segment contributes two endpoints; a point where an odd number
    of segment ends meet (in practice, exactly one) is a dangling end: the
    outline is not closed there. A properly closed loop has every point met by an
    even number of ends. Returned in mm, deduplicated to the chaining tolerance.

    Used with :func:`outline_contours_mm` to tell an outline that fails to close
    (a real, unroutable defect) from one that closes fine but also carries stray
    dimension lines (which have dangling ends of their own and are harmless).
    """
    segs = _outline_line_segments_mm(path)
    if not segs:
        return []

    def key(p: Tuple[float, float]) -> Tuple[int, int]:
        return (round(p[0] / tol), round(p[1] / tol))

    degree: dict = {}
    coord: dict = {}
    for a, b in segs:
        for p in (a, b):
            k = key(p)
            degree[k] = degree.get(k, 0) + 1
            coord.setdefault(k, p)

    return [coord[k] for k, d in degree.items() if d % 2 == 1]


# --------------------------------------------------------------------------- #
# Excellon (drills / slots)
# --------------------------------------------------------------------------- #

@dataclass
class DrillHit:
    """A drilled hole in mm."""
    x_mm: float
    y_mm: float
    diameter_mm: float
    plated: Optional[bool] = None


@dataclass
class DrillSlot:
    """A routed slot in mm (``width_mm`` is the routing tool diameter)."""
    x1_mm: float
    y1_mm: float
    x2_mm: float
    y2_mm: float
    width_mm: float
    plated: Optional[bool] = None


def _open_excellon(path: Path):
    if not GERBONARA_AVAILABLE:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ExcellonFile.open(str(path))
    except Exception:
        return None


def excellon_hits_mm(path: Path) -> List[DrillHit]:
    """Drilled holes in mm. Slots are reported by :func:`excellon_slots_mm`."""
    ex = _open_excellon(path)
    if ex is None:
        # gerbonara could not parse this file (e.g. G85 slots) -- fall back so we
        # do not lose its drills entirely (#17).
        parsed = parse_excellon_mm(path)
        if parsed is None:
            return []
        return [
            DrillHit(x_mm=h.x_mm, y_mm=h.y_mm, diameter_mm=h.diameter_mm)
            for h in parsed.hits
        ]
    hits: List[DrillHit] = []
    try:
        objs = list(ex.drills())
    except Exception:
        try:
            objs = list(ex.objects)
        except Exception:
            return []
    for obj in objs:
        try:
            m = obj.converted("mm")
            dia = _tool_diameter_mm(getattr(obj, "tool", None))
            if dia <= 0.0:
                continue
            hits.append(DrillHit(
                x_mm=float(m.x), y_mm=float(m.y), diameter_mm=dia,
                plated=getattr(m, "plated", None),
            ))
        except Exception:
            continue
    return hits


def _fallback_slots_mm(path: Path) -> List[DrillSlot]:
    parsed = parse_excellon_mm(path)
    if parsed is None:
        return []
    return [
        DrillSlot(x1_mm=s.x1_mm, y1_mm=s.y1_mm, x2_mm=s.x2_mm, y2_mm=s.y2_mm,
                  width_mm=s.width_mm)
        for s in parsed.slots
    ]


def excellon_slots_mm(path: Path) -> List[DrillSlot]:
    """Routed slots in mm."""
    ex = _open_excellon(path)
    if ex is None:
        return _fallback_slots_mm(path)  # e.g. G85 slots gerbonara rejects
    out: List[DrillSlot] = []
    try:
        slots = list(ex.slots())
    except Exception:
        # gerbonara parsed the file but exposes no slot iterator here; a
        # G85-bearing file would have failed open() and taken the path above.
        return _fallback_slots_mm(path)
    for s in slots:
        try:
            m = s.converted("mm")
            width = _tool_diameter_mm(getattr(s, "tool", None))
            out.append(DrillSlot(
                x1_mm=float(m.x1), y1_mm=float(m.y1),
                x2_mm=float(m.x2), y2_mm=float(m.y2),
                width_mm=width, plated=getattr(m, "plated", None),
            ))
        except Exception:
            continue
    return out


def excellon_tool_diameters_mm(path: Path) -> List[float]:
    """Distinct drill tool diameters in mm (hole sizes actually used)."""
    return sorted({h.diameter_mm for h in excellon_hits_mm(path)})
