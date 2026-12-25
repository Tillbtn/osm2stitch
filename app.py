"""Web app: pick a map section, download an embroidery file.

    uv run app.py                       # Postpass, local index as fallback
    uv run app.py --source local        # local index only (data/berlin.sqlite)
    -> http://127.0.0.1:8000
"""
import argparse
import base64
import collections
import functools
import json
import math
import re
import subprocess
import threading
import time
import traceback
import urllib.parse
import uuid
import zipfile
from pathlib import Path

import pyembroidery
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import shapely

from lettering import LetteringError, available_fonts
from osm2stitch import (OSM_RIGHTS, OSM_SOURCE, build, edge_margin, generalize, has_label, inkstitch_cmd,
                        inkstitch_version, label_item, label_panel, map_size, path_d_poly, strip_spirals, write_plain_svg, write_preview_svg, write_svg)
from osmindex import Index
from sources import FallbackSource, PostpassSource, SourceError, bbox_around
from style import LABEL_POSITIONS, LAYERS, RANGES, ROUTING, STITCHES, layer_type, list_presets, load_style

ROOT = Path(__file__).parent
JOBS_DIR = ROOT / "web_jobs"
LINKS_DIR = ROOT / "links"  # short links: links/<name>.json holds a job request, opened by /<name>
FORMATS = ("pes", "dst", "jef", "exp", "vp3", "xxx")

# rough assumptions for the time estimate of a home embroidery machine
STITCHES_PER_MIN = 650
SECONDS_PER_TRIM = 7
SECONDS_PER_COLOR_CHANGE = 45

SMALL_MM2 = 130 * 100      # up to this area a job counts as small and goes first
MAX_WAIT_S = 120           # a large job waiting longer than this is no longer overtaken
PREVIEWS = 100             # number of live previews kept in memory
REUSE_S = 24 * 3600        # an identical request within this time gets the existing result


class JobRequest(BaseModel):
    lat: float
    lon: float
    width_m: float = Field(ge=200, le=5000)
    size_w: float = Field(ge=30, le=400)
    size_h: float = Field(ge=30, le=400)
    format: str = "pes"
    style: str = Field("toner-water", pattern=r"^[a-z0-9-]+$")
    overrides: dict = {}


class Job:
    def __init__(self, req, style):
        self.small = req.size_w * req.size_h <= SMALL_MM2
        self.id = uuid.uuid4().hex[:10]
        self.req = req
        self.style = style
        self.status = "queued"
        self.error = None
        self.geometry = None
        self.data_source = None
        self.result = None
        self.files = {}
        self.inkstitch = None
        self.warnings = []
        self.created = time.time()
        self.dir = JOBS_DIR / self.id

    def public(self, position=None):
        return {"id": self.id, "status": self.status, "error": self.error, "queue_position": position,
                "geometry": self.geometry, "result": self.result, "data_source": self.data_source,
                "inkstitch": self.inkstitch, "warnings": self.warnings, "request": self.req.model_dump(),
                "files": {k: f"files/{self.id}/{v}" for k, v in self.files.items()}}

    def save(self):
        """Persist the finished job so permalinks keep working after a restart."""
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "job.json").write_text(json.dumps(self.public(), ensure_ascii=False))


class JobQueue:
    """Small jobs first, so a large hoop does not hold up everyone else; large jobs
    move to the front once they have waited MAX_WAIT_S."""

    def __init__(self):
        self.jobs = []
        self.ready = threading.Condition()

    def _order(self):
        now = time.time()
        return sorted(self.jobs, key=lambda j: (not j.small and now - j.created < MAX_WAIT_S, j.created))

    def put(self, job):
        with self.ready:
            self.jobs.append(job)
            self.ready.notify_all()

    def get(self, small_only=False):
        """The next job; blocks until there is one."""
        with self.ready:
            while True:
                job = next((j for j in self._order() if j.small or not small_only), None)
                if job:
                    self.jobs.remove(job)
                    return job
                self.ready.wait()

    def position(self, job):
        """1 = next in line, None = not waiting."""
        with self.ready:
            order = self._order()
            return order.index(job) + 1 if job in order else None


