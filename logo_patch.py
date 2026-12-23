"""Multi-coloured OSM logo (data/Openstreetmap_logo.svg) as a patch with a satin border to cut out.

    uv run logo_patch.py                     # 100 mm, PES + previews -> out/logo_patch/
    uv run logo_patch.py --size 80 --format dst -o out/logo80

The drawing is translated, not traced: gradients, transparency, glare and drop
shadows are left out. Instead every facet of the folded map gets its own stitch
angle (lit and shaded facets alternate, so the thread catches the light like folded
paper), upper areas are cut out of lower ones with a small overlap instead of being
stitched on top, lens ring, handle fittings and digits are satin columns, and a
satin border runs around the whole outline. Threads are from the Madeira Polyneon 40
box with 18 colours.
"""
import argparse
import math
import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

import numpy as np
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

import svgflat
from app import FORMATS, embroidery_stats
from osm2stitch import (fmt, inkstitch_version, lines_of, path_d_poly, polys_of, run_inkstitch, satin_rails,
                        split_sharp, write_svg)

ROOT = Path(__file__).parent
SRC = ROOT / "data/Openstreetmap_logo.svg"

# Madeira Polyneon 40 (colours as in Ink/Stitch's palette)
THREADS = {
    "map": ("1748", "Spruce", "#a9dd76"),
    "forest": ("1988", "Kelly", "#008c43"),
    "water": ("1675", "Caribbean Blue", "#7aaed5"),
    "contour": ("1988", "Kelly", "#008c43"),              # softer than Fleece Green on the light map
    "contour_dark": ("1851", "Fleece Green", "#005e38"),  # with Kelly forests
    "path": ("1838", "Foxy Red", "#b42232"),
    "digits": ("1801", "White", "#f4f4f4"),
    "black": ("1800", "Black", "#2f3032"),
    "gold": ("1670", "Old Gold", "#d5a768"),
    "silver": ("1918", "Limestone", "#8a8b8e"),
}
FABRIC = "#1a1a1a"

# Parts of the source drawing by paint (gradient ids of data/Openstreetmap_logo.svg)
LIT = {f"url(#{c})" for c in "mnopqrst"}        # light facets of the folded map
SHADED = {f"url(#{c})" for c in "uvwxyzAB"}     # dark facets
COLLAR, NECK, BODY = "url(#R)", "url(#S)", "url(#U)"
FERRULE, CAP = "url(#T)", "url(#J)"             # gold fittings of the handle
DIGITS, GLARE = "url(#Y)", "url(#Z)"
ROWS = ("01011001", "00110101", "10010011")     # the binary text in the lens

# Stitching (mm)
ANGLE_LIT, ANGLE_SHADED = 20, 110   # perpendicular, both off the diagonals: differ under light from above
ROW_SPACING = 0.3                   # light thread on black fabric needs dense fills
OVERLAP = 0.3                       # lower areas reach this far under upper ones
PULL = 0.2
MIN_FEATURE = 0.7                   # thinner bits of an area go to the area below
MIN_PIECE = 4.0                     # mm², smaller facet pieces join a neighbour
RING = 1.5                          # black lens ring
BEVEL = 0.8                         # grey inner edge of the ring
BORDER = 3.2                        # satin border width
BORDER_IN = 0.8                     # how far the border reaches over the design
CLOSE, ROUND = 3.0, 1.5             # outline smoothing: concave and convex radius
DIGIT_SHIFT = (1.1, 1.4)            # the binary text moves this far towards the lens centre, so
                                    # four digits fit in the top row


# ---------------------------------------------------------------- Source

