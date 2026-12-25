"""Turns an OSM section into an SVG ready for Ink/Stitch.

How each object type is stitched (stitch type, width, density, color, on/off)
is defined in the style (see style.py and styles/*.json).

All dimensions in the code are in mm on the fabric.
"""
import argparse
import heapq
import functools
import json
import math
import subprocess
import sys
from pathlib import Path

from pyproj import Transformer
import numpy as np
from scipy.spatial import Voronoi
import shapely
from shapely import STRtree, wkt
import networkx as nx
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import linemerge, nearest_points, polygonize, unary_union
from xml.sax.saxutils import escape, quoteattr

from lettering import INKSTITCH, PX, colored, drawn, with_trim_after
from lettering import render as render_text
from style import AREA_LAYERS, LINE_LAYERS, ROUTING, load_style, set_path

MAJOR = {"motorway", "trunk", "primary", "secondary"}
MEDIUM = {"tertiary"}
MINOR = {"residential", "unclassified", "living_street", "pedestrian"}
SERVICE = {"service"}
PATHS = {"path", "footway", "cycleway", "bridleway", "steps"}
# Subtypes that are clutter (parking lot aisles) or part of a road that is already
# drawn (sidewalks and crossings mapped as separate ways, e.g. footway=sidewalk)
SKIP_SERVICE = {"parking_aisle", "drive-through"}
SKIP_PATH = {"sidewalk", "crossing"}
RAIL = {"rail", "light_rail", "subway"}
GREEN = {("leisure", "park"), ("leisure", "garden"), ("leisure", "playground"),
         ("landuse", "forest"), ("natural", "wood"), ("landuse", "cemetery"),
         ("landuse", "meadow"), ("landuse", "allotments"), ("landuse", "grass"),
         ("landuse", "village_green"), ("landuse", "recreation_ground"), ("landuse", "orchard"),
         ("natural", "grassland"), ("natural", "heath"), ("natural", "scrub")}
WATER = {("natural", "water"), ("waterway", "riverbank")}
BEACH = {("natural", "beach")}
# The sea is not an object in OSM; it is derived from natural=coastline ways
# (land on the left, water on the right in drawing direction)
COASTLINE = ("natural", "coastline")

# Parallel lines of a class closer than MERGE_M meters (but at least
# MERGE_FACTOR x line width) are merged into one centerline
MERGE_M = {"major": 30, "medium": 25, "minor": 0, "rail": 20, "service": 0, "paths": 0}
MERGE_FACTOR = {"major": 1.1, "medium": 1.1, "minor": 1.5, "rail": 2.0, "service": 1.5, "paths": 1.5}
# Overlaps with a higher class count as parallel only below this angle (degrees);
# steeper ones are crossings, e.g. a wide railway track under a road bridge
PARALLEL_ANGLE = 30

# Tunnels and covered sections up to this length that connect visible lines of the
# same class at both ends (e.g. under a wide bridge) are stitched like the surface
PASSAGE_M = 100

OSM_SOURCE = "https://www.openstreetmap.org"
OSM_RIGHTS = "Map data © OpenStreetMap contributors, ODbL – https://www.openstreetmap.org/copyright"


# ---------------------------------------------------------------- Geometry

def lines_of(geom):
    if geom.is_empty:
        return []
    if isinstance(geom, LineString):
        return [geom]
    if hasattr(geom, "geoms"):
        return [g for part in geom.geoms for g in lines_of(part)]
    return []


def polys_of(geom):
    if geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if hasattr(geom, "geoms"):
        return [g for part in geom.geoms for g in polys_of(part)]
    return []


def clean_area(geom, s, min_area=None):
    """Morphological opening/closing, simplify, remove small bits."""
    a = s["min_feature"] / 2
    geom = geom.buffer(-a).buffer(a).buffer(a).buffer(-a)
    geom = geom.simplify(s["simplify"])
    min_area = min_area or s["min_area"]
    out = []
    for p in polys_of(geom):
        if p.area < min_area:
            continue
        holes = [h for h in p.interiors if Polygon(h).area >= min_area]
        out.append(Polygon(p.exterior, holes))
    return unary_union(out)


def merge_lines(lines, s):
    merged = shapely.line_merge(unary_union(lines)) if lines else MultiLineString()
    return [l.simplify(s["simplify"]) for l in lines_of(merged) if l.length >= s["min_line"]]


def drop_parallel(lines, blocker, s, guides=()):
    """Removes long sections running inside `blocker` along one of the `guides`
    (the higher-class lines; e.g. the second carriageway of a dual carriageway),
    but keeps short overlaps at junctions and lines crossing at an angle."""
    if blocker is None or blocker.is_empty:
        return lines
    tree = STRtree(guides) if guides else None
    min_cos = math.cos(math.radians(PARALLEL_ANGLE))

    def along(p):
        if tree is None:
            return True
        mid = p.interpolate(0.5, normalized=True)
        g = guides[tree.nearest(mid)]
        d = g.project(mid)
        a, b = g.interpolate(max(d - 0.5, 0)), g.interpolate(min(d + 0.5, g.length))
        (x0, y0), (x1, y1) = p.coords[0], p.coords[-1]
        u, v = (b.x - a.x, b.y - a.y), (x1 - x0, y1 - y0)
        n = math.hypot(*u) * math.hypot(*v)
        return n == 0 or abs(u[0] * v[0] + u[1] * v[1]) / n > min_cos

    keep = []
    for line in lines:
        inside = line.intersection(blocker)
        long_inside = [p for p in lines_of(inside) if p.length > s["parallel_min_length"] and along(p)]
        if not long_inside:
            keep.append(line)
            continue
        rest = line.difference(unary_union(long_inside).buffer(0.01))
        keep += [p for p in lines_of(rest) if p.length >= s["min_line"]]
    return keep


def centerlines(lines, d, s):
    """Medial axis of all lines of a class: buffer (radius d), union, and determine the
    skeleton of the area via a Voronoi diagram. Dual carriageways and bundles of
    tracks less than 2*d apart thus become one line, and junctions meet in a
    single point."""
    if not lines:
        return []
    return list(_centerlines(shapely.to_wkb(shapely.geometrycollections(lines)), d, s["simplify"], s["min_line"]))


