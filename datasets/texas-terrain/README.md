# Texas Terrain in STAC (`texas-terrain-1m`)

The per-county 1 m elevation model of Texas that TACC composes from public LiDAR for
Planet Texas 2050. The files stay where the Texas Terrain portal delivers them, on
Corral at `https://web.corral.tacc.utexas.edu/texas_terrain/<county>/`; this folder
only catalogues them, one STAC Item per county, so any STAC client (and WebODM's
terrain layer) can find the DTM for a bounding box.

| File | Role |
|------|------|
| `collection.json` | Hand-maintained Collection metadata (title, licence, providers, `item_assets`, statewide assets) and the per-asset / per-property `defaults` every Item inherits. |
| `build_specs.py` | Adapter: reads the portal's county delivery JSON and each county's provenance key, HEAD-checks the four assets per county on Corral, and writes `texas_terrain.json`. The only code that knows the portal's shape. |
| `texas_terrain.json` | Generated specs file consumed by `python -m stacmap.register_rasters`. Regenerate; do not hand-edit. |
| `register.sh` | `dry-run` / `trial <counties>` / `all` wrapper around the two steps. |
| `.headers.json` | Local cache of COG headers keyed by href + delivery stamp (safe to delete). |

## Sources

- Delivery status: `https://lidar.tacc.utexas.edu/lidar/json/county-delivery/`
  (object keyed by county slug: `state`, `in_flight`, `run_id`, `finished_at`,
  `profile`, `stage`, `tiles`). Only counties with `finished_at` and not `in_flight`
  are registered.
- Files per county: `<slug>_dtm_1m.tif`, `<slug>_hillshade_1m.tif`,
  `<slug>_provenance_1m.tif`, `<slug>_provenance.json`. The provenance key's
  `stack[].year` gives the Item's acquisition span (`start_datetime` /
  `end_datetime`); the portal's `finished_at` becomes `created` / `updated`.
- Neither source is a published contract. `build_specs.py` validates the delivery
  JSON and refuses to write specs when a county's assets are unreachable, so a
  layout change fails loudly instead of registering broken hrefs.

## What an Item looks like

Id = county slug (`kerr`). Properties: `proj:code` / `proj:epsg` / `proj:shape` /
`proj:transform` / `proj:bbox` read from the DTM header, `gsd` 1.0,
`terrain:vertical_datum` NAVD88, `terrain:vertical_unit` metre, `terrain:surface`
`buildings-in`, `texas_terrain:run_id`, `texas_terrain:county`,
`texas_terrain:surveys`. Assets: `dtm` (role `data`, float32, nodata -9999),
`hillshade` (`visual`), `provenance` and `provenance_key` (`metadata`). A
`describedby` link points at the county's portal page. The Collection carries the
keyword `dso:terrain-dem`; that is the discovery convention for terrain.

## Run it

```bash
# from stac-platform/, with requirements-api.txt installed (rasterio included)
export STAC_URL=https://stacapi.pods.portals.tapis.io/api/v1
datasets/texas-terrain/register.sh dry-run            # read-only: builds specs, reads 254 headers, prints the plan
export STAC_TOKEN=...                                  # or TAPIS_BASE_URL/TAPIS_USERNAME/TAPIS_PASSWORD
datasets/texas-terrain/register.sh trial kerr,kendall  # first real write, two counties, no pruning
datasets/texas-terrain/register.sh all                 # everything delivered; skips unchanged counties
```

Re-run `all` after the portal re-delivers counties. A county whose `finished_at`
did not change is skipped; one that was removed upstream is pruned, unless that
would remove more than 10 % of the collection (then pass `--force` to
`register_rasters` by hand after checking why).

## Adding another region

Copy this folder, write a `collection.json` with a new id and the `dso:terrain-dem`
keyword, and either write a small adapter like `build_specs.py` or author the
`items` list by hand (each needs `id`, `assets` with absolute hrefs, and a time:
`start_datetime`+`end_datetime`, `datetime`, or `updated`). Add the new id to
`bridge/cli.py: PROTECTED_COLLECTIONS`. No change to the registrar or to WebODM is
needed; the terrain layer discovers the collection by keyword.

## CKAN

One human-facing CKAN dataset (`texas-terrain-1m`) with link resources mirrors the
Collection: `python -m stacmap.register_external --specs datasets/texas-terrain/external_datasets.json`
(dry-run first; this is an external write).
