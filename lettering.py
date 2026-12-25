"""Text in Ink/Stitch's embroidery fonts (satin lettering) for the label panel.

Ink/Stitch's batch_lettering extension sets the text headless. Each line is set
on its own (multi-line text loses every other line, because Ink/Stitch sets them
back and forth and most fonts have no right-to-left variant); the lines are
stacked and centered here, and the bounding box is measured so the caller can
scale the text into the panel. Results are cached on disk, a call takes seconds.
"""
import functools
import hashlib
import io
import itertools
import json
import lzma
import math
import re
import subprocess
import tempfile
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from shapely.geometry import LineString, Point

from svgflat import path_subpaths

INKSTITCH_DIR = Path.home() / ".config/inkscape/extensions/inkstitch"
INKSTITCH = INKSTITCH_DIR / "bin" / "inkstitch"
CACHE_DIR = Path(__file__).parent / "data" / "cache" / "lettering"
CACHE_VERSION = 1

# Satin fonts that read well at 8–25 mm (directory names under fonts/src)
FONTS = ("geneva_simple", "geneva_rounded", "medium_font", "manga_impact", "small_font", "glacial_tiny",
         "dejavufont")
MAX_LINES = 5
MAX_CHARS = 200

NS = {"svg": "http://www.w3.org/2000/svg", "inkscape": "http://www.inkscape.org/namespaces/inkscape",
      "inkstitch": "http://inkstitch.org/namespace", "sodipodi": "http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd",
      "xlink": "http://www.w3.org/1999/xlink"}
for _prefix, _uri in NS.items():
    ET.register_namespace("" if _prefix == "svg" else _prefix, _uri)
SVG = "{%s}" % NS["svg"]
LABEL = "{%s}label" % NS["inkscape"]
CONNECTOR = "{%s}connector-type" % NS["inkscape"]
LETTERING = "{%s}lettering" % NS["inkstitch"]
PX = 25.4 / 96  # font units are px


class LetteringError(RuntimeError):
    pass


def font_info(font):
    """Name, size (mm at 100 %), scale range and line spacing of an Ink/Stitch font."""
    path = INKSTITCH_DIR / "fonts" / "src" / font / "font.json.xz"
    j = json.loads(lzma.decompress(path.read_bytes()))
    return {"id": font, "name": j["name"], "size": float(j.get("size") or 10),
            "min_scale": float(j.get("min_scale") or 1), "max_scale": float(j.get("max_scale") or 1),
            "leading": float(j.get("leading") or 1.5 * float(j.get("size") or 10) / PX) * PX}


def available_fonts():
    return [font_info(f) for f in FONTS if (INKSTITCH_DIR / "fonts" / "src" / f / "font.json.xz").exists()]


def text_lines(text):
    return [l.strip() for l in str(text).splitlines() if l.strip()]


# ---------------------------------------------------------------- Bounding box

TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
NARGS = {"M": 2, "L": 2, "T": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "A": 7, "Z": 0}


def path_points(d):
    """End and control points of an SVG path (enough for a bounding box)."""
    toks = TOKEN.findall(d or "")
    pts, i, cmd, x, y, sx, sy = [], 0, None, 0.0, 0.0, 0.0, 0.0
    while i < len(toks):
        if toks[i].isalpha():
            cmd = toks[i]
            i += 1
            if cmd in "Zz":
                x, y = sx, sy
                continue
        if cmd is None or cmd in "Zz":
            raise ValueError(f"bad path data: {d[:80]}")
        c, rel, n = cmd.upper(), cmd.islower(), NARGS[cmd.upper()]
        v = [float(t) for t in toks[i:i + n]]
        i += n
        if len(v) < n:
            break
        if c == "H":
            x = v[0] + (x if rel else 0)
            pts.append((x, y))
        elif c == "V":
            y = v[0] + (y if rel else 0)
            pts.append((x, y))
        elif c == "A":
            x, y = v[5] + (x if rel else 0), v[6] + (y if rel else 0)
            pts.append((x, y))
        else:
            ps = [(v[k] + (x if rel else 0), v[k + 1] + (y if rel else 0)) for k in range(0, n, 2)]
            pts += ps
            x, y = ps[-1]
            if c == "M":  # further pairs are linetos
                sx, sy, cmd = x, y, "l" if rel else "L"
    return pts