@functools.lru_cache(maxsize=200)
def _centerlines(wkb, d, simplify, min_line):
    """The slowest step, cached: most style changes leave the lines of a section as they are."""
    lines = lines_of(shapely.from_wkb(wkb))
    poly = unary_union([l.buffer(d) for l in lines]).simplify(d / 10)
    # SciPy's diagram (Qhull) is many times faster than the one of GEOS
    pts = np.unique(shapely.get_coordinates(shapely.segmentize(poly.boundary, d / 3)), axis=0)
    diagram = Voronoi(pts)
    ridges = np.array(diagram.ridge_vertices)
    ends = diagram.vertices[ridges[(ridges >= 0).all(axis=1)]]  # without the infinite ones
    edges = shapely.linestrings(ends[(ends[:, 0] != ends[:, 1]).any(axis=1)])
    shapely.prepare(poly)
    skeleton = unary_union(edges[shapely.contains_properly(poly, edges)])

    # prune the skeleton's spurs (towards the corners of the buffer area)
    for _ in range(6):
        pieces = lines_of(shapely.line_merge(skeleton))
        degree = {}
        for l in pieces:
            for c in (key(l.coords[0]), key(l.coords[-1])):
                degree[c] = degree.get(c, 0) + 1
        keep = [l for l in pieces
                if l.length >= 2 * d
                or (degree[key(l.coords[0])] == 1) == (degree[key(l.coords[-1])] == 1)]
        if len(keep) == len(pieces):
            break
        skeleton = unary_union(keep)
    return tuple(l.simplify(simplify) for l in lines_of(shapely.line_merge(skeleton)) if l.length >= min_line)


def cut_lines(lines, cutter, s):
    """Cut lines at an area (satin ends at a crossing satin)."""
    out = []
    for line in lines:
        out += [p for p in lines_of(line.difference(cutter)) if p.length >= s["min_line"]]
    return out


def split_sharp(line, max_angle=60):
    """Split satin columns at sharp bends so the rails do not cross."""
    pts = list(line.coords)
    parts, cur = [], [pts[0]]
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        cur.append(b)
        h1 = math.atan2(b[1] - a[1], b[0] - a[0])
        h2 = math.atan2(c[1] - b[1], c[0] - b[0])
        turn = abs((math.degrees(h2 - h1) + 180) % 360 - 180)
        if turn > max_angle:
            parts.append(cur)
            cur = [b]
    cur.append(pts[-1])
    parts.append(cur)
    return [LineString(p) for p in parts if len(p) >= 2]


def satin_rails(line, width):
    """Two rails with the same number of nodes (mitered at every node)."""
    pts = list(line.coords)
    normals = []
    for i in range(len(pts) - 1):
        (x1, y1), (x2, y2) = pts[i], pts[i + 1]
        d = math.hypot(x2 - x1, y2 - y1) or 1e-9
        normals.append((-(y2 - y1) / d, (x2 - x1) / d))
    left, right = [], []
    for i, (x, y) in enumerate(pts):
        if i == 0:
            nx, ny = normals[0]
        elif i == len(pts) - 1:
            nx, ny = normals[-1]
        else:
            (ax, ay), (bx, by) = normals[i - 1], normals[i]
            mx, my = ax + bx, ay + by
            m = math.hypot(mx, my) or 1e-9
            mx, my = mx / m, my / m
            scale = min(1 / max(mx * bx + my * by, 1e-3), 2.0)
            nx, ny = mx * scale, my * scale
        h = width / 2
        left.append((x + nx * h, y + ny * h))
        right.append((x - nx * h, y - ny * h))
    return left, right


def track_walk(line, width, spacing):
    """Railway track as one closed running-stitch path: out along the left rail with
    a spike across to the right rail at every sleeper, back along the right rail.
    Rails are stitched once, sleepers twice (the two end sleepers once)."""
    coords = list(line.coords)
    n = max(1, round(line.length / spacing))
    ties = [line.length * k / n for k in range(n + 1)]
    cum = np.cumsum([0] + [math.dist(a, b) for a, b in zip(coords, coords[1:])])
    # vertices stay so the rails follow curves; those right next to a sleeper merge into it
    bends = [d for d in cum[1:-1] if min(abs(d - t) for t in ties) > 0.1]
    stations = sorted([(d, True) for d in ties] + [(d, False) for d in bends])
    pts = [line.interpolate(d).coords[0] for d, _ in stations]
    left, right = satin_rails(LineString(pts), width)
    walk = [left[0]]
    for i in range(1, len(pts)):
        walk.append(left[i])
        if stations[i][1] and i < len(pts) - 1:
            walk += [right[i], left[i]]
    return walk + right[::-1] + [left[0]]


# ---------------------------------------------------------------- Ordering

def order_paths(items, start):
    """Greedy nearest neighbour; lines may be reversed."""
    items = list(items)
    ordered, pos = [], start
    while items:
        best, best_d, best_rev = None, float("inf"), False
        for i, it in enumerate(items):
            for rev in ((False, True) if it["reversible"] else (False,)):
                p = it["end"] if rev else it["start"]
                d = math.dist(pos, p)
                if d < best_d:
                    best, best_d, best_rev = i, d, rev
        it = items.pop(best)
        if best_rev:
            it = it["reverse"]()
        ordered.append(it)
        pos = it["end"]
    return ordered, pos


def key(c):
    return (round(c[0], 3), round(c[1], 3))


