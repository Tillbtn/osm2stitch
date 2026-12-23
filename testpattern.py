"""Test pattern for trial stitching: every stitch type the styles offer, each in a few
parameter variants, in 35 numbered fields (171 x 114 mm, for a 130 x 180 mm hoop).

Each field carries its number (stitched, top left). The parameters go into a legend:
a text file, and an HTML/PDF page for printing with a 1:1 sketch of the pattern and a
column for notes. After stitching, compare the fields and copy the best values into
the style.

    uv run testpattern.py -o out/testpattern
    uv run testpattern.py -o out/testmuster --style samples/x/style.json --lang de

The variants are fixed. A style (preset name or style.json) only sets the thread color
(that of the major roads) and the fabric color, and the legend names the layers that
currently use each variant. The PDF needs Playwright (dev dependency); without it,
print the HTML page.
"""
import argparse
import html
import math
from pathlib import Path

from shapely import affinity
from shapely.geometry import LineString, MultiPolygon, Polygon, box

from app import embroidery_stats, run_inkstitch_parallel
from osm2stitch import line_item, poly_item, spiral_ok, track_walk, write_preview_svg, write_svg
from style import load_style

PULL = 0.15  # pull compensation of the satins, unless a variant sets its own

# The grid: one row per entry, (row height in mm, variants), 7 fields per row
ROWS = [
    (17, [{"stitch": "satin", "width": w, "density": 0.4} for w in (0.6, 0.9, 1.3, 1.8, 2.5)]
     + [{"stitch": "satin", "width": 1.3, "density": d} for d in (0.3, 0.5)]),
    (17, [{"stitch": "satin", "width": 0.9, "density": 0.3},
          {"stitch": "satin", "width": 1.3, "density": 0.4, "pull_compensation": 0.0},
          {"stitch": "satin", "width": 1.3, "density": 0.4, "pull_compensation": 0.3}]
     + [{"stitch": "track", "width": w, "tie_spacing": t, "repeats": 1, "stitch_length": 2.0}
        for w, t in ((1.2, 1.6), (0.9, 1.2), (1.6, 2.0), (1.2, 2.4))]),
    (17, [{"stitch": "run", "repeats": r, "stitch_length": sl}
          for r, sl in ((1, 1.5), (1, 2.0), (1, 2.5), (3, 1.5), (3, 2.0), (3, 2.5), (5, 2.0))]),
    (27, [{"stitch": "tatami", "row_spacing": rs, "underlay": u, "angle": a, "stitch_length": sl}
          for rs, u, a, sl in ((0.25, True, 0, 3.0), (0.25, False, 0, 3.0), (0.3, True, 45, 3.0),
                               (0.4, False, 0, 2.5), (0.4, True, 0, 2.5), (0.6, False, 45, 3.0),
                               (0.8, False, 0, 3.0))]),
    (27, [{"stitch": "contour", "row_spacing": rs, "underlay": False, "angle": 0, "stitch_length": 2.5}
          for rs in (1.0, 1.4, 1.8, 2.5)]
     + [{"stitch": "outline", "repeats": r, "stitch_length": sl} for r, sl in ((1, 1.5), (1, 2.5), (3, 2.0))]),
]
COLS, CELL_W, GAP = 7, 22.6, 2.4
TOP = 4.6  # height of the number strip at the top of each field

# style keys that must match for a layer to "use" a variant
MATCH = {"satin": ("width", "density"), "run": ("repeats", "stitch_length"),
         "track": ("width", "tie_spacing", "repeats", "stitch_length"),
         "tatami": ("row_spacing", "angle", "underlay", "stitch_length"),
         "contour": ("row_spacing", "underlay", "stitch_length"), "outline": ("repeats", "stitch_length")}
# legend columns per stitch type
COLUMNS = {"satin": ("width", "density", "pull_compensation", "satin_underlay"),
           "track": ("width", "tie_spacing", "repeats", "stitch_length"),
           "run": ("repeats", "stitch_length"),
           "tatami": ("row_spacing", "angle", "underlay", "stitch_length"),
           "contour": ("row_spacing", "stitch_length", "path"),
           "outline": ("repeats", "stitch_length")}
MM = {"width", "density", "pull_compensation", "tie_spacing", "stitch_length", "row_spacing"}