app = FastAPI(title="osm2stitch")
jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()
pending = JobQueue()
source = None  # Index, PostpassSource or FallbackSource


previews: collections.OrderedDict[str, tuple[float, bytes]] = collections.OrderedDict()  # key: (time, response)
# style values that do not change the generalized map, see preview_geometry
COSMETIC = {"color", "row_spacing", "angle", "density", "stitch_length", "tie_spacing", "underlay"}
preview_slots = threading.Semaphore(2)


@functools.lru_cache(maxsize=12)
def section_data(lat, lon, width_m, height_m, _hour):
    """Map data for the preview, parsed: changing the style asks for the same section again and again."""
    return source.query(lat, lon, width_m, height_m)


def preview_key(req, style):
    def geometric(v):
        if isinstance(v, dict):
            return {k: geometric(x) for k, x in v.items() if k not in COSMETIC}
        return float(v) if isinstance(v, int) else v  # 18 and 18.0 are the same
    layers = dict(style["layers"])
    # of the label, only the room it takes; the text is added to the finished map
    layers["label"] = {k: layers["label"][k] for k in ("position", "size")} if has_label(style) else None
    return json.dumps([req.lat, req.lon, req.width_m, req.size_w, req.size_h,
                       geometric({"layers": layers} | {k: style[k] for k in ("fabric", "generalization")})], sort_keys=True)