class Network:
    """Line network for travel paths between two objects.

    Each edge belongs to an object (owner = (kind, no, color, covers)) or is a
    short connector (owner None). A travel path may use an edge if it will be
    stitched over later anyway (not yet stitched and satin or multi-pass stitch)
    or if it already exists as a running stitch in the same color."""

    def __init__(self, lines, s):
        geoms = [l for l, _ in lines]
        tree = STRtree(geoms)
        connectors = []
        for i, line in enumerate(geoms):
            # connect open lines at both ends, rings (buildings, tracks) at their nearest point
            probes = [line] if line.is_closed else [Point(line.coords[0]), Point(line.coords[-1])]
            snap = s["ring_snap"] if line.is_closed else s["snap_distance"]
            for p in probes:
                best = None
                for j in tree.query(p, predicate="dwithin", distance=snap):
                    if j == i:
                        continue
                    d = geoms[j].distance(p)
                    if d < 1e-6:
                        best = None
                        break
                    # prefer connecting outlines to roads/rail rather than to neighboring outlines
                    rank = (geoms[j].is_closed, d) if line.is_closed else (False, d)
                    if best is None or rank < best[0]:
                        best = (rank, j)
                if best:
                    connectors.append(LineString(nearest_points(p, geoms[best[1]])))
        # graph of individual segments so every vertex is a node
        self.g = nx.Graph()
        for piece in lines_of(unary_union(geoms + connectors)):
            mid = piece.interpolate(0.5, normalized=True)
            owner = None
            for j in tree.query(mid, predicate="dwithin", distance=1e-4):
                owner = lines[j][1]
                if owner[0] == "run":
                    break
            for c1, c2 in zip(piece.coords, piece.coords[1:]):
                a, b = key(c1), key(c2)
                if a != b:
                    self.g.add_edge(a, b, weight=math.dist(c1, c2), coords=[c1, c2], owner=owner)

    def _nearest(self, src, targets, limit, usable):
        """Dijkstra from src over usable edges, stopping at the first node accepted by
        targets (the nearest one), at most limit away: (node path, match) or None."""
        if src not in self.g:
            return None
        dist, prev, done, heap = {src: 0.0}, {}, set(), [(0.0, src)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > limit:
                return None
            if u in done:
                continue
            if (match := targets(u)) is not None:
                path = [u]
                while path[-1] != src:
                    path.append(prev[path[-1]])
                return path[::-1], match
            done.add(u)
            for v, data in self.g[u].items():
                if v not in done and usable(data["owner"]):
                    nd = d + data["weight"]
                    if nd < dist.get(v, math.inf):
                        dist[v], prev[v] = nd, u
                        heapq.heappush(heap, (nd, v))
        return None

    def route(self, items, pos, sewn, s, color):
        """Greedy: always pick next the object that is cheapest to reach: by a short
        jump, via the network, or with a trim (which is worth trim_penalty mm of
        travel). Returns objects + travel paths."""
        def usable(o):
            if o is None:
                return True
            kind, _, c, covers = o
            if o not in sewn:
                return covers or c == color
            return kind == "run" and c == color

        # entry points: open lines at either end, rings (outlines, tracks) at any vertex
        items, refs, pts = list(items), [], []
        for i, it in enumerate(items):
            if it.get("ring"):
                refs += [(i, j) for j in range(len(it["coords"]) - 1)]
                pts += it["coords"][:-1]
            else:
                refs += [(i, False), (i, True)]
                pts += [it["start"], it["end"]]
        pts = np.asarray(pts, dtype=float).reshape(-1, 2)
        item_of = np.array([i for i, _ in refs], dtype=int)
        alive = np.ones(len(refs), dtype=bool)
        at_node = {}
        for k, p in enumerate(pts):
            at_node.setdefault(key(p), []).append(k)

        def target(u):
            return next((k for k in at_node.get(u, ()) if alive[k]), None)

        out, trims = [], 0
        for _ in range(len(items)):
            e = np.where(alive, np.hypot(pts[:, 0] - pos[0], pts[:, 1] - pos[1]), np.inf)
            k, path, trim = int(np.argmin(e)), None, False
            # the network is never shorter than the straight line, so a jump wins
            if e[k] > s["jump_distance"]:
                found = self._nearest(key(pos), target, min(s["max_travel"], e[k] + s["trim_penalty"]), usable)
                if found:
                    path, k = found
                else:
                    trim = True
            i, rev = refs[k]
            alive[item_of == i] = False
            it = items[i]
            if it.get("ring"):
                it = it["rotate"](rev)
            elif rev:
                it = it["reverse"]()
            if trim:
                trims += 1
                if out:
                    out[-1]["trim_after"] = True
            elif path and len(path) > 1:
                coords = [path[0]]
                for u, v in zip(path, path[1:]):
                    c = self.g[u][v]["coords"]
                    coords += (c if key(c[0]) == u else c[::-1])[1:]
                out.append({"kind": "run", "coords": coords, "start": coords[0], "end": coords[-1], "color": color,
                            "bean": 0, "stitch_length": 2.0, "display_width": 0.15, "travel": True})
            out.append(it)
            sewn.add(it["owner"])
            pos = it["end"]
        return out, pos, trims


def line_item(line, kind, **kw):
    coords = list(line.coords)
    def make(c):
        return {"kind": kind, "coords": c, "start": c[0], "end": c[-1], "reversible": True,
                "reverse": lambda: make(c[::-1]),
                "rotate": lambda j: make(c[j:-1] + c[:j] + [c[j]]), **kw}
    return make(coords)


def poly_item(poly, kind, **kw):
    c = poly.exterior.coords[0]
    return {"kind": kind, "poly": poly, "start": c, "end": c, "reversible": False, **kw}


def order_colors(colors, prev=None, nxt=None):
    """Color order within a stage: put connecting colors at the edges to keep
    color changes to a minimum."""
    return sorted(colors, key=lambda c: (c != prev, c == nxt))


# ---------------------------------------------------------------- SVG

def fmt(pts):
    return " ".join(f"{x:.3f},{y:.3f}" for x, y in pts)


def path_d_poly(poly):
    rings = [poly.exterior] + list(poly.interiors)
    return " ".join(f"M {fmt(r.coords[:-1])} Z" for r in rings)


def attrs(d):
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in d.items())


def svg_element(it, ident):
    k, color = it["kind"], it["color"]
    if k == "raw":  # pre-built group (lettering)
        return "    " + it["svg"]
    base = {"id": ident}
    if it.get("trim_after"):
        base["inkstitch:trim_after"] = "True"
    if k == "fill":
        base.update({
            "d": path_d_poly(it["poly"]),
            "style": f"fill:{color};fill-rule:evenodd;stroke:none;fill-opacity:{it['opacity']}",
            "inkstitch:fill_method": it["method"],
            "inkstitch:angle": it["angle"],
            "inkstitch:row_spacing_mm": it["row_spacing"],
            "inkstitch:max_stitch_length_mm": it["stitch_length"],
            "inkstitch:running_stitch_length_mm": it["stitch_length"] if it["method"] == "contour_fill" else 2.0,
            "inkstitch:fill_underlay": "True" if it["underlay"] else "False",
            "inkstitch:fill_underlay_angle": it["angle"] + 90,
            "inkstitch:fill_underlay_row_spacing_mm": 1.5,
            "inkstitch:expand_mm": 0.2 if it["underlay"] else 0,
            "inkstitch:staggers": 4,
        })
        if it.get("strategy") is not None:
            base["inkstitch:contour_strategy"] = it["strategy"]
    elif k == "satin":
        left, right = satin_rails(LineString(it["coords"]), it["width"])
        base.update({
            "d": f"M {fmt(left)} M {fmt(right)}",
            "style": f"fill:none;stroke:{color};stroke-width:0.15",
            "inkstitch:satin_column": "True",
            "inkstitch:zigzag_spacing_mm": it["density"],
            "inkstitch:pull_compensation_mm": it["pull_compensation"],
            "inkstitch:center_walk_underlay": "True",
            "inkstitch:contour_underlay": "True" if it["width"] >= 1.5 else "False",
        })
    elif k == "run":
        base.update({
            "d": f"M {fmt(it['coords'])}",
            "style": f"fill:none;stroke:{color};stroke-width:{it.get('display_width', 0.5)};stroke-linecap:round;stroke-linejoin:round",
            "inkstitch:running_stitch_length_mm": it.get("stitch_length", 2.0),
            "inkstitch:bean_stitch_repeats": it.get("bean", 1),
        })
    return f"    <path {attrs(base)} />"