def source_shapes(src):
    """Shapes of the logo with text converted to paths (Inkscape), split into the map
    outside the lens and the magnified map inside it."""
    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / "logo.svg"
        subprocess.run(["inkscape", str(src), "--export-text-to-path", "--export-plain-svg",
                        f"--export-filename={plain}"], check=True, capture_output=True)
        shapes, _ = svgflat.load(plain)
    canvas = Polygon([(0, 0), (256, 0), (256, 256), (0, 256)])
    parts = {"outer": {}, "lens": {}}
    other = {}
    lens = False
    for s in shapes:
        geom = s.area if not s.area.is_empty else s.lines
        if geom.is_empty or "filter" in s.attrs or not geom.intersects(canvas):
            continue  # blurred shadows, pieces parked off the page
        if s.fill == "#ceeeab" and s.opacity == 1 and "base" in parts["outer"]:
            lens = True
        side = parts["lens" if lens else "outer"]
        key = None
        if s.fill == "#ceeeab" and s.opacity == 1:
            key = "base"
        elif s.fill == "#a6dd8b":
            key = "forest"
        elif s.fill == "#aac3e7":
            key = "water"
        elif s.stroke == "#6d7f42":
            key = "contour"
        elif s.stroke == "#d38484":
            key = "path"
        elif s.fill in LIT:
            key = "lit"
        elif s.fill in SHADED:
            key = "shaded"
        if key:
            side.setdefault(key, []).append(s.lines if key in ("contour", "path") else s.area)
            continue
        if s.fill == "#2d3335" and s.opacity == 1:
            other["ring"] = s.area
        elif s.fill == "#d0e9f2" and s.area.area > 10000:
            other["glass"] = s.area
        elif s.fill in (COLLAR, NECK, BODY, FERRULE, CAP, GLARE):
            other[s.fill] = s.area
        elif s.fill == DIGITS:
            other.setdefault("digits", []).append(s.area)
    return parts, other


# ---------------------------------------------------------------- Geometry helpers

def clean(geom, feature=MIN_FEATURE, min_area=1.0):
    """Drop parts thinner than feature and smaller than min_area (mm²)."""
    a = feature / 2
    geom = geom.buffer(-a, join_style="mitre").buffer(a, join_style="mitre")
    return unary_union([p for p in polys_of(geom) if p.area >= min_area])


def circle(c, r, n=None, start=0.0):
    n = n or max(64, int(2 * math.pi * r / 0.4))
    t = start + np.linspace(0, 2 * math.pi, n + 1)
    return np.column_stack([c[0] + r * np.cos(t), c[1] + r * np.sin(t)])


def ring_rails(c, r_out, r_in, start=0.0):
    """Closed satin ring: two concentric rails with matching nodes."""
    n = max(64, int(2 * math.pi * r_out / 0.4))
    return circle(c, r_out, n, start), circle(c, r_in, n, start)


def tapered_rails(pts, width, ends=0.15):
    """Satin whose width swells from the ends to the middle."""
    pts = np.asarray(pts, dtype=float)
    seg = np.diff(pts, axis=0)
    cum = np.concatenate([[0], np.cumsum(np.hypot(seg[:, 0], seg[:, 1]))])
    t = cum / cum[-1]
    w = ends + (width - ends) * np.sin(np.pi * t) ** 0.6
    tang = np.gradient(pts, axis=0)
    tang /= np.hypot(tang[:, 0], tang[:, 1])[:, None]
    nrm = np.column_stack([-tang[:, 1], tang[:, 0]])
    return pts + nrm * w[:, None] / 2, pts - nrm * w[:, None] / 2


def resample_ring(ring, step):
    line = LineString(ring.coords)
    n = max(16, int(line.length / step))
    return [line.interpolate(line.length * k / n).coords[0] for k in range(n + 1)]


def facet_pieces(area, facets):
    """Split an area along the fold facets: (polygon, angle). Pieces too small to
    stitch on their own join the neighbour they share the longest edge with."""
    pieces = []
    for poly, angle in facets:
        for p in polys_of(area.intersection(poly)):
            pieces.append([p, angle])
    pieces = [[p.buffer(0), a] for p, a in pieces if not p.is_empty]
    changed = True
    while changed:
        changed = False
        pieces.sort(key=lambda pa: pa[0].area)
        for i, (p, a) in enumerate(pieces):
            if p.area >= MIN_PIECE and p.buffer(-MIN_FEATURE / 2).area > 0:
                continue
            best, shared = None, 0.0
            for j, (q, _) in enumerate(pieces):
                if j != i:
                    s = p.boundary.intersection(q.buffer(0.05)).length
                    if s > shared:
                        best, shared = j, s
            if best is not None:
                pieces[best][0] = unary_union([pieces[best][0], p.buffer(0.02)]).buffer(-0.02)
            del pieces[i]
            changed = True
            break
    out = []
    for p, a in pieces:
        out += [(q, a) for q in polys_of(p) if q.area >= 0.5]
    return out