def mul(a, b):
    """Affine matrices (a, b, c, d, e, f) as in SVG: mul(a, b) applies b first."""
    return (a[0] * b[0] + a[2] * b[1], a[1] * b[0] + a[3] * b[1],
            a[0] * b[2] + a[2] * b[3], a[1] * b[2] + a[3] * b[3],
            a[0] * b[4] + a[2] * b[5] + a[4], a[1] * b[4] + a[3] * b[5] + a[5])


def parse_transform(s):
    m = (1, 0, 0, 1, 0, 0)
    for name, args in re.findall(r"(\w+)\s*\(([^)]*)\)", s or ""):
        v = [float(a) for a in re.split(r"[\s,]+", args.strip()) if a]
        if name == "matrix":
            t = tuple(v)
        elif name == "translate":
            t = (1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0)
        elif name == "scale":
            t = (v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0)
        elif name == "rotate":
            a = math.radians(v[0])
            t = (math.cos(a), math.sin(a), -math.sin(a), math.cos(a), 0, 0)
            if len(v) == 3:
                t = mul(mul((1, 0, 0, 1, v[1], v[2]), t), (1, 0, 0, 1, -v[1], -v[2]))
        elif name == "skewX":
            t = (1, 0, math.tan(math.radians(v[0])), 1, 0, 0)
        elif name == "skewY":
            t = (1, math.tan(math.radians(v[0])), 0, 1, 0, 0)
        else:
            continue
        m = mul(m, t)
    return m


def is_command(el):
    """Ink/Stitch command markers and their connectors: not stitched."""
    return (re.match(r"(L\d+_)?command_", el.get("id", "")) is not None or el.get(CONNECTOR) is not None
            or el.tag == SVG + "use")


def bbox(el, m=(1, 0, 0, 1, 0, 0), exact=False):
    """Bounding box (x0, y0, x1, y1) of the stitched paths below el, or None. exact: of
    the curves themselves instead of their control points."""
    m = mul(m, parse_transform(el.get("transform")))
    boxes = []
    if el.tag == SVG + "path" and not is_command(el):
        pts = [(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]) for x, y in
               ([q for s, _ in path_subpaths(el.get("d")) for q in s] if exact else path_points(el.get("d")))]
        if pts:
            xs, ys = zip(*pts)
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    for child in el:
        if not is_command(child) and (b := bbox(child, m, exact)):
            boxes.append(b)
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


# ---------------------------------------------------------------- Rendering

def _prefix_ids(el, prefix):
    """Make ids unique across separately rendered lines, references included
    (connectors point to their glyph path); references into defs stay."""
    ids = {e.get("id") for e in el.iter() if e.get("id")}
    for e in el.iter():
        if e.get("id"):
            e.set("id", prefix + e.get("id"))
        for k, v in e.attrib.items():
            if v.startswith("#") and v[1:] in ids:
                e.set(k, "#" + prefix + v[1:])
            elif "url(#" in v:
                e.set(k, re.sub(r"url\(#([^)]+)\)", lambda mt: f"url(#{prefix + mt.group(1)})"
                                if mt.group(1) in ids else mt.group(0), v))


def _run_batch_lettering(lines, font_name):
    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp) / "empty.svg"
        empty.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100"/>')
        # one output file per line; Ink/Stitch turns the two characters \n into a line break
        cmd = [str(INKSTITCH), "--extension=batch_lettering", "--text=" + "\\n".join(lines),
               f"--font={font_name}", "--scale=100", "--file-formats=svg", "--color-sort=off", "--trim=word",
               "--text-align=left", str(empty)]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise LetteringError(f"Ink/Stitch lettering failed: {e}") from e
    if not zipfile.is_zipfile(io.BytesIO(r.stdout)):
        msg = r.stderr.decode(errors="replace").strip().splitlines()
        raise LetteringError("Ink/Stitch lettering failed" + (f": {msg[-1]}" if msg else ""))
    with zipfile.ZipFile(io.BytesIO(r.stdout)) as z:
        names = sorted(n for n in z.namelist() if n.endswith(".svg"))
        if len(names) != len(lines):
            raise LetteringError(f"Ink/Stitch returned {len(names)} lines instead of {len(lines)}")
        return [z.read(n) for n in names]