def rdf_metadata(meta):
    """Dublin Core metadata, shown by Inkscape under Document Properties > Metadata."""
    if not meta:
        return ""
    fields = "".join(f"<dc:{k}>{escape(str(v))}</dc:{k}>" for k, v in meta.items() if v)
    return (f'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
            f'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:cc="http://creativecommons.org/ns#">'
            f'<cc:Work rdf:about="">{fields}</cc:Work></rdf:RDF>')


def write_svg(path, layers, w, h, meta=None, fabric=None):
    """fabric: color of the fabric, set as page color; Inkscape shows the design on
    it and Ink/Stitch's PNG export uses it as background."""
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" '
        f'xmlns:inkstitch="http://inkstitch.org/namespace" '
        f'width="{w}mm" height="{h}mm" viewBox="0 0 {w} {h}">',
        f'  <metadata><inkstitch:inkstitch_svg_version>4</inkstitch:inkstitch_svg_version>'
        f'{rdf_metadata(meta)}</metadata>',
    ]
    if fabric:
        out.append(f'  <sodipodi:namedview pagecolor="{fabric}" inkscape:pageopacity="1" '
                   f'inkscape:document-units="mm" />')
    defs = {it["defs"] for _, items in layers for it in items if it.get("defs")}
    if defs:  # symbols of Ink/Stitch commands used by the lettering
        out.append("  <defs>" + "\n".join(defs) + "</defs>")
    n = 0
    for name, items in layers:
        out.append(f'  <g inkscape:groupmode="layer" inkscape:label={quoteattr(name)}>')
        for it in items:
            n += 1
            out.append(svg_element(it, f"{it['kind']}{n}"))
        out.append("  </g>")
    out.append("</svg>")
    Path(path).write_text("\n".join(out))


def write_plain_svg(path, plain, style, w, h, meta=None):
    """Plain SVG for further editing: the generalized geometry before conversion
    to stitches, one Inkscape layer per map layer, no Ink/Stitch parameters,
    no travel paths. Lines are single centerlines with the stitched width."""
    L = style["layers"]
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" '
        f'width="{w}mm" height="{h}mm" viewBox="0 0 {w} {h}">',
        f'  <metadata>{rdf_metadata(meta)}</metadata>',
        # fabric color as page color instead of a rectangle that would be stitched
        f'  <sodipodi:namedview pagecolor="{style["fabric"]["color"]}" inkscape:pageopacity="1" '
        f'inkscape:document-units="mm" />',
    ]

    def layer(name, elements):
        if elements:
            out.append(f'  <g id="{name}" inkscape:groupmode="layer" inkscape:label={quoteattr(L[name]["label"])}>')
            out.extend(f'    <path id="{name}{i}" {e} />' for i, e in enumerate(elements, 1))
            out.append("  </g>")

    for name, polys in plain["areas"].items():
        cfg = L[name]
        if cfg["stitch"] == "outline":
            st = f"fill:none;stroke:{cfg['color']};stroke-width:{line_width(cfg)};stroke-linejoin:round"
        else:
            st = f"fill:{cfg['color']};fill-opacity:{fill_opacity(cfg)};fill-rule:evenodd;stroke:none"
        layer(name, [f'd="{path_d_poly(p)}" style="{st}"' for p in polys])
    for name in reversed(LINE_LAYERS):  # higher classes on top
        if name in plain["lines"]:
            cfg = L[name]
            st = (f"fill:none;stroke:{cfg['color']};stroke-width:{line_width(cfg)};"
                  "stroke-linecap:round;stroke-linejoin:round")
            layer(name, [f'd="M {fmt(l.coords)}" style="{st}"' for l in plain["lines"][name]])
    if plain["frame"] is not None:
        cfg = L["frame"]
        st = f'style="fill:none;stroke:{cfg["color"]};stroke-width:{line_width(cfg)}"'
        layer("frame", [f'd="{path_d_poly(plain["frame"])}" {st}']
              + ([f'd="M {fmt(plain["panel_border"].coords)}" {st}'] if plain.get("panel_border") else []))
    if plain.get("label"):  # with Ink/Stitch parameters: Ink/Stitch's lettering tool can edit it again
        out.append(f'  <defs>{plain["label"]["defs"]}</defs>')
        out.append(f'  <g id="label" inkscape:groupmode="layer" inkscape:label={quoteattr(L["label"]["label"])}>'
                   f'{plain["label"]["svg"]}</g>')
    out.append("</svg>")
    Path(path).write_text("\n".join(out))


def write_preview_svg(path, layers, w, h, fabric="#f5f2ea"):
    """Quick view for the web: satins as wide lines, travel paths hidden."""
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}mm" height="{h}mm" viewBox="0 0 {w} {h}">',
           f'<rect width="{w}" height="{h}" fill="{fabric}"/>']
    for _, items in layers:
        for it in items:
            c = it["color"]
            if it.get("travel"):
                continue
            if it["kind"] == "raw":
                out.append(it["preview"])
            elif it["kind"] == "fill":
                out.append(f'<path d="{path_d_poly(it["poly"])}" fill="{c}" fill-opacity="{it["opacity"]}" fill-rule="evenodd"/>')
            elif it["kind"] == "satin":
                out.append(f'<polyline points="{fmt(it["coords"])}" fill="none" stroke="{c}" '
                           f'stroke-width="{it["width"]}" stroke-linejoin="round"/>')
            else:
                sw = 0.45 if it.get("bean", 1) else 0.25
                out.append(f'<polyline points="{fmt(it["coords"])}" fill="none" stroke="{c}" '
                           f'stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round"/>')
    out.append("</svg>")
    Path(path).write_text("\n".join(out))


# ---------------------------------------------------------------- Main

def lowered(t):
    """Below its surroundings: tunnel, covered or negative layer."""
    if t.get("tunnel", "no") != "no" or t.get("covered", "no") != "no":
        return True
    try:
        return int(t.get("layer", 0)) < 0
    except ValueError:
        return False


def underground(f):
    """Tunnel, covered, or below ground. For lines a negative layer alone usually
    just means passing under a bridge, so it only counts for areas and subways."""
    t = f["tags"]
    if t.get("tunnel", "no") != "no" or t.get("covered", "no") != "no":
        return True
    return lowered(t) and (f["kind"] == "area" or t.get("railway") == "subway")