TEXT = {
    "en": {
        "title": "Test pattern: stitch types and variants", "legend": "_legend", "preview": "_preview",
        "field": "Field", "no": "No.", "current": "currently", "notes": "Notes",
        "satin": "Satin column", "track": "Track (railway)", "run": "Running stitch",
        "tatami": "Tatami fill", "contour": "Contour fill", "outline": "Outline",
        "width": "Width", "density": "Spacing", "pull_compensation": "Pull comp.", "satin_underlay": "Underlay",
        "tie_spacing": "Sleepers every", "repeats": "Repeats", "stitch_length": "Stitch length",
        "row_spacing": "Row spacing", "angle": "Angle", "underlay": "Underlay", "path": "Path",
        "yes": "yes", "no_": "no", "center": "center walk", "plus_contour": "+ contour",
        "spiral": "single spiral", "in_out": "inner to outer",
        "size": "Size {w:.0f} x {h:.0f} mm (hoop 130 x 180), {stitches} stitches, {trims} trims, "
                "about {minutes} min",
        "threads": "One thread {thread} on fabric {fabric}",
        "order": "Fields row by row from the top left, number in the top left corner of each field.",
        "shapes": "Lines: S-curve 20 mm wide, bends down to about 2 mm radius. Fills: area of about 20 x 20 mm. "
                  "Outlines: buildings of 2, 3 and 5 mm, L-shape, rotated, block with courtyard.",
        "style": "\"currently\": layers of style {style} that use these settings.",
        "sketch": "Sketch at actual size (print at 100 %).",
        "note": "Note down: fabric, stabilizer, thread, needle, machine.",
        "layers": {},
    },
    "de": {
        "title": "Testmuster: Sticharten und Varianten", "legend": "_legende", "preview": "_vorschau",
        "field": "Feld", "no": "Nr.", "current": "aktuell", "notes": "Notizen",
        "satin": "Satinsäule", "track": "Gleis", "run": "Geradstich",
        "tatami": "Tatami-Füllung", "contour": "Konturfüllung", "outline": "Umriss",
        "width": "Breite", "density": "Stichabstand", "pull_compensation": "Zugausgleich",
        "satin_underlay": "Unterlage", "tie_spacing": "Schwellen alle", "repeats": "Wiederh.",
        "stitch_length": "Stichlänge", "row_spacing": "Reihenabstand", "angle": "Winkel", "underlay": "Unterlage",
        "path": "Verlauf", "yes": "ja", "no_": "nein", "center": "Mittellinie", "plus_contour": "+ Kontur",
        "spiral": "eine Spirale", "in_out": "innen nach außen",
        "size": "Größe {w:.0f} x {h:.0f} mm (Rahmen 13 x 18), {stitches} Stiche, {trims} Fadenschnitte, "
                "ca. {minutes} min",
        "threads": "Ein Garn {thread} auf Stoff {fabric}",
        "order": "Felder zeilenweise von links oben, Nummer oben links im Feld.",
        "shapes": "Linien: S-Kurve 20 mm breit, Bögen bis etwa 2 mm Radius. Füllungen: Fläche etwa 20 x 20 mm. "
                  "Umrisse: Gebäude 2, 3 und 5 mm, L-Form, schräg, Block mit Innenhof.",
        "style": "„aktuell“: Ebenen des Stils {style}, die genau diese Einstellungen nutzen.",
        "sketch": "Skizze in Originalgröße (mit 100 % / tatsächlicher Größe drucken).",
        "note": "Notieren: Stoff, Vlies, Garn, Nadel, Maschine.",
        "layers": {"major": "Hauptstraßen", "medium": "Nebenstraßen", "minor": "Kleine Straßen", "rail": "Bahn",
                   "service": "Zufahrten", "paths": "Wege", "water": "Wasser", "beach": "Strände",
                   "green": "Grünflächen", "buildings": "Gebäude", "highlight": "Hervorgehobene Gebäude",
                   "frame": "Rahmen"},
    },
}