# ---------------------------------------------------------------- Digits

def zero_rails(glyph, n=56):
    """Satin ring for a slashed zero: outer contour and the counter without the slash,
    matched by rays from the centre. The seam is at the bottom."""
    c = glyph.centroid
    outer = Polygon(glyph.exterior)
    inner = unary_union([Polygon(h) for h in glyph.interiors]).convex_hull
    r1, r2 = [], []
    far = 50
    for k in range(n + 1):
        t = math.pi / 2 + 2 * math.pi * k / n  # start at the bottom (y down)
        ray = LineString([(c.x, c.y), (c.x + far * math.cos(t), c.y + far * math.sin(t))])
        for poly, rail in ((outer, r1), (inner, r2)):
            hit = ray.intersection(poly.exterior)
            pts = [hit] if hit.geom_type == "Point" else list(getattr(hit, "geoms", []))
            p = max(pts, key=lambda q: q.distance(c))
            rail.append((p.x, p.y))
    return r1, r2


def one_satins(x0, base, to_world):
    """The 1 of the bold monospace font (cell from x0, baseline base, font units):
    flag, stem and foot, in that order so each starts where the last ended."""
    flag = [(x0 + 1.97, base - 10.76), (x0 + 6.0, base - 12.95)]
    stem = [(x0 + 6.4, base - 14.14), (x0 + 6.4, base - 1.2)]
    foot = [(x0 + 2.24, base - 1.0), (x0 + 10.47, base - 1.0)]
    return [(to_world(flag), 2.6), (to_world(stem), 2.85), (to_world(foot), 2.0)]


# ---------------------------------------------------------------- SVG elements

def el(attrs):
    return "<path " + " ".join(f"{k}={quoteattr(str(v))}" for k, v in attrs.items()) + " />"


def fill_el(poly, color, angle, trim=False):
    a = {"d": path_d_poly(poly), "style": f"fill:{color};fill-rule:evenodd;stroke:none",
         "inkstitch:fill_method": "tatami_fill", "inkstitch:angle": angle,
         "inkstitch:row_spacing_mm": ROW_SPACING, "inkstitch:max_stitch_length_mm": 3.0,
         "inkstitch:staggers": 4, "inkstitch:fill_underlay": "True",
         "inkstitch:fill_underlay_angle": (angle + 90) % 180, "inkstitch:fill_underlay_row_spacing_mm": 1.4,
         "inkstitch:fill_underlay_max_stitch_length_mm": 3.0, "inkstitch:fill_underlay_inset_mm": 0.3,
         "inkstitch:expand_mm": 0, "inkstitch:pull_compensation_mm": PULL, "inkstitch:underpath": "True"}
    if trim:
        a["inkstitch:trim_after"] = "True"
    return el(a)


def satin_el(r1, r2, color, density=0.38, pull=0.15, underlay="center", trim=False):
    a = {"d": f"M {fmt(r1)} M {fmt(r2)}", "style": f"fill:none;stroke:{color};stroke-width:0.1",
         "inkstitch:satin_column": "True", "inkstitch:zigzag_spacing_mm": density,
         "inkstitch:pull_compensation_mm": pull,
         "inkstitch:center_walk_underlay": "True" if underlay in ("center", "full") else "False",
         "inkstitch:contour_underlay": "True" if underlay in ("contour", "full") else "False",
         "inkstitch:zigzag_underlay": "True" if underlay == "full" else "False"}
    if underlay == "full":
        a["inkstitch:zigzag_underlay_spacing_mm"] = 2.5
        a["inkstitch:contour_underlay_inset_mm"] = 0.4
    if trim:
        a["inkstitch:trim_after"] = "True"
    return el(a)