def short_passages(tunnels, surface, max_len):
    """Underground sections (merged into chains) no longer than max_len whose both
    ends meet a surface line, so the line is not interrupted under a bridge."""
    if not tunnels or not surface:
        return []
    surf = unary_union(surface)
    shapely.prepare(surf)
    out = []
    for l in lines_of(linemerge([p for t in tunnels for p in lines_of(t)])):
        ends = [Point(l.coords[0]), Point(l.coords[-1])]
        if l.length <= max_len and all(surf.dwithin(p, 0.01) for p in ends):
            out.append(l)
    return out


def sea_area(coast, land, region):
    """The sea within region (in mm, y pointing down), from coastline lines and
    land polygons (islands mapped as closed coastline ways).

    The coastlines split the region into faces. A face lies on the sea side if its
    boundary runs along the coastlines in their drawing direction: in OSM the water
    is on the right, which after the y flip of the projection is the left, the same
    side as the interior of a counterclockwise ring. Faces without any coastline on
    their boundary are sea if they contain islands."""
    land = unary_union(land) if land else Polygon()
    lines = [p for l in coast for p in lines_of(l.intersection(region))]
    if not lines:
        return region.difference(land) if land.intersects(region) else Polygon()
    segs = [LineString(c) for l in lines for c in zip(l.coords[:-1], l.coords[1:])]
    seg_dir = np.array([np.subtract(g.coords[1], g.coords[0]) for g in segs])
    tree = STRtree(segs)
    sea = []
    for face in polygonize(unary_union([region.boundary, *lines])):
        face = orient(face, 1.0)
        vote = 0.0
        for ring in [face.exterior, *face.interiors]:
            c = np.asarray(ring.coords)
            d = c[1:] - c[:-1]
            mids = shapely.points((c[1:] + c[:-1]) / 2)
            i, j = tree.query(mids, predicate="dwithin", distance=1e-4)
            vote += float(np.sum(np.sign(np.einsum("ij,ij->i", d[i], seg_dir[j])) * np.hypot(*d[i].T)))
        if vote > 0 or (vote == 0 and face.intersects(land)):
            sea.append(face)
    return unary_union(sea).difference(land)


def classify(f):
    """OSM object -> style layer (or None)."""
    t = f["tags"]
    if f["kind"] == "way" and t.get("area") != "yes":
        hw, rw = t.get("highway", "").removesuffix("_link"), t.get("railway")
        if hw in MAJOR:
            return "major"
        if hw in MEDIUM:
            return "medium"
        if hw in MINOR:
            return "minor"
        if rw in RAIL and "service" not in t:
            return "rail"
        if hw in SERVICE and t.get("service") not in SKIP_SERVICE:
            return "service"
        if hw in PATHS and t.get(hw) not in SKIP_PATH:  # footway=sidewalk, path=crossing, ...
            return "paths"
    elif f["kind"] == "area":
        items = set(t.items())
        if items & WATER:
            return "water"
        if items & BEACH:
            return "beach"
        if items & GREEN:
            return "green"
        if t.get("building", "no") not in ("no", "roof"):
            return "buildings"
    return None


def spiral_ok(poly, spacing):
    """Ink/Stitch can only stitch a contour fill as a single spiral if the area has
    no holes and at least one turn fits inside."""
    inner, d = poly, 0.0
    while True:
        if not isinstance(inner, Polygon) or inner.interiors:
            return False
        d += spacing / 2
        inner = poly.buffer(-d)
        if inner.is_empty:
            return d > spacing


def fill_opacity(cfg):
    """Display opacity of a fill, hinting at its density."""
    if cfg["stitch"] == "contour":
        return 0.18
    return 1 if cfg["row_spacing"] <= 0.4 else 0.4


def line_width(cfg):
    """Visual width of a line on the fabric (for clearances and displacement)."""
    if cfg["stitch"] == "satin":
        return cfg["width"]
    if cfg["stitch"] == "track":
        return cfg["width"] + 0.3
    return 0.5 if cfg["repeats"] >= 3 else 0.3


def edge_margin(style):
    """How far stitches can reach beyond their centerline (satin half width plus
    pull compensation, fill underlay expansion), so the stitched result stays
    within the requested size."""
    L, pull = style["layers"], style["fabric"]["pull_compensation"]
    m = 0.3  # fill underlay expansion and rounding
    for name, cfg in L.items():
        if cfg["enabled"] and name in LINE_LAYERS + ("frame",):
            m = max(m, line_width(cfg) / 2 + (pull if cfg["stitch"] == "satin" else 0))
    return m


MIN_MAP_MM = 30  # the label panel must leave at least this much for the map


def has_label(style):
    lab = style["layers"]["label"]
    return lab["enabled"] and bool(lab["text"].strip())


def layout(w_mm, h_mm, style):
    """Map area and label panel as (x0, y0, x1, y1) in mm on the fabric; the panel
    is None without a label. The section width refers to the map area."""
    if not has_label(style):
        return (0, 0, w_mm, h_mm), None
    lab = style["layers"]["label"]
    p = lab["size"]
    if lab["position"] in ("left", "right"):
        if w_mm - p < MIN_MAP_MM:
            raise ValueError(f"The label panel ({p:g} mm) leaves less than {MIN_MAP_MM} mm for the map")
        return ((p, 0, w_mm, h_mm), (0, 0, p, h_mm)) if lab["position"] == "left" else \
            ((0, 0, w_mm - p, h_mm), (w_mm - p, 0, w_mm, h_mm))
    if h_mm - p < MIN_MAP_MM:
        raise ValueError(f"The label panel ({p:g} mm) leaves less than {MIN_MAP_MM} mm for the map")
    return ((0, p, w_mm, h_mm), (0, 0, w_mm, p)) if lab["position"] == "top" else \
        ((0, 0, w_mm, h_mm - p), (0, h_mm - p, w_mm, h_mm))


def map_size(w_mm, h_mm, style):
    """Width and height of the map area in mm (the embroidery size minus the label panel)."""
    x0, y0, x1, y1 = layout(w_mm, h_mm, style)[0]
    return x1 - x0, y1 - y0


def inset(rect, w_mm, h_mm, margin):
    """Rectangle moved inward by margin where it lies on the document edge."""
    x0, y0, x1, y1 = rect
    return box(max(x0, margin), max(y0, margin), min(x1, w_mm - margin), min(y1, h_mm - margin))