def preview_geometry(req, style, height_m):
    """The generalized map for the live preview; the browser draws the stitches on it,
    so colors, spacings and the like do not need a new request. Without the label."""
    data = section_data(req.lat, req.lon, req.width_m, height_m, int(time.time() // 3600))
    plain = generalize(data, req.width_m, req.size_w, req.size_h, style, with_label=False)

    def coords(line):
        return [[round(x, 2), round(y, 2)] for x, y in line.coords]

    def area(p):  # [path, radius of the largest circle inside: how many contour lines fit]
        return [path_d_poly(p), round(shapely.maximum_inscribed_circle(p, tolerance=0.3).length, 1)]

    return {"lines": {k: [coords(l) for l in v] for k, v in plain["lines"].items()},
            "areas": {k: [area(p) for p in v] for k, v in plain["areas"].items()},
            "frame": [coords(l) for l in (plain["frame"] and plain["frame"].exterior, plain["panel_border"])
                      if l is not None]}


def preview_label(req, style):
    if not has_label(style):
        return None
    label = label_item(style, label_panel(req.size_w, req.size_h, style), quick=True)
    return label["preview"].replace(label["color"], "currentColor")


def embroidery_stats(path):
    pattern = pyembroidery.read(str(path))
    c = collections.Counter(s[2] & pyembroidery.COMMAND_MASK for s in pattern.stitches)
    minx, miny, maxx, maxy = pattern.extends()
    stitches, trims = c[pyembroidery.STITCH], c[pyembroidery.TRIM]
    colors = max(1, len(pattern.threadlist))
    seconds = stitches / STITCHES_PER_MIN * 60 + trims * SECONDS_PER_TRIM + (colors - 1) * SECONDS_PER_COLOR_CHANGE
    return {"stitches": stitches, "trims": trims, "jumps": c[pyembroidery.JUMP], "colors": colors,
            "threads": [t.hex_color() for t in pattern.threadlist],
            "width_mm": round((maxx - minx) / 10, 1), "height_mm": round((maxy - miny) / 10, 1),
            "minutes": math.ceil(seconds / 60)}


def run_inkstitch_parallel(svg, emb, png, fmt):
    """Compute the embroidery file and the preview in parallel."""
    procs = []
    for out, ext, params in ((emb, "output", {"format": fmt}), (png, "png_realistic", {"dpi": 200})):
        f = open(out, "wb")
        procs.append((subprocess.Popen(inkstitch_cmd(svg, ext, **params), stdout=f, stderr=subprocess.PIPE), f, out))
    errors = []
    for p, f, out in procs:
        _, err = p.communicate()
        f.close()
        if p.returncode != 0 or out.stat().st_size == 0 or b"Traceback" in err:
            errors.append(err.decode(errors="replace").strip()[-800:])
    if errors:
        raise RuntimeError("Ink/Stitch: " + errors[0])


def process(job):
    r = job.req
    job.dir.mkdir(parents=True, exist_ok=True)
    map_w, map_h = map_size(r.size_w, r.size_h, job.style)
    height_m = r.width_m * map_h / map_w

    job.status = "loading"
    t0 = time.time()
    data = source.query(r.lat, r.lon, r.width_m, height_m)
    job.data_source = data["source"] | {"seconds": round(time.time() - t0, 1)}

    job.inkstitch = inkstitch_version()
    meta = {
        "title": f"osm2stitch {r.lat:.6f}, {r.lon:.6f}",
        "date": time.strftime("%Y-%m-%d"),
        "source": OSM_SOURCE,
        "rights": OSM_RIGHTS,
        "description": f"Section: {r.width_m:.0f} m x {height_m:.0f} m, size {r.size_w:.0f} x {r.size_h:.0f} mm"
                       + (f" (map {map_w:.0f} x {map_h:.0f} mm)" if has_label(job.style) else "") + "\n"
                       f"Style: {job.style['name']}\n"
                       f"Ink/Stitch: {job.inkstitch}\n"
                       f"Data: {job.data_source['name']}, as of {job.data_source.get('timestamp') or '?'}",
    }
    emb = job.dir / f"map.{r.format}"
    png = job.dir / "preview.png"
    margin = edge_margin(job.style)
    for _ in range(3):
        job.status = "geometry"
        t0 = time.time()
        layers, stats, plain = build(data, r.width_m, r.size_w, r.size_h, job.style, margin)
        write_svg(job.dir / "map.svg", layers, r.size_w, r.size_h, meta, job.style["fabric"]["color"])
        write_plain_svg(job.dir / "map_plain.svg", plain, job.style, r.size_w, r.size_h, meta)
        write_preview_svg(job.dir / "quickview.svg", layers, r.size_w, r.size_h, job.style["fabric"]["color"])
        (job.dir / "style.json").write_text(json.dumps(job.style, ensure_ascii=False, indent=2))
        job.geometry = {"objects": stats, "seconds": round(time.time() - t0, 1)}
        lab = plain["label"]
        if lab and lab["scale"] < lab["min_scale"] * 0.98:
            job.warnings = [f"The label text is only {lab['scale'] * 100:.0f} % of its font's size, smaller than the "
                            f"font is made for ({lab['min_scale'] * 100:.0f} %): use shorter lines, a larger panel "
                            "or a smaller font."]
        job.files.update(svg="map.svg", plain_svg="map_plain.svg", preview_svg="quickview.svg")

        job.status = "inkstitch"
        t0 = time.time()
        try:
            run_inkstitch_parallel(job.dir / "map.svg", emb, png, r.format)
        except RuntimeError:
            # Ink/Stitch occasionally fails on spiral contour fills -> retry without spirals
            if not strip_spirals(layers):
                raise
            write_svg(job.dir / "map.svg", layers, r.size_w, r.size_h, meta, job.style["fabric"]["color"])
            run_inkstitch_parallel(job.dir / "map.svg", emb, png, r.format)
        # the machine rejects files larger than the hoop: if stitches still protrude
        # (e.g. wide satins at an angle to the edge), shrink the frame and redo
        st = embroidery_stats(emb)
        over = max(st["width_mm"] - r.size_w, st["height_mm"] - r.size_h)
        if over <= 0:
            break
        margin += over / 2 + 0.2
    job.files.update(embroidery=emb.name, png=png.name)
    job.result = embroidery_stats(emb) | {"seconds": round(time.time() - t0, 1), "inkstitch": job.inkstitch}

    readme = (
        "osm2stitch\n==========\n\n"
        f"Center:     {r.lat:.6f}, {r.lon:.6f}\n"
        f"Section:    {r.width_m:.0f} m x {height_m:.0f} m\n"
        f"Size:       {r.size_w:.0f} x {r.size_h:.0f} mm"
        + (f", map {map_w:.0f} x {map_h:.0f} mm" if has_label(job.style) else "")
        + f"  (1 mm = {r.width_m / map_w:.1f} m)\n"
        f"Style:      {job.style['name']} (settings in style.json)\n"
        f"Stitches:   {job.result['stitches']}, trims: {job.result['trims']}, "
        f"approx. {job.result['minutes']} min\n"
        f"Threads (in stitching order): {', '.join(job.result['threads'])}\n"
        f"Ink/Stitch: {job.inkstitch}\n\n"
        "map.svg        Ink/Stitch file as stitched (with stitch parameters and travel paths)\n"
        "map_plain.svg  plain generalized map: one layer per map layer, lines as centerlines,\n"
        "               no Ink/Stitch parameters – for your own edits in Inkscape\n\n"
        f"{OSM_RIGHTS}\n"
        f"Data source: {job.data_source['name']}, as of {job.data_source.get('timestamp') or '?'}\n"
    )
    (job.dir / "README.txt").write_text(readme)
    with zipfile.ZipFile(job.dir / "osm2stitch.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for name in (emb.name, "map.svg", "map_plain.svg", png.name, "style.json", "README.txt"):
            z.write(job.dir / name, name)
    job.files["zip"] = "osm2stitch.zip"
    job.status = "done"


def worker(small_only=False):
    while True:
        job = pending.get(small_only)
        try:
            process(job)
        except SourceError as e:
            job.status, job.error = "error", f"Could not load map data: {e}"
        except LetteringError as e:
            job.status, job.error = "error", f"Label: {e}"
        except Exception as e:
            traceback.print_exc()
            job.status, job.error = "error", str(e)
        try:
            job.save()
        except OSError:
            traceback.print_exc()


@app.get("/")
def home():
    return FileResponse(ROOT / "web" / "index.html")


@app.get("/logo.{fmt}")
def logo(fmt: str):
    """The OSM logo as embroidery file, pre-generated by logo.py."""
    path = ROOT / "web" / "logo" / f"osm_logo.{fmt}"
    if fmt not in FORMATS or not path.exists():
        raise HTTPException(404, "Not found")
    return FileResponse(path, filename=f"osm_logo.{fmt}")


@app.get("/api/info")
def info():
    return {"bounds": source.bounds, "source": source.describe(), "formats": FORMATS,
            "estimate": {"stitches_per_min": STITCHES_PER_MIN, "seconds_per_trim": SECONDS_PER_TRIM}}


@app.get("/api/styles")
def styles():
    """Presets and schema for the style editor."""
    return {"presets": list_presets(), "layers": list(LAYERS),
            "types": {name: layer_type(name) for name in LAYERS},
            "stitches": STITCHES, "ranges": RANGES, "routing": list(ROUTING),
            "fonts": [{"id": f["id"], "name": f["name"]} for f in available_fonts()], "positions": LABEL_POSITIONS}


def existing_job(req):
    """A waiting, running or recent job with exactly this request, so a link opened by
    many people (or a request repeated on a bad connection) is computed only once."""
    for job in reversed(jobs.values()):
        if time.time() - job.created > REUSE_S:
            break
        if job.req == req and job.status != "error" and (job.status != "done" or (job.dir / "job.json").exists()):
            return job
    return None


def checked(req):
    """(style, real-world height of the map in m), or a 400 response."""
    try:
        style = load_style(req.style, req.overrides)
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(400, f"Invalid style: {e}")
    try:
        map_w, map_h = map_size(req.size_w, req.size_h, style)
    except ValueError as e:
        raise HTTPException(400, str(e))
    height_m = req.width_m * map_h / map_w
    if not source.covers(bbox_around(req.lat, req.lon, req.width_m, height_m)):
        raise HTTPException(400, "The section lies (partly) outside the available OSM data.")
    return style, height_m


def precompute_links():
    """Keeps the previews of the short links ready, so they open at once."""
    while True:
        for path in sorted(LINKS_DIR.glob("*.json")):
            try:
                preview(JobRequest(**json.loads(path.read_text())), refresh=True)
            except Exception:
                traceback.print_exc()
        time.sleep(REUSE_S / 2)


@app.post("/api/preview")
def preview_response(req: JobRequest):
    body = preview(req)
    try:
        label = json.dumps(preview_label(req, checked(req)[0])).encode()
    except LetteringError as e:
        raise HTTPException(400, f"Label: {e}")
    return Response(body[:-1] + b',"label":' + label + b"}", media_type="application/json")


def preview(req, refresh=False):
    style, height_m = checked(req)
    key = preview_key(req, style)
    computed, body = previews.get(key, (0, None))
    if body and not refresh and time.time() - computed < REUSE_S:
        return body
    # a few at a time; whoever waited for the same section gets it from the cache
    if not preview_slots.acquire(timeout=25):
        raise HTTPException(503, "The server is busy")
    try:
        computed, body = previews.get(key, (0, None))
        if body is None or refresh or time.time() - computed >= REUSE_S:
            body = json.dumps(preview_geometry(req, style, height_m), separators=(",", ":")).encode()
            previews[key] = time.time(), body
            while len(previews) > PREVIEWS:
                previews.popitem(last=False)
    except SourceError as e:
        raise HTTPException(502, f"Could not load map data: {e}")
    finally:
        preview_slots.release()
    return body


@app.post("/api/jobs")
def create_job(req: JobRequest):
    if req.format not in FORMATS:
        raise HTTPException(400, f"Unknown format: {req.format}")
    style, _ = checked(req)
    with jobs_lock:
        job = existing_job(req)
        if job is None:
            job = Job(req, style)
            jobs[job.id] = job
            pending.put(job)
    return job.public(pending.position(job))


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    if not re.fullmatch(r"[0-9a-f]{10}", job_id):
        raise HTTPException(404, "Unknown job")
    if job_id not in jobs:  # finished before the last restart?
        saved = JOBS_DIR / job_id / "job.json"
        if not saved.exists():
            raise HTTPException(404, "Unknown or expired job")
        return json.loads(saved.read_text())
    job = jobs[job_id]
    return job.public(pending.position(job))


@app.get("/{name}")
def short_link(name: str):
    """links/<name>.json as a permalink; zoom 0 lets the page fit the frame to the screen."""
    path = LINKS_DIR / f"{name}.json"
    if not re.fullmatch(r"[a-z0-9-]+", name) or not path.exists():
        raise HTTPException(404, "Not found")
    r = JobRequest(**json.loads(path.read_text()))
    s = base64.urlsafe_b64encode(json.dumps(r.overrides, separators=(",", ":")).encode()).decode().rstrip("=")
    query = urllib.parse.urlencode({"w": f"{r.width_m:g}", "size": f"{r.size_w:g}x{r.size_h:g}",
                                    "f": r.format, "p": r.style, "s": s, "v": "stitches"})
    # relative, so it also works below a path prefix such as /stitching/
    return RedirectResponse(f"./#map=0/{r.lat}/{r.lon}&{query}", headers={"Cache-Control": "no-cache"})


def main():
    global source
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=("auto", "postpass", "local"), default="auto",
                    help="auto = Postpass, local index if Postpass fails (if present)")
    ap.add_argument("--db", default=str(ROOT / "data" / "berlin.sqlite"), help="index built by osmindex.py")
    ap.add_argument("--cache-dir", default=str(ROOT / "data" / "cache" / "postpass"))
    ap.add_argument("--cache-hours", type=float, default=24, help="how long Postpass responses stay valid")
    ap.add_argument("--small-lane", action="store_true",
                    help="second worker for small jobs, which then never wait for a large one "
                         "(needs about 1 GB more memory)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    local = Index(args.db) if args.source != "postpass" and Path(args.db).exists() else None
    if args.source == "local":
        if local is None:
            raise SystemExit(f"Local index missing: {args.db} (build it with osmindex.py)")
        source = local
    else:
        source = PostpassSource(args.cache_dir, ttl_hours=args.cache_hours)
        if local is not None:
            source = FallbackSource(source, local)
    JOBS_DIR.mkdir(exist_ok=True)
    app.mount("/files", StaticFiles(directory=JOBS_DIR), name="files")
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=precompute_links, daemon=True).start()
    if args.small_lane:
        threading.Thread(target=worker, args=(True,), daemon=True).start()
    print(f"Data source: {source.describe()}")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