def run_el(coords, color, length=2.0, bean=1, trim=False):
    a = {"d": f"M {fmt(coords)}",
         "style": f"fill:none;stroke:{color};stroke-width:0.4;stroke-linecap:round;stroke-linejoin:round",
         "inkstitch:running_stitch_length_mm": length, "inkstitch:bean_stitch_repeats": bean}
    if trim:
        a["inkstitch:trim_after"] = "True"
    return el(a)


# ---------------------------------------------------------------- Ordering

def order(items, pos):
    """Greedy nearest-neighbour order. items: dicts with 'geom' (for distances) and
    optionally 'ends' (start, end) of a reversible line. Sets 'trim' where the next
    item starts more than 1.5 mm away."""
    rest, out = list(items), []
    cur = Point(pos) if not hasattr(pos, "geom_type") else pos
    while rest:
        def cost(it):
            if it.get("ends"):
                return min(cur.distance(Point(e)) for e in it["ends"])
            return cur.distance(it["geom"])
        it = min(rest, key=cost)
        rest.remove(it)
        if it.get("ends"):
            s, e = it["ends"]
            if cur.distance(Point(e)) < cur.distance(Point(s)):
                it["reverse"] = True
                s, e = e, s
            gap, cur_next = cur.distance(Point(s)), Point(e)
        else:
            gap, cur_next = cur.distance(it["geom"]), it["geom"]
        if out:
            out[-1]["trim"] = gap > 1.5
        out.append(it)
        cur = cur_next
    if out:
        out[-1]["trim"] = True
    return out, cur


# ---------------------------------------------------------------- Design