# Seven-segment digits, each as one continuous line in a 2 x 3 box
DIGITS = {
    "0": [(0, 0), (2, 0), (2, 3), (0, 3), (0, 0)],
    "1": [(1.5, 0), (1.5, 3)],
    "2": [(0, 0), (2, 0), (2, 1.5), (0, 1.5), (0, 3), (2, 3)],
    "3": [(0, 0), (2, 0), (2, 1.5), (0.4, 1.5), (2, 1.5), (2, 3), (0, 3)],
    "4": [(0, 0), (0, 1.5), (2, 1.5), (2, 0), (2, 3)],
    "5": [(2, 0), (0, 0), (0, 1.5), (2, 1.5), (2, 3), (0, 3)],
    "6": [(2, 0), (0, 0), (0, 3), (2, 3), (2, 1.5), (0, 1.5)],
    "7": [(0, 0), (2, 0), (2, 3)],
    "8": [(0, 1.5), (0, 0), (2, 0), (2, 3), (0, 3), (0, 1.5), (2, 1.5)],
    "9": [(2, 1.5), (0, 1.5), (0, 0), (2, 0), (2, 3), (0, 3)],
}
DIGIT_SCALE = 1.1


def number(n, x, y, color):
    items = []
    for i, d in enumerate(str(n)):
        dx = x + i * 3.2
        pts = [(dx + px * DIGIT_SCALE, y + py * DIGIT_SCALE) for px, py in DIGITS[d]]
        items.append(line_item(LineString(pts), "run", color=color, bean=0, stitch_length=1.0, display_width=0.25))
    return items


def s_curve(x0, y0, x1, y1, n=48):
    """Flat ends, a bend down and back up: curves of about 2 mm radius at the turns."""
    w, h = x1 - x0, y1 - y0
    return LineString([(x0 + w * t / n, y0 + h / 2 * (1 - math.cos(2 * math.pi * t / n))) for t in range(n + 1)])


def fit(geom, x0, y0, x1, y1):
    """Scale and move geom to fill the box, keeping its proportions, centered."""
    gx0, gy0, gx1, gy1 = geom.bounds
    k = min((x1 - x0) / (gx1 - gx0), (y1 - y0) / (gy1 - gy0))
    geom = affinity.scale(geom, k, k, origin=(gx0, gy0))
    return affinity.translate(geom, x0 - gx0 + ((x1 - x0) - (gx1 - gx0) * k) / 2,
                              y0 - gy0 + ((y1 - y0) - (gy1 - gy0) * k) / 2)


def park():
    """Irregular rounded area with a shallow bay, like a park."""
    pts = []
    for k in range(64):
        a = 2 * math.pi * k / 64
        r = 1 + 0.1 * math.sin(3 * a) + 0.06 * math.cos(2 * a) - 0.18 * math.exp(-((a - 0.6) / 0.35) ** 2)
        pts.append((r * math.cos(a), r * math.sin(a)))
    return Polygon(pts)


def buildings():
    """Building outlines as in a map, in a 20 x 20 box."""
    courtyard = Polygon(box(6, 15, 19.5, 20.5).exterior.coords, [box(8.5, 17, 17, 18.5).exterior.coords])
    return [box(0, 0, 2, 2), box(3.5, 0, 6.5, 3), box(8.5, 0, 13.5, 5),
            Polygon([(0, 6.5), (7, 6.5), (7, 9.5), (3, 9.5), (3, 13.5), (0, 13.5)]),
            affinity.rotate(box(10, 7.5, 17, 11.5), 25), box(0, 15.5, 3.5, 20.5), courtyard]


def run_kw(v):
    return {"bean": (v["repeats"] - 1) // 2, "stitch_length": v["stitch_length"],
            "display_width": 0.5 if v["repeats"] >= 3 else 0.25}