def label_panel(w_mm, h_mm, style, margin=None):
    """The label panel inside the frame margin, None without a label."""
    rect = layout(w_mm, h_mm, style)[1]
    return inset(rect, w_mm, h_mm, edge_margin(style) if margin is None else margin) if rect else None


def panel_border(panel, frame):
    """The panel outline without the edge it shares with the map frame: an open
    path from one frame corner around the panel to the other."""
    c = list(panel.exterior.coords)[:-1]
    shared = [frame.exterior.distance(Point(p)) < 1e-6 for p in c]
    for k in range(4):
        if shared[k] and shared[(k + 3) % 4] and not shared[(k + 1) % 4]:
            return LineString(c[k:] + c[:k])
    return LineString(c + c[:1])


def label_item(style, panel, quick=False):
    """The label text, scaled to fit the panel and centered in it. quick: only for previews."""
    lab = style["layers"]["label"]
    text = render_text(lab["text"], lab["font"], quick)
    x0, y0, x1, y1 = text["bbox"]
    px0, py0, px1, py1 = panel.bounds
    pad = max(3.0, 0.08 * min(px1 - px0, py1 - py0))
    k = min((px1 - px0 - 2 * pad) / (x1 - x0), (py1 - py0 - 2 * pad) / (y1 - y0), text["font"]["max_scale"])
    tx, ty = (px0 + px1) / 2 - k * (x0 + x1) / 2, (py0 + py1) / 2 - k * (y0 + y1) / 2
    svg = with_trim_after(colored(text["svg"], lab["color"]))
    transform = f'transform="translate({tx:.3f},{ty:.3f}) scale({k:.4f})"'
    return {"kind": "raw", "svg": f'<g inkscape:label="Label" {transform}>{svg}</g>',
            "preview": f'<g {transform}>{drawn(svg, lab["color"], k * PX)}</g>',
            "defs": text["defs"], "color": lab["color"], "layer": "label",
            "scale": k, "min_scale": text["font"]["min_scale"], "height": k * (y1 - y0)}