def build(size_mm):
    parts, other = source_shapes(SRC)
    outer, lens = parts["outer"], parts["lens"]

    # Lens and handle axis, in source units
    ring_src = other["ring"]
    c_src = Polygon(ring_src.exterior).centroid
    r_out_src = math.sqrt(Polygon(ring_src.exterior).area / math.pi)
    body = other[BODY]
    ferrule = other[FERRULE].difference(body)
    cap = other[CAP].difference(body)
    neck = other[NECK].difference(body).difference(other[FERRULE])
    collar = other[COLLAR]

    # Outline of the whole logo, scale so that it fits size_mm with the border
    solid_src = unary_union([outer["base"][0], Polygon(ring_src.exterior), collar, neck, body, ferrule, cap])
    minx, miny, maxx, maxy = solid_src.bounds
    margin = BORDER - BORDER_IN + 0.4
    s = (size_mm - 2 * margin) / max(maxx - minx, maxy - miny)
    w_mm = round((maxx - minx) * s + 2 * margin, 2)
    h_mm = round((maxy - miny) * s + 2 * margin, 2)
    ox, oy = margin - minx * s, margin - miny * s
    T = lambda g: affinity.affine_transform(g, [s, 0, 0, s, ox, oy])
    P = lambda xy: (xy[0] * s + ox, xy[1] * s + oy)
    c = P((c_src.x, c_src.y))
    r_out = r_out_src * s
    axis = np.array([-1, 1]) / math.sqrt(2)          # from the lens down to the handle end
    across = np.array([1, 1]) / math.sqrt(2)
    angle_axis = 45                                   # Ink/Stitch angles count counter-clockwise on screen

    # ---- Top-down: what is stitched later covers what is below
    covers = []      # stitched areas, top first

    # border
    silhouette = T(solid_src).buffer(CLOSE).buffer(-CLOSE).buffer(-ROUND).buffer(ROUND)
    centre = silhouette.buffer(BORDER / 2 - BORDER_IN)
    cl = resample_ring(centre.exterior, 0.35)
    b1, b2 = satin_rails(LineString(cl), BORDER)
    covers.append(silhouette.symmetric_difference(silhouette.buffer(-BORDER_IN)))

    # collar: a black bar across the ring where the handle is fixed
    t_col = np.array([(np.array(p) - [c_src.x, c_src.y]) @ axis for p in collar.exterior.coords])
    u_col = np.array([(np.array(p) - [c_src.x, c_src.y]) @ across for p in collar.exterior.coords])
    col_mid = (t_col.min() + t_col.max()) / 2 * s
    col_w = (t_col.max() - t_col.min()) * s
    col_half = (u_col.max() - u_col.min()) / 2 * s
    cc = np.array(c) + axis * col_mid
    collar_line = [tuple(cc - across * col_half), tuple(cc + across * col_half)]
    collar_area = LineString(collar_line).buffer(col_w / 2, cap_style="flat")
    covers.append(collar_area)

    # bevel and ring
    r_ring_in = r_out - RING
    r_bevel_in = r_ring_in - BEVEL + 0.2
    covers.append(Point(c).buffer(r_out, 128).difference(Point(c).buffer(r_bevel_in, 128)))

    # handle: highlight (on top of the body), gold fittings, black body and neck
    def band(poly):
        """Gold fitting as a satin across the handle: centreline across, width along the axis."""
        g = T(poly)
        pts = np.array(g.exterior.coords)
        t = (pts - c) @ axis
        u = (pts - c) @ across
        mid, half_w = (t.min() + t.max()) / 2, (u.max() - u.min()) / 2
        width = max(t.max() - t.min(), 1.8)
        um = (u.max() + u.min()) / 2
        line = [tuple(np.array(c) + axis * mid + across * (um - half_w)),
                tuple(np.array(c) + axis * mid + across * (um + half_w))]
        return line, width, LineString(line).buffer(width / 2, cap_style="flat")

    gold = [band(ferrule), band(cap)]
    covers += [g[2] for g in gold]
    body_mm, neck_mm = T(body), T(neck)
    bu = (np.array(body_mm.exterior.coords) - c) @ across
    hl_u = (bu.min() + bu.max()) / 2 - 0.22 * (bu.max() - bu.min())
    t_start = ((np.array(gold[0][2].exterior.coords) - c) @ axis).max() + 1.8
    t_end = ((np.array(gold[1][2].exterior.coords) - c) @ axis).min() - 2.5
    hl_pts = [tuple(np.array(c) + axis * t + across * hl_u) for t in np.linspace(t_start, t_end, 40)]
    handle_black = [(body_mm.difference(unary_union([g[2] for g in gold]).buffer(-OVERLAP)), angle_axis),
                    (neck_mm.difference(collar_area.buffer(-OVERLAP))
                     .difference(unary_union([g[2] for g in gold]).buffer(-OVERLAP)), angle_axis)]
    handle_black = [(clean(p), a) for p, a in handle_black]
    covers += [p for p, _ in handle_black]
    above_map = unary_union(covers)

    # ---- Map: outside the lens and the magnified one inside
    lens_disk = Point(c).buffer(r_bevel_in + OVERLAP, 256)
    facets_out = [(T(p), ANGLE_LIT) for p in outer["lit"]] + [(T(p), ANGLE_SHADED) for p in outer["shaded"]]
    facets_in = [(T(p), ANGLE_LIT) for p in lens["lit"]] + [(T(p), ANGLE_SHADED) for p in lens["shaded"]]
    facets_in = [(p, a) for p, a in facets_in if not p.is_empty]

    fills = {"map": [], "forest": [], "water": []}
    lines = {"contour": [], "path": []}
    for side, region, facets, mag in (("outer", T(outer["base"][0]).difference(Point(c).buffer(r_bevel_in, 256)),
                                       facets_out, 1.0),
                                      ("lens", lens_disk, facets_in, 1.25)):
        src = parts[side]
        top = above_map
        if side == "outer":
            top = unary_union([above_map, Point(c).buffer(r_bevel_in, 256)])
        region = region.intersection(T(outer["base"][0]) if side == "outer" else lens_disk)
        water = clean(T(unary_union(src["water"])).intersection(region).difference(top.buffer(-OVERLAP)))
        forest = clean(T(unary_union(src["forest"])).intersection(region)
                       .difference(unary_union([top, water]).buffer(-OVERLAP)))
        base = clean(region.difference(unary_union([top, water, forest]).buffer(-OVERLAP)), min_area=0.5)
        # bits of the area no facet covers (the lens facets end at the glass) join the nearest facet
        for q in polys_of(region.buffer(0.5).difference(unary_union([p for p, _ in facets]))):
            k = min(range(len(facets)), key=lambda i: facets[i][0].distance(q.centroid))
            facets[k] = (unary_union([facets[k][0], q]), facets[k][1])
        for key, geom in (("map", base), ("forest", forest), ("water", water)):
            fills[key] += facet_pieces(geom, facets)
        visible = region.difference(top)
        for key in ("contour", "path"):
            for g in src.get(key, []):
                for l in lines_of(T(g).intersection(visible)):
                    l = l.simplify(0.05)
                    if l.length >= 2.0:
                        lines[key].append((l, mag))

    # ---- Digits: whole glyphs inside the glass, where the original text is bright
    glyphs = []
    r_digits = r_bevel_in - 0.9
    for row, geom in enumerate(other["digits"]):
        comps = sorted(polys_of(geom), key=lambda p: p.centroid.x)
        for k, (g, ch) in enumerate(zip(comps, ROWS[row])):
            gm = affinity.translate(T(g), *DIGIT_SHIFT)
            if not Point(c).buffer(r_digits).contains(gm):
                continue
            # brightness of the original's radial gradient at the glyph (text coordinates)
            rot = math.radians(8.9)
            x, y = g.centroid.x, g.centroid.y
            tx, ty = x * math.cos(rot) - y * math.sin(rot), x * math.sin(rot) + y * math.cos(rot)
            q = math.hypot((tx - 147.18) / 46.58, (ty - 85.44) / 32.24)
            if q > 0.87:
                continue
            glyphs.append((row, k, ch, g, gm))
    rot = math.radians(-8.9)

    def to_world(pts):
        return [tuple(np.add(P((x * math.cos(rot) - y * math.sin(rot), x * math.sin(rot) + y * math.cos(rot))),
                             DIGIT_SHIFT)) for x, y in pts]

    digit_items = []
    for row, k, ch, g, gm in glyphs:
        if ch == "0":
            r1, r2 = zero_rails(gm)
            sat = [(r1, r2)]
        else:
            x0 = 99.41 + 11.88 * k
            base = (67.898, 92.648, 117.398)[row]
            sat = [satin_rails(LineString(l), w * s) for l, w in one_satins(x0, base, to_world)]
        digit_items.append({"geom": gm, "satins": sat})

    # lines end at the digits instead of running under their satin
    under_digits = unary_union([it["geom"] for it in digit_items]).buffer(0.35)
    for key in lines:
        lines[key] = [(part, mag) for l, mag in lines[key]
                      for part in lines_of(l.difference(under_digits)) if part.length >= 1.5]

    # glare on the glass: a thin white crescent along the lower right of the ring
    gl = other[GLARE].centroid
    gl_ang = math.atan2(gl.y - c_src.y, gl.x - c_src.x)
    arc = [(c[0] + (r_bevel_in - 2.2) * math.cos(t), c[1] + (r_bevel_in - 2.2) * math.sin(t))
           for t in np.linspace(gl_ang - 0.42, gl_ang + 0.42, 40)]

    return {
        "size": (w_mm, h_mm), "scale": s, "center": c, "r_out": r_out, "r_ring_in": r_ring_in,
        "r_bevel_in": r_bevel_in, "fills": fills, "lines": lines, "digits": digit_items,
        "glare": arc, "handle_black": handle_black, "gold": gold, "highlight": hl_pts,
        "collar": (collar_line, col_w), "border": (b1, b2), "silhouette": silhouette,
    }