@functools.lru_cache(maxsize=None)
def _glyphs(font):
    """({character: (<g>, left edge, width)}, font.json) of a font; the glyphs' baseline is at y = 0."""
    path = INKSTITCH_DIR / "fonts" / "src" / font
    root = ET.fromstring(lzma.decompress((path / "ltr.svg.xz").read_bytes()))
    guide = next(e for e in root.iter() if e.tag.endswith("}guide") and e.get(LABEL) == "baseline")
    size = re.fullmatch(r"([\d.]+)(mm)?", root.get("height", "")) or [0, 0, None]
    height = float(size[1]) / (PX if size[2] else 1)  # px
    view = float(root.get("viewBox", "").split()[3]) if root.get("viewBox") else height
    unit = height / view if view else 1  # px per unit of the drawing
    baseline = view - float(guide.get("position").split(",")[1])
    glyphs = {}
    for g in root.iter(SVG + "g"):
        if not (g.get(LABEL) or "").startswith("GlyphLayer-"):
            continue
        g.attrib.pop("style", None)  # display:none
        if b := bbox(g, exact=True):
            shift = f"translate({-b[0] * unit:.4f},{-baseline * unit:.4f}) scale({unit:.6f})"
            g.set("transform", f"{shift} {g.get('transform', '')}".strip())
            glyphs[g.get(LABEL)[len("GlyphLayer-"):]] = g, b[0] * unit, (b[2] - b[0]) * unit
    return glyphs, json.loads(lzma.decompress((path / "font.json.xz").read_bytes()))


def _compose(line, font):
    """A line of text set from the glyphs of the font file with its advance widths and
    kerning, like Ink/Stitch does, but in milliseconds. Without its commands and travel
    stitches, so only for previews."""
    glyphs, j = _glyphs(font)
    out = ET.Element(SVG + "g", {"transform": f"scale({PX:.6f})"})
    x, last = 0.0, None
    for c in unicodedata.normalize("NFC", line):
        g, left, width = glyphs.get(c) or glyphs.get(j.get("default_glyph")) or (None, 0, 0)
        if c == " " or g is None:
            x, last = x + (j.get("horiz_adv_x_space") or 20), None
            continue
        if last is not None:
            x += left - j.get("kerning_pairs", {}).get(f"{last} {c}", 0)
        ET.SubElement(out, SVG + "g", {"transform": f"translate({x:.4f},0)"}).append(g)
        advance = j.get("horiz_adv_x_default")
        x += j.get("horiz_adv_x", {}).get(c, width + left if advance is None else advance) - left
        last = c
    return out


def render(text, font, quick=False):
    """quick: set by _compose instead of Ink/Stitch, unless that result is cached.
    The text at 100 % as {"svg": <g> element as string, centered at x = 0,
    first baseline at y = 0, in mm; "defs": symbols the commands refer to;
    "bbox": (x0, y0, x1, y1) in mm; "font": font_info}."""
    lines = text_lines(text)
    if not lines:
        raise LetteringError("empty text")
    info = font_info(font)
    version = (INKSTITCH_DIR / "VERSION").read_text().strip() if (INKSTITCH_DIR / "VERSION").exists() else ""
    key = hashlib.sha1(json.dumps([CACHE_VERSION, lines, font, version]).encode()).hexdigest()
    cached = CACHE_DIR / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text())

    root = ET.Element(SVG + "g", {LABEL: "Label"})
    defs, boxes = [], []
    for i, raw in enumerate(lines if quick else _run_batch_lettering(lines, info["name"])):
        if quick:
            text_group = _compose(raw, font)
        else:
            doc = ET.fromstring(raw)
            if i == 0:
                defs = [ET.tostring(s, encoding="unicode") for d in doc.iter(SVG + "defs") for s in d]
            text_group = next((g for g in doc.iter(SVG + "g") if g.get(LETTERING) is not None), None)
        b = bbox(text_group) if text_group is not None else None
        if b is None:
            raise LetteringError(f"line {i + 1} has no glyphs in this font: {lines[i]}")
        _prefix_ids(text_group, f"L{i}_")
        dx, dy = -(b[0] + b[2]) / 2, i * info["leading"]
        line = ET.SubElement(root, SVG + "g", {LABEL: lines[i], "transform": f"translate({dx:.4f},{dy:.4f})"})
        line.append(text_group)
        boxes.append((b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy))
    out = {"svg": ET.tostring(root, encoding="unicode"), "defs": "\n".join(defs),
           "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes)],
           "font": info}
    if quick:
        return out
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(out))
    return out