def generalize(data, width_m, w_mm, h_mm, style, margin=None, with_label=True):
    """The map in mm on the fabric before conversion to stitches: {"lines": {layer:
    centerlines}, "areas": {layer: polygons}, "frame", "panel_border", "label"}.
    margin: inset of the frame from the document edge in mm (default: edge_margin).
    w_mm x h_mm is the whole embroidery; with a label, the map takes the rest.
    with_label: False leaves out the text, but not the room for it."""
    s = {**style["generalization"], **ROUTING[style["routing"]["mode"]]}
    L = style["layers"]
    enabled = {name for name, cfg in L.items() if cfg["enabled"]}
    if margin is None:
        margin = edge_margin(style)
    map_rect = layout(w_mm, h_mm, style)[0]
    mx0, my0, mx1, my1 = map_rect
    highlight = {n.strip().casefold() for n in L["highlight"]["names"] if n.strip()} if "highlight" in enabled else set()

    lat, lon = data["center"]
    zone = int((lon + 180) // 6) + 1
    proj = Transformer.from_crs("EPSG:4326", f"+proj=utm +zone={zone} +ellps=GRS80 +units=m", always_xy=True)
    cx, cy = proj.transform(lon, lat)
    scale = (mx1 - mx0) / width_m  # mm per m

    def to_mm(xy):
        x, y = proj.transform(xy[:, 0], xy[:, 1])
        return np.column_stack([(x - cx) * scale + (mx0 + mx1) / 2, (my0 + my1) / 2 - (y - cy) * scale])

    # everything is clipped to the inset frame, so satins and fills ending at the
    # edge do not protrude beyond the requested size
    frame = inset(map_rect, w_mm, h_mm, margin)
    panel = label_panel(w_mm, h_mm, style, margin)
    groups = {name: [] for name in LINE_LAYERS + AREA_LAYERS}
    # lines passing underneath something: stitched, but they do not displace other lines
    tunnels, below = ({name: [] for name in LINE_LAYERS} for _ in range(2))
    coast, land = [], []
    for f in data["features"]:
        if f["tags"].get("natural") == COASTLINE[1]:
            if "water" in enabled:
                geom = shapely.transform(f["geom"] if "geom" in f else wkt.loads(f["wkt"]), to_mm)
                (land if f["kind"] == "area" else coast).append(geom)
            continue
        g = classify(f)
        if g == "buildings" and highlight and highlight & {f["tags"].get(k, "").strip().casefold()
                                                           for k in ("name", "short_name")}:
            g = "highlight"
        if g is None or g not in enabled:
            continue
        geom = f["geom"] if "geom" in f else wkt.loads(f["wkt"])
        geom = shapely.transform(geom, to_mm)
        if underground(f):
            if g in tunnels:
                tunnels[g].append(geom)
            continue
        groups[g].append(geom)
        if g in below and lowered(f["tags"]):
            below[g].append(geom)
    if groups["highlight"]:
        # footways and service roads inside highlighted buildings are mostly indoor
        # passages or walkways on the roof; they would cut up the highlighted area
        inner = unary_union(groups["highlight"]).buffer(-0.5)
        for name in ("service", "paths"):
            groups[name] = [c for g in groups[name] if not (c := g.difference(inner)).is_empty]
    if coast or land:
        groups["water"].append(sea_area(coast, land, box(*frame.buffer(1).bounds)))
    for name in tunnels:
        passages = short_passages(tunnels[name], groups[name], PASSAGE_M * scale)
        groups[name] += passages
        below[name] += passages
    for name in groups:
        # lines independent of the margin, which follows the line widths: keeps the cached centerlines valid
        clip = box(*map_rect).buffer(5) if name in LINE_LAYERS else frame
        groups[name] = [c for g in groups[name] if not (c := g.intersection(clip)).is_empty]

    # Lines in descending priority: merge, remove parallels to higher classes,
    # cut satin at crossing satin
    lines, covered, satin_cover, blocking, guides = {}, None, None, Polygon(), []
    green_cut = Polygon()  # lines that cut up parks (all but those stitched over_green)
    for name in LINE_LAYERS:
        cfg, w = L[name], line_width(L[name])
        # lines extending beyond the frame make the skeleton reach all the way to the edge
        ls = centerlines(groups[name], max(w * MERGE_FACTOR[name], MERGE_M[name] / width_m * w_mm) / 2, s)
        ls = [p for l in ls for p in lines_of(l.intersection(frame))]
        if cfg["stitch"] == "satin" and satin_cover is not None:
            ls = cut_lines(ls, satin_cover.buffer(-0.15), s)
            other = blocking.difference(satin_cover)
            ls = drop_parallel(ls, other.buffer(w) if not other.is_empty else None, s, guides)
        elif not blocking.is_empty:
            ls = drop_parallel(ls, blocking.buffer(w), s, guides)
        lines[name] = ls
        if ls:
            area = unary_union([l.buffer(w / 2) for l in ls])
            covered = area if covered is None else covered.union(area)
            if not cfg["over_green"]:
                green_cut = green_cut.union(area)
            if cfg["stitch"] == "satin":
                satin_cover = area if satin_cover is None else satin_cover.union(area)
            if below[name]:
                area = area.difference(unary_union(below[name]).buffer(w / 2 + 0.1))
            blocking = blocking.union(area)
            guides += ls

    # Areas: keep space free for lines so nothing is stitched on top of each other
    keepout = covered.buffer(s["road_clearance"]) if covered is not None else Polygon()
    green_keepout = green_cut.buffer(s["road_clearance"])
    areas = {}
    areas["water"] = clean_area(unary_union(groups["water"]).difference(keepout), s)
    a = s["building_merge"] / 2

    def blocks(geoms):
        return unary_union(geoms).buffer(a, join_style="mitre").buffer(-a, join_style="mitre")

    areas["highlight"] = clean_area(blocks(groups["highlight"]).difference(keepout)
                                    .difference(areas["water"].buffer(0.3)), s, s["min_building"])
    areas["buildings"] = clean_area(blocks(groups["buildings"]).difference(keepout)
                                    .difference(areas["water"].buffer(0.3))
                                    .difference(areas["highlight"].buffer(0.3)), s, s["min_building"])
    areas["beach"] = clean_area(unary_union(groups["beach"]).difference(keepout)
                                .difference(areas["water"].buffer(0.3))
                                .difference(areas["buildings"].buffer(0.3))
                                .difference(areas["highlight"].buffer(0.3)), s)
    areas["green"] = clean_area(unary_union(groups["green"]).difference(green_keepout)
                                .difference(areas["water"].buffer(0.5))
                                .difference(areas["beach"].buffer(0.3))
                                .difference(areas["buildings"].buffer(0.3))
                                .difference(areas["highlight"].buffer(0.3)), s)

    border = panel_border(panel, frame) if panel is not None and "frame" in enabled else None
    label = label_item(style, panel) if panel is not None and with_label else None

    return {"lines": {name: lines[name] for name in LINE_LAYERS if name in enabled},
            "areas": {name: polys_of(areas[name]) for name in AREA_LAYERS if name in enabled},
            "frame": frame if "frame" in enabled else None, "panel_border": border, "label": label}


def build(data, width_m, w_mm, h_mm, style, margin=None):
    """Stitch objects in stitching order, statistics and the generalized map (see
    generalize, also for the parameters)."""
    s = {**style["generalization"], **ROUTING[style["routing"]["mode"]]}
    L = style["layers"]
    enabled = {name for name, cfg in L.items() if cfg["enabled"]}
    plain = generalize(data, width_m, w_mm, h_mm, style, margin)
    lines = {name: plain["lines"].get(name, []) for name in LINE_LAYERS}
    frame, border, label = plain["frame"], plain["panel_border"], plain["label"]

    # Create objects; coordinates rounded so they lie exactly on network nodes
    net_lines = []

    def add_lines(geoms, kind, cfg, **kw):
        out = []
        covers = kind == "satin" or cfg.get("repeats", 1) >= 3
        for l in geoms:
            l = LineString([key(c) for c in l.coords])
            owner = (kind, len(net_lines), cfg["color"], covers)
            net_lines.append((l, owner))
            out.append(line_item(l, kind, owner=owner, color=cfg["color"], **kw))
        return out

    def run_kw(cfg):
        return {"bean": (cfg["repeats"] - 1) // 2, "stitch_length": cfg["stitch_length"],
                "display_width": 0.5 if cfg["repeats"] >= 3 else 0.25}

    fills, runs, satins = [], [], {}
    for name in AREA_LAYERS:
        cfg = L[name]
        if name not in enabled:
            continue
        polys = plain["areas"][name]
        if cfg["stitch"] == "outline":
            rings = [r for p in polys for r in [p.exterior, *p.interiors]]
            runs += add_lines(rings, "run", cfg, ring=True, layer=name, **run_kw(cfg))
        else:
            contour = cfg["stitch"] == "contour"
            fills += [poly_item(p, "fill", layer=name, color=cfg["color"], opacity=fill_opacity(cfg),
                                method="contour_fill" if contour else "tatami_fill",
                                angle=cfg["angle"], row_spacing=cfg["row_spacing"],
                                stitch_length=cfg["stitch_length"], underlay=cfg["underlay"],
                                strategy=1 if contour and spiral_ok(p, cfg["row_spacing"]) else None)
                      for p in polys]
    park = unary_union(plain["areas"].get("green", [])).buffer(0.3)
    shapely.prepare(park)
    for name in LINE_LAYERS:
        cfg = L[name]
        if cfg["stitch"] == "satin":
            satins[name] = add_lines([p for l in lines[name] for p in split_sharp(l)], "satin", cfg, layer=name,
                                     width=cfg["width"], density=cfg["density"],
                                     pull_compensation=style["fabric"]["pull_compensation"])
        elif cfg["stitch"] == "track":
            # closed path: the router may enter it anywhere, like a building outline
            walks = [LineString(track_walk(l, cfg["width"], cfg["tie_spacing"])) for l in lines[name]]
            runs += add_lines(walks, "run", cfg, ring=True, layer=name, **run_kw(cfg))
        elif cfg["over_green"] and cfg["repeats"] < 3 and lines[name]:
            # pieces running mostly over a park get 3 repeats, a single running stitch
            # would sink into the fill
            mostly = [l.intersection(park).length > 0.5 * l.length for l in lines[name]]
            on = [l for l, m in zip(lines[name], mostly) if m]
            off = [l for l, m in zip(lines[name], mostly) if not m]
            runs += add_lines(off, "run", cfg, layer=name, **run_kw(cfg))
            thick = {**cfg, "repeats": 3}
            runs += add_lines(on, "run", thick, layer=name, **run_kw(thick))
        else:
            runs += add_lines(lines[name], "run", cfg, layer=name, **run_kw(cfg))
    frame_items = []
    if "frame" in enabled:
        # frame as a ring in the network: roads end on it, it serves as a loop path without trims
        frame_items = add_lines([frame.exterior], "run", L["frame"], ring=True, layer="frame", **run_kw(L["frame"]))
        if border is not None:  # starts and ends on frame corners, so it is part of the network
            frame_items += add_lines([border], "run", L["frame"], layer="frame", **run_kw(L["frame"]))
    net = Network(net_lines, s)

    # Stitch order: areas -> running stitch -> satin (low before high priority) ->
    # label -> frame, so nothing is stitched over the frame; grouped by color within a
    # stage; a color used for areas and lines goes last among the areas and first
    # among the lines
    satin_stages = [(name, satins[name]) for name in reversed(LINE_LAYERS) if satins.get(name)]
    first_satin = L[satin_stages[0][0]]["color"] if satin_stages else None
    fill_set, run_set = {it["color"] for it in fills}, {it["color"] for it in runs}
    shared = sorted(fill_set & run_set - {first_satin}) or sorted(fill_set & run_set)
    run_colors = order_colors(run_set, prev=shared[0] if shared else None, nxt=first_satin)
    fill_colors = order_colors(fill_set, nxt=run_colors[0] if run_colors else first_satin)

    layers, trims, pos, sewn = [], 0, (0.0, 0.0), set()
    for color in fill_colors:
        ordered, pos = order_paths([it for it in fills if it["color"] == color], pos)
        for it in ordered:
            it["trim_after"] = True
        layers.append((f"Areas {color}", ordered))
        trims += len(ordered)
    for color in run_colors:
        ordered, pos, t = net.route([it for it in runs if it["color"] == color], pos, sewn, s, color)
        layers.append((f"Lines {color}", ordered))
        trims += t
    for name, items in satin_stages:
        ordered, pos, t = net.route(items, pos, sewn, s, L[name]["color"])
        layers.append((f"{L[name]['label']} (Satin)", ordered))
        trims += t
    extras = []
    if label is not None:
        extras.append((L["label"]["label"], [label]))
        trims += 1  # with_trim_after
    for title, items in extras:
        # after the last stage of the same thread color (no extra color change), else at
        # the end; in the frame color right before the frame
        same = [i for i, (_, its) in enumerate(layers) if its and its[-1]["color"] == items[0]["color"]]
        at = len(layers) if not same or (frame_items and items[0]["color"] == L["frame"]["color"]) else same[-1] + 1
        prev = layers[at - 1][1][-1] if at else None
        if prev is not None and prev["color"] == items[0]["color"] and not prev.get("trim_after"):
            prev["trim_after"] = True
            trims += 1
        layers.insert(at, (title, items))
    if frame_items:
        # the frame starts where the stage before it ends; after a label
        # (which ends with a trim) anywhere
        prev = layers[-1][1][-1] if layers else None
        if prev is not None and prev["color"] == L["frame"]["color"] and prev.get("layer") == "label":
            pos = frame.exterior.coords[0]
        frame_stage, pos, t = net.route(frame_items, pos, sewn, s, L["frame"]["color"])
        layers.append((L["frame"]["label"], frame_stage))
        trims += t

    all_items = [it for _, items in layers for it in items]
    stats = {L[name]["label"]: n for name in L
             if (n := sum(1 for it in all_items if it.get("layer") == name))}
    stats["Travel paths"] = sum(1 for it in all_items if it.get("travel"))
    stats["Trims"] = trims
    stats["Colors"] = len({it["color"] for it in all_items})
    return layers, stats, plain


def strip_spirals(layers):
    """Reset contour fills to the default method; True if there were any."""
    found = False
    for _, items in layers:
        for it in items:
            if it.get("strategy") is not None:
                it["strategy"], found = None, True
    return found


def inkstitch_version():
    """Version of the installed Ink/Stitch, e.g. 'v3.3.0 (linux-x86_64) 2026-07-31 09:01'."""
    try:
        return (INKSTITCH.parent.parent / "VERSION").read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def inkstitch_cmd(svg, extension, **params):
    return [str(INKSTITCH), f"--extension={extension}"] + [f"--{k}={v}" for k, v in params.items()] + [str(svg)]


def run_inkstitch(svg, extension, out, **params):
    with open(out, "wb") as f:
        r = subprocess.run(inkstitch_cmd(svg, extension, **params), stdout=f, stderr=subprocess.PIPE)
    if r.returncode or r.stderr.strip():
        print(r.stderr.decode(errors="replace")[-2000:], file=sys.stderr)
    return r.returncode == 0 and b"Traceback" not in r.stderr


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("extract", help="JSON from extract.py")
    ap.add_argument("-o", "--output", default="map", help="output base name")
    ap.add_argument("--width-m", type=float, default=1600, help="real-world width of the map in meters")
    ap.add_argument("--size", default="100x100", help="embroidery size in mm, WxH")
    ap.add_argument("--style", default="toner-water", help="preset from styles/ or path to a JSON file")
    ap.add_argument("--set", action="append", default=[], metavar="PATH=VALUE",
                    help="override a style value, e.g. layers.water.color=#ff0000 or routing.mode=balanced")
    ap.add_argument("--format", default="pes", help="embroidery format (pes, dst, jef, ...)")
    ap.add_argument("--no-inkstitch", action="store_true", help="only write the SVG")
    args = ap.parse_args()

    overrides = {}
    for item in args.set:
        path, _, value = item.partition("=")
        set_path(overrides, path, value)
    style = load_style(args.style, overrides)
    w_mm, h_mm = (float(v) for v in args.size.lower().split("x"))
    data = json.load(open(args.extract))
    layers, stats, plain = build(data, args.width_m, w_mm, h_mm, style)
    meta = {"title": f"osm2stitch {args.extract}", "source": OSM_SOURCE, "rights": OSM_RIGHTS,
            "description": f"Style: {style['name']}\nInk/Stitch: {inkstitch_version()}"}
    svg = Path(args.output + ".svg")
    svg.parent.mkdir(parents=True, exist_ok=True)
    write_svg(svg, layers, w_mm, h_mm, meta, style["fabric"]["color"])
    write_plain_svg(Path(args.output + "_plain.svg"), plain, style, w_mm, h_mm, meta)
    print(f"{svg}: " + ", ".join(f"{k} {v}" for k, v in stats.items()))

    if not args.no_inkstitch:
        emb = Path(f"{args.output}.{args.format}")
        if not run_inkstitch(svg, "output", emb, format=args.format) and strip_spirals(layers):
            print("Ink/Stitch failed, retrying without spirals", file=sys.stderr)
            write_svg(svg, layers, w_mm, h_mm, meta, style["fabric"]["color"])
            run_inkstitch(svg, "output", emb, format=args.format)
        if emb.stat().st_size:
            print(f"wrote {emb}")
        png = Path(args.output + "_preview.png")
        if run_inkstitch(svg, "png_realistic", png, dpi=300):
            print(f"wrote {png}")


if __name__ == "__main__":
    main()
