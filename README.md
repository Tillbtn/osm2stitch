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

- `map.svg` is the Ink/Stitch file exactly as stitched: stitch parameters, travel
  paths and stitch order.
- `map_plain.svg` is the generalized map before conversion to stitches: one
  Inkscape layer per map layer, roads and railways as centerlines with their
  stitched width, no Ink/Stitch parameters. Use it as a starting point for your
  own edits.

Both SVGs and the `README.txt` in the ZIP record the Ink/Stitch version used
(read from its `VERSION` file); Inkscape shows it under Document Properties ›
Metadata.
Jobs are processed one after another through a queue; results are stored in
`web_jobs/<id>/`.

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
   stitches, satins, grouped by color.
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

### Highlighted buildings

The layer `highlight` (off by default) stitches selected buildings as an area of
their own, e.g. the venue of an event in a signal color. Buildings are selected by
their OSM `name` or `short_name` (case-insensitive) in `names`:

    "highlight": {"enabled": true, "color": "#e01b24",
                  "names": ["Congress Center Hamburg", "B1", "B2"]}

Footways and service roads inside highlighted buildings (indoor passages, walkways
on the roof) are left out so they do not cut up the area. If the highlight shares
its color with the frame, it is stitched right before it, without an extra color
change.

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

16 numbered fields (92 × 92 mm) with variants of satin width and spacing,
junctions, a canal between satin roads, running stitch repeats and stitch
lengths, fills and contour fills. The parameters of each field are written to
`out/testpattern_legend.txt`.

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
| `app.py` | FastAPI server, queue, Ink/Stitch calls, statistics, ZIP |
| `web/index.html` | web interface (Leaflet map with frame, style editor, preview, downloads) |

## License

Code: [MIT](LICENSE). Map data © OpenStreetMap contributors,
[ODbL](https://www.openstreetmap.org/copyright).