def colored(svg, color):
    """Set the thread color of all glyph strokes and fills."""
    return re.sub(r"(fill|stroke):#[0-9a-fA-F]{3,6}\b", lambda m: f"{m.group(1)}:{color}", svg)


def with_trim_after(svg):
    """Trim the thread after the last stitched path, so nothing of the same color
    stitched next is connected by a jump."""
    el = ET.fromstring(svg)
    paths = [e for e in el.iter(SVG + "path") if not is_command(e)]
    if paths:
        paths[-1].set("{%s}trim_after" % NS["inkstitch"], "True")
    return ET.tostring(el, encoding="unicode")


def without_commands(svg):
    """For the quick view: drop command markers and connectors."""
    el = ET.fromstring(svg)
    for parent in list(el.iter()):
        for child in list(parent):
            if is_command(child):
                parent.remove(child)
    return ET.tostring(el, encoding="unicode")


def drawn(svg, color, mm):
    """For previews: satin columns, which are only two rails and some rungs, as filled
    shapes with threads across. mm: size of one font unit on the fabric."""
    el = ET.fromstring(without_commands(svg))
    for e in el.iter(SVG + "path"):
        if e.get("{%s}satin_column" % NS["inkstitch"], "").lower() != "true":
            continue
        subpaths = [LineString(p) for p, _ in path_subpaths(e.get("d")) if len(p) > 1]
        if len(subpaths) < 2:
            continue
        # the rails are the pair that the other subpaths, the rungs, cross; in short columns
        # the rungs can be longer than the rails
        a, b = max(itertools.combinations(subpaths, 2), key=lambda ab: (
            sum(r.intersects(ab[0]) and r.intersects(ab[1]) for r in subpaths if r is not ab[0] and r is not ab[1]),
            not ab[0].intersects(ab[1]), ab[0].length + ab[1].length))
        ends = [Point(l.coords[k]) for l in (a, b) for k in (0, -1)]
        if ends[0].distance(ends[2]) + ends[1].distance(ends[3]) > ends[0].distance(ends[3]) + ends[1].distance(ends[2]):
            b = b.reverse()
        n = max(2, round(a.length * mm / 0.4))
        threads = [(a.interpolate(k / n, normalized=True), b.interpolate(k / n, normalized=True)) for k in range(1, n)]
        outline = " ".join(f"{x:.2f},{y:.2f}" for x, y in [*a.coords, *b.reverse().coords])
        e.clear()
        e.tag = SVG + "g"
        ET.SubElement(e, SVG + "path", {"d": f"M {outline} Z", "fill": color, "stroke": color,
                                        "stroke-width": f"{0.2 / mm:.2f}", "stroke-linejoin": "round"})
        ET.SubElement(e, SVG + "path", {
            "d": " ".join(f"M {p.x:.2f},{p.y:.2f} L {q.x:.2f},{q.y:.2f}" for p, q in threads),
            "fill": "none", "stroke": "#000", "stroke-opacity": "0.3", "stroke-width": f"{0.12 / mm:.2f}"})
    return ET.tostring(el, encoding="unicode")
