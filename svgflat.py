"""Flatten a plain SVG drawing into shapely geometry.

Enough of SVG for hand-drawn logos: paths and basic shapes with all path commands
(arcs included), nested transforms, clip paths, opacity and fill/stroke paint.
Curves become polylines. Text must be converted to paths beforehand.
"""
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import numpy as np
from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.ops import unary_union

SVG_NS = "{http://www.w3.org/2000/svg}"
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"

TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
NARGS = {"M": 2, "L": 2, "T": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "A": 7, "Z": 0}


# ---------------------------------------------------------------- Transforms

def parse_transform(s):
    """SVG transform attribute -> 3x3 matrix."""
    m = np.eye(3)
    for name, args in re.findall(r"(\w+)\s*\(([^)]*)\)", s or ""):
        a = [float(v) for v in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", args)]
        if name == "matrix":
            t = np.array([[a[0], a[2], a[4]], [a[1], a[3], a[5]], [0, 0, 1]])
        elif name == "translate":
            t = np.array([[1, 0, a[0]], [0, 1, a[1] if len(a) > 1 else 0], [0, 0, 1]])
        elif name == "scale":
            sx = a[0]
            sy = a[1] if len(a) > 1 else sx
            t = np.diag([sx, sy, 1.0])
        elif name == "rotate":
            r = math.radians(a[0])
            c, s_ = math.cos(r), math.sin(r)
            t = np.array([[c, -s_, 0], [s_, c, 0], [0, 0, 1]])
            if len(a) == 3:
                cx, cy = a[1], a[2]
                t = (np.array([[1, 0, cx], [0, 1, cy], [0, 0, 1]]) @ t
                     @ np.array([[1, 0, -cx], [0, 1, -cy], [0, 0, 1]]))
        elif name == "skewX":
            t = np.array([[1, math.tan(math.radians(a[0])), 0], [0, 1, 0], [0, 0, 1]])
        elif name == "skewY":
            t = np.array([[1, 0, 0], [math.tan(math.radians(a[0])), 1, 0], [0, 0, 1]])
        else:
            raise ValueError(f"unknown transform {name}")
        m = m @ t
    return m


def apply(m, pts):
    pts = np.asarray(pts, dtype=float)
    return pts @ m[:2, :2].T + m[:2, 2]


# ---------------------------------------------------------------- Paths

def _bezier(p0, p1, p2, p3, n):
    t = np.linspace(0, 1, n + 1)[1:, None]
    return ((1 - t) ** 3 * p0 + 3 * (1 - t) ** 2 * t * p1 + 3 * (1 - t) * t ** 2 * p2 + t ** 3 * p3)


def _segments(p0, p3, tol):
    return max(4, min(64, int(math.dist(p0, p3) / tol) + 4))


def _arc(p0, rx, ry, phi, large, sweep, p1, tol):
    """Points of an SVG elliptical arc (endpoint parameterization), without p0."""
    if rx == 0 or ry == 0 or np.allclose(p0, p1):
        return [p1]
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(phi)
    c, s = math.cos(phi), math.sin(phi)
    dx, dy = (p0[0] - p1[0]) / 2, (p0[1] - p1[1]) / 2
    x1, y1 = c * dx + s * dy, -s * dx + c * dy
    lam = x1 ** 2 / rx ** 2 + y1 ** 2 / ry ** 2
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx ** 2 * ry ** 2 - rx ** 2 * y1 ** 2 - ry ** 2 * x1 ** 2
    den = rx ** 2 * y1 ** 2 + ry ** 2 * x1 ** 2
    k = math.sqrt(max(0.0, num / den)) * (-1 if large == sweep else 1)
    cx1, cy1 = k * rx * y1 / ry, -k * ry * x1 / rx
    cx = c * cx1 - s * cy1 + (p0[0] + p1[0]) / 2
    cy = s * cx1 + c * cy1 + (p0[1] + p1[1]) / 2

    def ang(ux, uy, vx, vy):
        a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        return a

    t1 = ang(1, 0, (x1 - cx1) / rx, (y1 - cy1) / ry)
    dt = ang((x1 - cx1) / rx, (y1 - cy1) / ry, (-x1 - cx1) / rx, (-y1 - cy1) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = max(8, int(abs(dt) * max(rx, ry) / tol) + 1)
    ts = t1 + dt * np.linspace(0, 1, n + 1)[1:]
    xs = cx + rx * np.cos(ts) * c - ry * np.sin(ts) * s
    ys = cy + rx * np.cos(ts) * s + ry * np.sin(ts) * c
    pts = list(np.column_stack([xs, ys]))
    pts[-1] = np.asarray(p1, dtype=float)
    return pts


def path_subpaths(d, tol=0.25):
    """SVG path data -> list of (points array, closed) in user units."""
    toks = TOKEN.findall(d or "")
    out, cur_pts = [], None
    i, cmd = 0, None
    cur = np.zeros(2)
    start = np.zeros(2)
    last_ctrl, last_cmd = None, None

    def finish(closed):
        nonlocal cur_pts
        if cur_pts is not None and len(cur_pts) > 1:
            out.append((np.array(cur_pts), closed))
        cur_pts = None

    while i < len(toks):
        if toks[i].isalpha():
            cmd = toks[i]
            i += 1
        elif cmd is None:
            raise ValueError("path data must start with a command")
        up, rel = cmd.upper(), cmd.islower()
        if up == "Z":
            if cur_pts is not None:
                finish(True)
            cur = start.copy()
            last_cmd, last_ctrl = "Z", None
            continue
        args = [float(t) for t in toks[i:i + NARGS[up]]]
        i += NARGS[up]
        base = cur if rel else np.zeros(2)
        if up == "M":
            finish(False)
            cur = base + args
            start = cur.copy()
            cur_pts = [cur.copy()]
            cmd = "l" if rel else "L"  # following pairs are linetos
            last_cmd, last_ctrl = "M", None
            continue
        if cur_pts is None:  # drawing after Z without M continues from start
            cur_pts = [cur.copy()]
        if up == "L":
            new = base + args
            cur_pts.append(new)
            ctrl = None
        elif up == "H":
            new = np.array([args[0] + (cur[0] if rel else 0), cur[1]])
            cur_pts.append(new)
            ctrl = None
        elif up == "V":
            new = np.array([cur[0], args[0] + (cur[1] if rel else 0)])
            cur_pts.append(new)
            ctrl = None
        elif up in "CS":
            if up == "C":
                c1, c2, new = base + args[0:2], base + args[2:4], base + args[4:6]
            else:
                c1 = 2 * cur - last_ctrl if last_cmd in ("C", "S") else cur.copy()
                c2, new = base + args[0:2], base + args[2:4]
            cur_pts.extend(_bezier(cur, c1, c2, new, _segments(cur, new, tol)))
            ctrl = c2
        elif up in "QT":
            if up == "Q":
                q, new = base + args[0:2], base + args[2:4]
            else:
                q = 2 * cur - last_ctrl if last_cmd in ("Q", "T") else cur.copy()
                new = base + args[0:2]
            c1, c2 = cur + 2 / 3 * (q - cur), new + 2 / 3 * (q - new)
            cur_pts.extend(_bezier(cur, c1, c2, new, _segments(cur, new, tol)))
            ctrl = q
        elif up == "A":
            new = base + args[5:7]
            cur_pts.extend(_arc(cur, args[0], args[1], args[2], int(args[3]), int(args[4]), new, tol))
            ctrl = None
        cur = np.asarray(new, dtype=float)
        last_cmd, last_ctrl = up, ctrl
    finish(False)
    return out


def element_subpaths(el, tol=0.25):
    tag = el.tag.replace(SVG_NS, "")
    g = lambda k, dflt=0.0: float(el.get(k, dflt))
    if tag == "path":
        return path_subpaths(el.get("d"), tol)
    if tag == "rect":
        x, y, w, h = g("x"), g("y"), g("width"), g("height")
        return [(np.array([[x, y], [x + w, y], [x + w, y + h], [x, y + h]]), True)]
    if tag in ("circle", "ellipse"):
        cx, cy = g("cx"), g("cy")
        rx = g("r") if tag == "circle" else g("rx")
        ry = g("r") if tag == "circle" else g("ry")
        t = np.linspace(0, 2 * math.pi, 128, endpoint=False)
        return [(np.column_stack([cx + rx * np.cos(t), cy + ry * np.sin(t)]), True)]
    if tag in ("polygon", "polyline"):
        v = [float(t) for t in TOKEN.findall(el.get("points", ""))]
        return [(np.array(v).reshape(-1, 2), tag == "polygon")]
    if tag == "line":
        return [(np.array([[g("x1"), g("y1")], [g("x2"), g("y2")]]), False)]
    return []


def fill_geometry(subpaths, rule="nonzero"):
    """Filled area of subpaths. Even-odd for 'evenodd', otherwise nesting parity
    (equals nonzero for the usual outer-ring-plus-holes drawings)."""
    polys = [Polygon(p).buffer(0) for p, _ in subpaths if len(p) >= 3]
    polys = [p for p in polys if not p.is_empty]
    if not polys:
        return Polygon()
    # Nesting parity: a ring inside an odd number of others is a hole.
    polys.sort(key=lambda p: -p.area)
    result = Polygon()
    for p in polys:
        pt = p.representative_point()
        depth = sum(1 for q in polys if q is not p and q.area > p.area and q.contains(pt))
        result = result.union(p) if depth % 2 == 0 else result.difference(p)
    return result


# ---------------------------------------------------------------- Document

@dataclass
class Shape:
    index: int
    id: str
    fill: str | None         # "#rrggbb", "url(#id)" or None
    stroke: str | None
    stroke_width: float
    opacity: float           # element opacity times ancestors, times fill-opacity for fills
    area: object             # shapely (Multi)Polygon, clipped; empty if no fill
    lines: object            # shapely (Multi)LineString of the stroke centerline, clipped
    scale: float             # linear scale of the transform (for stroke widths)
    attrs: dict = field(default_factory=dict)


def _style(el):
    st = dict(el.attrib)
    for decl in (el.get("style") or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            st[k.strip()] = v.strip()
    return st


INHERITED = ("fill", "stroke", "stroke-width", "fill-rule", "fill-opacity", "stroke-opacity",
             "stroke-linecap", "stroke-linejoin")


def load(path, tol=0.25):
    """All drawn shapes of an SVG in painting order, with transforms and clips applied."""
    root = ET.parse(path).getroot()
    ids = {el.get("id"): el for el in root.iter() if el.get("id")}
    shapes = []

    def clip_geometry(ref, m):
        cid = re.match(r"url\(#([^)]+)\)", ref).group(1)
        cp = ids[cid]
        geoms = []
        for child in cp:
            cm = m @ parse_transform(child.get("transform"))
            sp = [(apply(cm, p), c) for p, c in element_subpaths(child, tol)]
            geoms.append(fill_geometry(sp))
        return unary_union(geoms)

    def walk(el, m, inh, opacity, clip):
        tag = el.tag.replace(SVG_NS, "")
        if tag in ("defs", "clipPath", "mask", "linearGradient", "radialGradient", "filter", "metadata",
                   "title", "desc", "symbol", "style"):
            return
        st = _style(el)
        if st.get("display") == "none":
            return
        m = m @ parse_transform(el.get("transform"))
        inh = {**inh, **{k: st[k] for k in INHERITED if k in st}}
        opacity *= float(st.get("opacity", 1))
        if "clip-path" in st:
            c = clip_geometry(st["clip-path"], m)
            clip = c if clip is None else clip.intersection(c)
        if tag in ("g", "svg", "a"):
            for child in el:
                walk(child, m, inh, opacity, clip)
            return
        if tag == "use":
            ref = ids[(el.get(XLINK_HREF) or el.get("href"))[1:]]
            mm = m @ parse_transform(f"translate({el.get('x', 0)} {el.get('y', 0)})")
            walk(ref, mm, inh, opacity, clip)
            return
        sub = element_subpaths(el, tol)
        if not sub:
            return
        sub = [(apply(m, p), c) for p, c in sub]
        scale = math.sqrt(abs(np.linalg.det(m[:2, :2])))
        fill = inh.get("fill", "#000000")
        fill = None if fill == "none" else fill
        stroke = inh.get("stroke")
        stroke = None if stroke in (None, "none") else stroke
        area = fill_geometry(sub, inh.get("fill-rule", "nonzero")) if fill else Polygon()
        lines = MultiLineString([np.vstack([p, p[:1]]) if c else p for p, c in sub]) if stroke else LineString()
        if clip is not None:
            area = area.intersection(clip) if not area.is_empty else area
            lines = lines.intersection(clip) if not lines.is_empty else lines
        fo = float(inh.get("fill-opacity", 1))
        shapes.append(Shape(len(shapes), el.get("id") or "", fill, stroke,
                            float(inh.get("stroke-width", 1)) * scale, opacity * fo, area, lines, scale,
                            {k: v for k, v in st.items() if k != "d"}))

    walk(root, np.eye(3), {}, 1.0, None)
    return shapes, ids