def content(v, x0, y0, x1, y1, color):
    """Stitch items of variant v in the box."""
    s = v["stitch"]
    if s in ("satin", "track", "run"):
        reach = 1.6  # half the widest line plus pull compensation
        line = s_curve(x0 + 0.8, y0 + reach, x1 - 0.8, y1 - reach)
        if s == "satin":
            return [line_item(line, "satin", color=color, width=v["width"], density=v["density"],
                              pull_compensation=v.get("pull_compensation", PULL))]
        if s == "track":
            return [line_item(LineString(track_walk(line, v["width"], v["tie_spacing"])), "run", color=color,
                              **run_kw(v))]
        return [line_item(line, "run", color=color, **run_kw(v))]
    if s == "outline":
        houses = fit(MultiPolygon(buildings()), x0 + 0.3, y0 + 0.3, x1 - 0.3, y1 - 0.3).geoms
        return [line_item(LineString(r.coords), "run", color=color, **run_kw(v))
                for h in houses for r in [h.exterior, *h.interiors]]
    poly = fit(park(), x0 + 0.4, y0 + 0.4, x1 - 0.4, y1 - 0.4)
    contour = s == "contour"
    return [poly_item(poly, "fill", color=color, opacity=1, method="contour_fill" if contour else "tatami_fill",
                      angle=v["angle"], row_spacing=v["row_spacing"], stitch_length=v["stitch_length"],
                      underlay=v["underlay"],
                      strategy=1 if contour and spiral_ok(poly, v["row_spacing"]) else None)]


def build(color):
    """Layers (one per field) and the variants with their number and items."""
    width = COLS * CELL_W + (COLS - 1) * GAP
    height = sum(h for h, _ in ROWS) + (len(ROWS) - 1) * GAP
    fields, n, y = [], 0, 0.0
    for row_h, variants in ROWS:
        for col, v in enumerate(variants):
            n += 1
            x = col * (CELL_W + GAP)
            items = number(n, x + 0.4, y + 0.4, color) + content(v, x + 0.4, y + TOP, x + CELL_W - 0.4, y + row_h, color)
            for it in items:
                it["trim_after"] = True
            fields.append({"n": n, "variant": v, "items": items})
        y += row_h + GAP
    return fields, width, height


def users(v, style):
    """Layers of the style that stitch exactly like variant v."""
    out = []
    for name, cfg in style["layers"].items():
        if not cfg.get("enabled") or cfg.get("stitch") != v["stitch"]:
            continue
        if v["stitch"] == "satin" and v.get("pull_compensation", PULL) != style["fabric"]["pull_compensation"]:
            continue
        if all(cfg.get(k) == v[k] for k in MATCH[v["stitch"]]):
            out.append(name)
    return out


def cell_text(v, key, t, poly=None):
    if key == "satin_underlay":
        return t["center"] + (" " + t["plus_contour"] if v["width"] >= 1.5 else "")
    if key == "pull_compensation":
        return f"{v.get('pull_compensation', PULL)} mm"
    if key == "path":
        return t["spiral"] if poly is not None and spiral_ok(poly, v["row_spacing"]) else t["in_out"]
    val = v[key]
    if key == "underlay":
        return t["yes"] if val else t["no_"]
    if key == "angle":
        return f"{val}°"
    if key == "repeats":
        return f"{val}x"
    return f"{val} mm" if key in MM else str(val)


def groups(fields):
    """Fields grouped by stitch type, in the order of their first field."""
    out = {}
    for f in fields:
        out.setdefault(f["variant"]["stitch"], []).append(f)
    return out


def legend_rows(fields, style, t):
    """{stitch: (header, rows)} with the cells of each field as text."""
    out = {}
    for s, fs in groups(fields).items():
        head = [t["no"]] + [t[k] for k in COLUMNS[s]] + [t["current"]]
        rows = []
        for f in fs:
            poly = f["items"][-1].get("poly")
            used = ", ".join(t["layers"].get(u, style["layers"][u]["label"]) for u in users(f["variant"], style))
            rows.append([str(f["n"])] + [cell_text(f["variant"], k, t, poly) for k in COLUMNS[s]] + [used])
        out[s] = (head, rows)
    return out