def stages(d, glare=True, highlight=True, forest="kelly"):
    """Colour stages in stitching order: (key, label, [svg elements])."""
    out = []
    pos = Point(0, 0)

    def fill_stage(keys, thread, label, turn=None):
        nonlocal pos
        items = [{"geom": p, "angle": (a + turn.get(key, 0)) % 180 if turn else a}
                 for key in keys for p, a in d["fills"][key]]
        items, pos = order(items, pos)
        out.append((thread, label, [fill_el(it["geom"], THREADS[thread][2], it["angle"], it["trim"])
                                    for it in items]))

    if forest == "tone":  # forest in the map's thread, set apart only by its stitch angle
        fill_stage(["map", "forest"], "map", "Map and forest", turn={"forest": 45})
    else:
        fill_stage(["map"], "map", "Map")
        fill_stage(["forest"], "forest", "Forest")
    fill_stage(["water"], "water", "Water")

    items = [{"geom": l, "ends": (l.coords[0], l.coords[-1])} for l, _ in d["lines"]["contour"]]
    items, pos = order(items, pos)
    thread = "contour" if forest == "tone" else "contour_dark"
    out.append((thread, "Contour lines",
                [run_el(list(it["geom"].coords)[::-1 if it.get("reverse") else 1], THREADS[thread][2],
                        trim=it["trim"]) for it in items]))

    items = []
    for l, mag in d["lines"]["path"]:
        for p in split_sharp(l, 55):
            if p.length > 0.3:
                items.append({"geom": p, "ends": (p.coords[0], p.coords[-1]), "w": 0.9 * mag})
    items, pos = order(items, pos)
    els = []
    for it in items:
        pts = list(it["geom"].coords)[::-1 if it.get("reverse") else 1]
        r1, r2 = satin_rails(LineString(pts), it["w"])
        els.append(satin_el(r1, r2, THREADS["path"][2], density=0.35, trim=it["trim"]))
    out.append(("path", "Path", els))

    items, pos = order([dict(it) for it in d["digits"]], pos)
    els = []
    for it in items:
        for n, (r1, r2) in enumerate(it["satins"]):
            last = n == len(it["satins"]) - 1
            els.append(satin_el(r1, r2, THREADS["digits"][2], density=0.32, trim=last))
    if glare:
        r1, r2 = tapered_rails(d["glare"], 1.0)
        els.append(satin_el(r1, r2, THREADS["digits"][2], density=0.3, trim=True))
    out.append(("digits", "Digits and glare" if glare else "Digits", els))

    # black: handle, then the ring, ending where the gold starts
    items, pos = order([{"geom": p, "angle": a} for p, a in d["handle_black"]], Point(d["center"]))
    els = [fill_el(it["geom"], THREADS["black"][2], it["angle"], it["trim"]) for it in items]
    c = d["center"]
    start = math.atan2(pos.centroid.y - c[1], pos.centroid.x - c[0])
    r1, r2 = ring_rails(c, d["r_out"], d["r_ring_in"], start)
    els.append(satin_el(r1, r2, THREADS["black"][2], density=0.36, underlay="contour", trim=True))
    out.append(("black", "Handle and lens ring", els))

    els = [satin_el(*satin_rails(LineString(line), w), THREADS["gold"][2], density=0.3,
                    underlay="contour", trim=True) for line, w, _ in d["gold"]]
    out.append(("gold", "Gold fittings", els))

    r1, r2 = ring_rails(c, d["r_ring_in"] + 0.2, d["r_bevel_in"], start)
    els = [satin_el(r1, r2, THREADS["silver"][2], density=0.34, trim=True)]
    if highlight:
        h1, h2 = tapered_rails(d["highlight"], 0.9)
        els.append(satin_el(h1, h2, THREADS["silver"][2], density=0.3, trim=True))
    out.append(("silver", "Ring bevel and handle highlight", els))

    line, w = d["collar"]
    els = [satin_el(*satin_rails(LineString(line), w), THREADS["black"][2], density=0.36, underlay="full")]
    b1, b2 = d["border"]
    # start the border next to the collar
    k = min(range(len(b1) - 1), key=lambda i: math.dist(b1[i], line[0]))
    b1 = b1[k:-1] + b1[:k + 1]
    b2 = b2[k:-1] + b2[:k + 1]
    els.append(satin_el(b1, b2, THREADS["black"][2], density=0.34, pull=0.25, underlay="full", trim=True))
    out.append(("black", "Collar and border", els))
    return out


