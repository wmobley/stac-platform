#!/usr/bin/env bash
#
# Register the Texas Terrain county DTMs as the `texas-terrain-1m` STAC collection.
#
#   1. build_specs.py reads the portal's county delivery JSON and each county's
#      provenance key, HEAD-checks every asset on Corral, and writes texas_terrain.json.
#   2. stacmap.register_rasters reads each DTM's header over HTTP and upserts the
#      Collection + Items via the STAC Transactions API.
#
# Prereqs: stac-platform installed with rasterio (pip install -r requirements-api.txt),
# and STAC_URL + STAC_TOKEN (or TAPIS_BASE_URL/TAPIS_USERNAME/TAPIS_PASSWORD to mint
# a JWT). A dry run needs STAC_URL only.
#
# Usage (from stac-platform/):
#   datasets/texas-terrain/register.sh dry-run                 # read-only preview, all counties
#   datasets/texas-terrain/register.sh trial kerr,kendall      # write two counties, no pruning
#   datasets/texas-terrain/register.sh all                     # write every delivered county

set -euo pipefail
cd "$(dirname "$0")/../.."          # stac-platform/
PY="${PYTHON:-python}"
MODE="${1:-dry-run}"
ONLY="${2:-}"
SPECS=datasets/texas-terrain/texas_terrain.json
CACHE=datasets/texas-terrain/.headers.json

echo "== build specs from the portal delivery JSON =="
if [ -n "$ONLY" ]; then
  $PY datasets/texas-terrain/build_specs.py --only "$ONLY"
else
  $PY datasets/texas-terrain/build_specs.py
fi

case "$MODE" in
  dry-run)
    echo "== dry run -> STAC (no writes) =="
    $PY -m stacmap.register_rasters --specs "$SPECS" --header-cache "$CACHE" --dry-run ;;
  trial)
    [ -n "$ONLY" ] || { echo "trial needs a county list, e.g. kerr,kendall" >&2; exit 2; }
    echo "== trial write of $ONLY -> STAC (no pruning) =="
    $PY -m stacmap.register_rasters --specs "$SPECS" --header-cache "$CACHE" --only "$ONLY" ;;
  all)
    echo "== full write -> STAC (skip unchanged, prune capped at 10 %) =="
    $PY -m stacmap.register_rasters --specs "$SPECS" --header-cache "$CACHE" --skip-unchanged ;;
  *)
    echo "unknown mode $MODE (dry-run | trial | all)" >&2; exit 2 ;;
esac
echo "done."
