# osm2stitch

Turns OpenStreetMap data into embroidery files. The map is generalized and
converted into an SVG for [Ink/Stitch](https://inkstitch.org), which then
produces the embroidery file (PES, DST, JEF, …) and a realistic preview.

## Setup

    uv sync

Ink/Stitch must be installed in `~/.config/inkscape/extensions/inkstitch`; it is
called headless via `bin/inkstitch`.

## Web app

    uv run app.py                    # http://127.0.0.1:8000

Pick a section on the map, choose hoop size, scale and style, and download the
embroidery file, a plain SVG, or a ZIP with everything (embroidery file, both
SVGs, preview, style settings, attribution).

The view `Embroidery` shows a live preview inside the frame: the server generalizes
the map (`/api/preview`, without routing and Ink/Stitch), the browser draws the
stitches on it. Colors, stitch lengths, spacings and angles therefore change at once;
anything that affects the geometry, such as line widths or layers, is fetched again.
The section is chosen in the view `Map`; a new one takes several seconds. The map is
cached without the label, whose text is set directly from the glyphs of the font. The
previews of the short links in `links/` are computed ahead.
Once the embroidery file is created, Ink/Stitch's own simulation takes its place.

- `map.svg` is the Ink/Stitch file exactly as stitched: stitch parameters, travel
  paths and stitch order.
- `map_plain.svg` is the generalized map before conversion to stitches: one
  Inkscape layer per map layer, roads and railways as centerlines with their
  stitched width, no Ink/Stitch parameters. Use it as a starting point for your
  own edits.

Both SVGs and the `README.txt` in the ZIP record the Ink/Stitch version used
(read from its `VERSION` file); Inkscape shows it under Document Properties ›
Metadata.
Jobs are processed one after another through a queue, small ones (up to
130 × 100 mm) first; a large one is no longer overtaken after two minutes. With
`--small-lane`, a second worker takes only small jobs, so they never wait for a
large one; this needs about 1 GB more memory. A request identical to one of the
last 24 hours gets the existing result. Results are stored in `web_jobs/<id>/`.

`links/<name>.json` holds a job request (section, size, style changes) that opens
in the editor under the short address `/<name>`, e.g. `/40c3`.

## How a map is built

1. **Data:** one SQL query to Postpass (Geofabrik's public OSM PostGIS API),
   filtered to the tags that are used. Responses are cached with some margin in
   `data/cache/postpass/` (24 h by default), so style changes and small shifts
   need no new query.
2. **Classification:** roads by class, service roads (without parking aisles and
   drive-throughs), paths and footways (path, footway, cycleway, bridleway, steps;
   without sidewalks and crossings mapped as separate ways), railways, water,
   beaches, green areas
   (parks, gardens, playgrounds, forest, cemeteries, meadows, allotments, grass,
   grassland, heath, scrub, orchards) and buildings. The sea is not an OSM object;
   it is built from `natural=coastline` ways (water on their right-hand side),
   islands mapped as closed coastlines are cut out. Tunnels, covered and
   underground objects are skipped, except short passages (up to 100 m, e.g.
   under a wide bridge) that connect visible lines at both ends.
3. **Projection:** UTM via pyproj, scaled to mm on the fabric.
4. **Lines** (shapely): parallel lines of a class (dual carriageways, track
   bundles) are merged into one centerline via a Voronoi skeleton; lines running
   along a higher class are dropped; satin roads end at crossing satin roads and
   are split at sharp bends.
5. **Areas:** kept clear of lines, cleaned by morphological opening/closing,
   simplified, small parts and holes dropped; buildings merged into blocks.
6. **Stitch types** per layer from the style: satin, running stitch, track
   (rails with sleepers), tatami fill, contour fill (as a single spiral where
   possible) or outline.
7. **Routing** (networkx): all lines form a network; objects are ordered
   greedily, connected by travel paths over lines that are stitched over later,
   with a thread trim only where no such path exists. Order: areas, running
   stitches, satins, grouped by color, then the label, and the frame last,
   so nothing is stitched over it. Until then the frame serves as a travel path.
8. **Stitches:** the SVG with Ink/Stitch attributes is passed to the Ink/Stitch
   CLI, which computes the embroidery file and the preview in parallel.
   pyembroidery reads the result for stitch count, trims and estimated time.

## Styles

A style defines for each layer (major, tertiary and minor roads, railways,
service roads, paths, water, beaches, parks, buildings, highlighted buildings,
frame, label) whether and how
it is stitched and in which color, plus generalization and routing settings.
Defaults are in `style.py`, presets in `styles/*.json`, which only need to
contain the differences:

| Style | Description |
|---|---|
| `toner-water` | black, water as a blue fill (2 threads, default) |
| `toner` | single color, water as an open fill |
| `minimal` | roads and shorelines only |
| `colorful` | dark roads, blue water, sand beaches, green parks, grey buildings (5 threads) |

Routing `continuous` (default) connects as much as possible via travel paths;
`balanced` trims earlier.

### Paths over parks

Normally every line is cut out of the areas around it, so a park with many paths
falls apart into small fills, each ending with a thread trim. With `over_green`
on a line layer, its lines are stitched on top of parks instead: the park stays
one fill, and line pieces that run mostly over it get at least 3 repeats, as a
single running stitch would sink into the fill. Water, beaches and buildings are
still cut. For Planten un Blomen in Hamburg this halves the thread trims.

    "paths": {"over_green": true}

### Highlighted buildings

The layer `highlight` (off by default) stitches selected buildings as an area of
their own, e.g. the venue of an event in a signal color. Buildings are selected by
their OSM `name` or `short_name` (case-insensitive) in `names`:

    "highlight": {"enabled": true, "color": "#e01b24",
                  "names": ["Congress Center Hamburg", "B1", "B2"]}

Footways and service roads inside highlighted buildings (indoor passages, walkways
on the roof) are left out so they do not cut up the area. As areas come first and
the frame last, a highlight in the frame color costs an extra color change.

### Fabric color

`fabric.color` is not stitched. It is the background of the quick view and the
page color of `map.svg`, so Inkscape shows the design on the fabric and Ink/Stitch's
stitch preview is rendered on it.

### Label

The layer `label` (off by default) adds a text panel next to the map: `position`
`left`, `right`, `top` or `bottom`, `size` its width or height in mm. The embroidery
size stays the requested one, the map takes the rest, and the section width refers
to the map. The frame runs around both with a divider between them.

    "label": {"enabled": true, "text": "OSM\n@\n40C3", "font": "geneva_simple",
              "position": "right", "size": 65, "color": "#e01b24"}

The text is set with Ink/Stitch's embroidery fonts (satin lettering, see `FONTS` in
`lettering.py`) through its headless `batch_lettering` extension, one line at a
time, then centered and scaled to fill the panel (up to the font's maximum size).
Results are cached in `data/cache/lettering/`. `map_plain.svg` contains the text as
an Ink/Stitch lettering group, so Ink/Stitch's lettering tool can edit it.

## Test pattern

    uv run testpattern.py -o out/testpattern
    uv run testpattern.py -o out/testmuster --style samples/x/style.json --lang de

35 numbered fields (171 × 114 mm, for a 130 × 180 mm hoop, one thread): every
stitch type the styles offer, each in a few variants: satin (width, spacing, pull
compensation), track (width, sleeper spacing), running stitch (repeats, stitch
length), tatami (row spacing, underlay, angle), contour fill (row spacing) and
outline (repeats, stitch length on small buildings). The legend comes as text and
as an A4 page to print (HTML, and PDF if Playwright's Chromium is installed) with
a sketch at actual size, a table per stitch type and a column for notes. With
`--style`, thread and fabric colors come from that style, and the legend names the
layers that currently use each variant.

## Logo patch

    uv run logo_patch.py                       # 100 mm, PES -> out/logo_patch/
    uv run logo_patch.py --size 80 --format dst --forest kelly

The colored OSM logo (`data/Openstreetmap_logo.svg`) as a patch to cut out, in
threads from the 18-color Madeira Polyneon box. The drawing is translated rather
than traced: gradients, glass and shadows are left out. Each of the 16 facets of the
folded map has its own stitch angle (lit and shaded facets alternate at 20°/110°, so
the thread catches the light like folded paper). Upper areas are cut out of lower
ones with 0.3 mm overlap instead of being stitched on top. Forests are in the map's
thread at another angle by default (`--forest kelly` stitches them in dark green).
Lens ring, bevel, handle fittings, path and the binary digits (rebuilt as satin
glyphs) are satin columns, and a 3.2 mm satin border runs around the smoothed
outline. Besides the embroidery file, the output folder gets a README with the thread
order and two realistic previews (on black fabric, and cut out).

## Files

| File | Purpose |
|---|---|
| `osm2stitch.py` | generalization, stitch types, routing, SVG for Ink/Stitch and quick view |
| `style.py`, `styles/` | style schema, presets, validation |
| `lettering.py` | label text in Ink/Stitch fonts via `batch_lettering` |
| `sources.py` | data sources: Postpass with cache, optional local fallback |
| `osmindex.py` | PBF → SQLite/R-tree index for the local fallback |
| `extract.py` | PBF → JSON extract for `osm2stitch.py` on the command line |
| `testpattern.py` | test pattern with parameter variants |
| `logo.py` | one-color OSM logo (simple version) for download |
| `logo_patch.py`, `svgflat.py` | multi-color OSM logo patch; SVG drawing → shapely geometry |
| `app.py` | FastAPI server, queue, Ink/Stitch calls, statistics, ZIP |
| `web/index.html` | web interface (Leaflet map with frame, style editor, preview, downloads) |

## License

Code: [MIT](LICENSE). Map data © OpenStreetMap contributors,
[ODbL](https://www.openstreetmap.org/copyright).