def write(d, path, glare=False, highlight=True, forest="tone", fabric=FABRIC):
    """Ink/Stitch SVG. Returns the colour stages: (thread key, label, number of elements)."""
    layers, plan = [], []
    for n, (key, label, els) in enumerate(stages(d, glare, highlight, forest), 1):
        num, name, _ = THREADS[key]
        layers.append((f"{n:02d} {label} – Madeira Polyneon {num} {name}",
                       [{"kind": "raw", "color": None, "svg": e} for e in els]))
        plan.append((key, label, len(els)))
    w, h = d["size"]
    write_svg(path, layers, w, h, meta={"title": "OpenStreetMap logo patch",
                                        "description": "OpenStreetMap logo by Ken Vermette, CC BY-SA 2.0"},
              fabric=fabric)
    return plan


def readme(plan, stats, fmt_):
    lines = [f"{n:2d}  Madeira Polyneon {THREADS[k][0]}  {THREADS[k][1]:<15s} {label.lower()}"
             for n, (k, label, _) in enumerate(plan, 1)]
    return f"""OpenStreetMap logo patch
========================

Size:      {stats["width_mm"]} x {stats["height_mm"]} mm including the border
Stitches:  {stats["stitches"]}, trims: {stats["trims"]}, approx. {stats["minutes"]} min
Fabric:    black

Threads in stitching order (Madeira Polyneon 40):
{chr(10).join(lines)}
The last stop is black again: keep it threaded.

Hoop the fabric drum-tight with a firm cut-away stabilizer (or two layers of
tear-away). After stitching, cut around the patch close to the outside of the
satin border without nicking it; seal the edge if you like (fray stop, or a
quick pass with a lighter on polyester fabric), then iron on or sew on.

osm_logo_patch.{fmt_:<8s} embroidery file
osm_logo_patch.svg      Ink/Stitch file (one layer per colour stop)
*_preview.png           realistic previews, on black fabric and cut out

The OpenStreetMap logo is a trademark of the OpenStreetMap Foundation.
Drawing by Ken Vermette, CC BY-SA 2.0. Ink/Stitch {inkstitch_version()}
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--size", type=float, default=100, help="larger side incl. border, mm")
    ap.add_argument("--format", default="pes", choices=FORMATS)
    ap.add_argument("--forest", default="tone", choices=("tone", "kelly"),
                    help="forest in the map's thread with its own stitch angle (default), or in Kelly green")
    ap.add_argument("--glare", action="store_true", help="add a white glare on the glass")
    ap.add_argument("--no-highlight", action="store_true", help="leave out the grey highlight on the handle")
    ap.add_argument("--dpi", type=int, default=200, help="resolution of the previews")
    ap.add_argument("-o", "--output", type=Path, default=ROOT / "out/logo_patch/osm_logo_patch")
    args = ap.parse_args()

    out = args.output
    out.parent.mkdir(parents=True, exist_ok=True)
    d = build(args.size)
    opts = {"glare": args.glare, "highlight": not args.no_highlight, "forest": args.forest}
    svg = out.with_suffix(".svg")
    plan = write(d, svg, **opts)
    cut = out.with_name(out.name + "_cut.svg")
    write(d, cut, fabric="#d8d4cc", **opts)
    emb = out.with_suffix(f".{args.format}")
    # one after the other: Inkscape's realistic rendering slows to a crawl when run in parallel
    jobs = [(svg, "output", emb, {"format": args.format}),
            (svg, "png_realistic", out.with_name(out.name + "_preview.png"), {"dpi": args.dpi}),
            (cut, "png_realistic", out.with_name(out.name + "_preview_cut.png"), {"dpi": args.dpi})]
    for src, ext, o, params in jobs:
        print(f"{'ok  ' if run_inkstitch(src, ext, o, **params) else 'FAIL'} {o}")
    cut.unlink()
    stats = embroidery_stats(emb)
    text = readme(plan, stats, args.format)
    out.with_name("README.txt").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