def text_legend(info, tables, t):
    lines = [t["title"], ""] + info + [""]
    for s, (head, rows) in tables.items():
        widths = [max(len(r[i]) for r in [head] + rows) for i in range(len(head))]
        lines.append(t[s])
        for r in [head] + rows:
            lines.append("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
        lines.append("")
    return "\n".join(lines + [t["note"], ""])


def html_legend(info, tables, sketch_svg, t):
    e = html.escape
    parts = [f"<h1>{e(t['title'])}</h1>", "".join(f"<p>{e(i)}</p>" for i in info),
             f'<figure>{sketch_svg}<figcaption>{e(t["sketch"])}</figcaption></figure>']
    for s, (head, rows) in tables.items():
        cols = "".join(f"<th>{e(h)}</th>" for h in head) + f'<th class="notes">{e(t["notes"])}</th>'
        body = "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in r) + "<td></td></tr>" for r in rows)
        parts.append(f"<section><h2>{e(t[s])}</h2><table><tr>{cols}</tr>{body}</table></section>")
    parts.append(f"<p class='foot'>{e(t['note'])}</p>")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{e(t['title'])}</title>
<style>
@page {{ size: A4; margin: 12mm; }}
body {{ font: 9.5pt/1.35 system-ui, sans-serif; color: #111; margin: 0; }}
h1 {{ font-size: 14pt; margin: 0 0 2mm; }}
h2 {{ font-size: 11pt; margin: 4mm 0 1.5mm; }}
p {{ margin: 0 0 0.8mm; }}
figure {{ margin: 3mm 0; }}
figure svg {{ display: block; outline: 0.2mm solid #999; }}
figcaption {{ font-size: 8pt; color: #555; margin-top: 1mm; }}
section {{ break-inside: avoid; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 0.2mm solid #888; padding: 0 1.8mm; height: 6.5mm; text-align: left; white-space: nowrap; }}
th {{ background: #eee; font-weight: 600; height: 5.5mm; }}
th.notes {{ width: 40%; }}
td:first-child {{ font-weight: 700; text-align: right; width: 7mm; }}
.foot {{ margin-top: 4mm; }}
</style></head><body>
{''.join(parts)}
</body></html>
"""


def write_pdf(html_path, pdf_path):
    """Print the legend page to PDF with Playwright's Chromium; False if that is missing."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(html_path.resolve().as_uri())
            page.pdf(path=str(pdf_path), format="A4", prefer_css_page_size=True, print_background=True)
            browser.close()
    except Error as e:
        print(f"no PDF: {str(e).splitlines()[0]}")
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-o", "--output", default="out/testpattern")
    ap.add_argument("--format", default="pes")
    ap.add_argument("--style", default="toner-water", help="preset name or path to a style.json")
    ap.add_argument("--thread", help="thread color (default: that of the major roads in the style)")
    ap.add_argument("--fabric", help="fabric color (default: from the style)")
    ap.add_argument("--lang", choices=sorted(TEXT), default="en")
    args = ap.parse_args()
    t = TEXT[args.lang]

    style = load_style(args.style)
    thread = args.thread or style["layers"]["major"]["color"]
    fabric = args.fabric or style["fabric"]["color"]
    fields, w, h = build(thread)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    layers = [(f"{t['field']} {f['n']}", f["items"]) for f in fields]
    svg, emb = out.with_suffix(".svg"), out.with_suffix("." + args.format)
    png = out.with_name(out.name + t["preview"] + ".png")
    write_svg(svg, layers, w, h, fabric=fabric)
    run_inkstitch_parallel(svg, emb, png, args.format)
    st = embroidery_stats(emb)
    if st["width_mm"] > w + 0.5 or st["height_mm"] > h + 0.5:
        print(f"warning: stitched size {st['width_mm']} x {st['height_mm']} mm exceeds {w:.1f} x {h:.1f} mm")

    # sketch for paper: dark lines, light grey fills on white
    sketch = out.with_name(out.name + "_sketch.svg")
    write_preview_svg(sketch, [(n, [{**it, "color": "#c4c4c4" if it["kind"] == "fill" else "#111"} for it in items])
                               for n, items in layers], round(w, 2), round(h, 2), fabric="#fff")
    info = [t["size"].format(w=st["width_mm"], h=st["height_mm"], **st),
            t["threads"].format(thread=thread, fabric=fabric), t["order"], t["shapes"],
            t["style"].format(style=style.get("name") or args.style)]
    tables = legend_rows(fields, style, t)
    base = out.with_name(out.name + t["legend"])
    base.with_suffix(".txt").write_text(text_legend(info, tables, t))
    page = base.with_suffix(".html")
    page.write_text(html_legend(info, tables, sketch.read_text(), t))
    print(base.with_suffix(".txt").read_text())
    print(f"wrote {svg}, {emb}, {png}, {page}")
    if write_pdf(page, base.with_suffix(".pdf")):
        print(f"wrote {base.with_suffix('.pdf')}")
    else:
        print(f"print {page} for the paper legend")


if __name__ == "__main__":
    main()
