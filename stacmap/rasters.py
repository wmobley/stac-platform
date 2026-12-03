"""Pure builders for *raster* Collections: externally hosted COGs registered as STAC
Items without copying the files.

The first consumer is Texas Terrain (one 1 m DTM per county on Corral), but nothing
here knows about counties or Corral. A specs file (see
:mod:`stacmap.register_rasters`) names a Collection and its Items; each Item lists
its assets by absolute href and names one of them ``primary``. The registrar reads
the primary raster's header (:mod:`stacmap.raster_headers`) and hands the result to
:func:`build_raster_item`, which fills the Projection and Raster extension fields
from it. Everything else on the Item comes from the specs.

No I/O, no network — easily unit-tested.
"""

from __future__ import annotations

from typing import Any

from .assets import COG_MEDIA_TYPE, JSON_MEDIA_TYPE
from .stac import RASTER_EXT, STAC_VERSION, bbox_to_geometry, union_bbox

#: Projection extension v2: ``proj:code`` only. Its schema closes the field set
#: (``additionalProperties: false``), so the v1 ``proj:epsg`` is deliberately not
#: emitted beside it; mixing the two fails strict validation.
PROJ_EXT = "https://stac-extensions.github.io/projection/v2.0.0/schema.json"
ITEM_ASSETS_EXT = "https://stac-extensions.github.io/item-assets/v1.0.0/schema.json"

#: Media types guessed from the href when the specs do not say.
_EXT_MEDIA_TYPE = {
    ".tif": COG_MEDIA_TYPE,
    ".tiff": COG_MEDIA_TYPE,
    ".json": JSON_MEDIA_TYPE,
    ".geojson": "application/geo+json",
    ".vrt": "application/xml",
    ".pmtiles": "application/vnd.pmtiles",
}


def _prune(d: dict[str, Any]) -> dict[str, Any]:
    """Drop keys whose value is None or an empty list/dict/string (keep 0/False)."""
    return {k: v for k, v in d.items() if not (v is None or v == [] or v == {} or v == "")}


def _media_type_for(href: str) -> str:
    lower = href.lower().split("?", 1)[0]
    for ext, media in _EXT_MEDIA_TYPE.items():
        if lower.endswith(ext):
            return media
    return "application/octet-stream"


def _merge(base: dict[str, Any] | None, over: dict[str, Any] | None) -> dict[str, Any]:
    """Shallow merge with ``over`` winning; lists/dicts are copied, not shared."""
    out: dict[str, Any] = {}
    for src in (base or {}), (over or {}):
        for k, v in src.items():
            out[k] = list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
    return out


def _temporal_props(spec: dict[str, Any]) -> dict[str, Any]:
    """Either {datetime} or {datetime: null, start_datetime, end_datetime}.

    STAC requires one of them. ``updated`` is the fallback for ``datetime`` because a
    delivered product with no acquisition span still has a build time.
    """
    start, end = spec.get("start_datetime"), spec.get("end_datetime")
    if start and end:
        return {"datetime": None, "start_datetime": start, "end_datetime": end}
    dt = spec.get("datetime") or spec.get("updated") or spec.get("created")
    if not dt:
        raise ValueError(f"item {spec.get('id')!r}: needs datetime, or start_datetime + end_datetime, or updated")
    return {"datetime": dt}


def _gsd_from_header(header: dict[str, Any]) -> float | None:
    res = header.get("res")
    if not res or len(res) != 2:
        return None
    rx, ry = abs(float(res[0])), abs(float(res[1]))
    return round((rx + ry) / 2.0, 6)


def primary_asset_key(spec: dict[str, Any]) -> str:
    """The asset whose header stands for the Item: ``primary`` if given, else ``dtm``
    if present, else the first asset."""
    assets = spec.get("assets") or {}
    if not assets:
        raise ValueError(f"item {spec.get('id')!r}: no assets")
    primary = spec.get("primary") or ("dtm" if "dtm" in assets else next(iter(assets)))
    if primary not in assets:
        raise ValueError(f"item {spec.get('id')!r}: primary asset {primary!r} is not among its assets")
    return primary


def _primary_band(header: dict[str, Any]) -> dict[str, Any]:
    """The raster:bands entry the header can vouch for (dtype, nodata, resolution)."""
    band = _prune({
        "data_type": header.get("dtype"),
        "nodata": header.get("nodata"),
        "spatial_resolution": _gsd_from_header(header),
    })
    return band


def _build_assets(
    spec_assets: dict[str, Any],
    defaults: dict[str, Any],
    primary: str,
    header: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = {}
    for key, spec_asset in spec_assets.items():
        merged = _merge(defaults.get(key), spec_asset)
        href = merged.get("href")
        if not href:
            raise ValueError(f"asset {key!r} has no href")
        asset: dict[str, Any] = {"href": href}
        asset["type"] = merged.get("type") or _media_type_for(href)
        asset["roles"] = merged.get("roles") or ["data"]
        asset["title"] = merged.get("title") or key
        if merged.get("description"):
            asset["description"] = merged["description"]
        bands = merged.get("raster:bands")
        if key == primary:
            # The header is authoritative for what it measured (dtype, nodata,
            # resolution) and overrides the specs; the specs add what a file cannot
            # say, such as the unit.
            first = dict(bands[0]) if bands else {}
            first.update(_primary_band(header))
            bands = [first] + list(bands[1:] if bands else [])
        if bands:
            asset["raster:bands"] = bands
        for extra in ("file:size", "file:checksum"):
            if merged.get(extra) is not None:
                asset[extra] = merged[extra]
        assets[key] = asset
    return assets


def build_raster_item(
    spec: dict[str, Any],
    header: dict[str, Any],
    *,
    collection_id: str,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a STAC Item for an externally hosted raster product.

    ``spec`` (author-facing): ``id`` (required), ``assets`` (required; key -> {href,
    roles?, type?, title?, raster:bands?}), ``primary`` (asset key whose header was
    read; default ``"dtm"`` if present, else the first asset), ``title``,
    ``description``, ``properties`` (free-form, e.g. ``terrain:vertical_datum``),
    ``start_datetime``/``end_datetime`` or ``datetime``, ``created``, ``updated``,
    ``links`` (e.g. a ``describedby`` link), ``gsd``.

    ``header`` (from :func:`stacmap.raster_headers.read_raster_header`): ``bbox``
    (EPSG:4326 [w,s,e,n]), ``code`` (``"EPSG:6343"`` or None), ``epsg``,
    ``shape`` ([rows, cols]), ``transform`` (9 floats, row-major 3x3), ``bbox_native``,
    ``dtype``, ``nodata``, ``res`` ([x, y]).

    ``defaults`` (from the specs file's ``defaults`` block): ``properties`` merged
    under the item's own, and per-asset-key dicts merged under each asset.
    """
    defaults = defaults or {}
    item_id = spec["id"]
    spec_assets = spec.get("assets") or {}
    primary = primary_asset_key(spec)
    bbox = header.get("bbox")
    if not bbox or len(bbox) != 4:
        raise ValueError(f"item {item_id!r}: header has no EPSG:4326 bbox")

    properties: dict[str, Any] = _merge(defaults.get("properties"), spec.get("properties"))
    properties.update(_temporal_props(spec))
    for key in ("title", "description", "created", "updated"):
        if spec.get(key):
            properties[key] = spec[key]
    properties["title"] = properties.get("title") or item_id

    proj = _prune({
        "proj:shape": header.get("shape"),
        "proj:transform": header.get("transform"),
        "proj:bbox": header.get("bbox_native"),
    })
    # A header without an authority code (another reader may allow it; ours does
    # not) still declares a null code: projection v2 allows null and it tells a
    # client "unknown" rather than "not declared".
    proj["proj:code"] = header.get("code") or None
    properties.update(proj)
    gsd = spec.get("gsd") or properties.get("gsd") or _gsd_from_header(header)
    if gsd is not None:
        properties["gsd"] = gsd

    assets = _build_assets(spec_assets, defaults.get("assets") or {}, primary, header)

    extensions = [PROJ_EXT]
    if any("raster:bands" in a for a in assets.values()):
        extensions.append(RASTER_EXT)

    return {
        "type": "Feature",
        "stac_version": STAC_VERSION,
        "stac_extensions": extensions,
        "id": item_id,
        "collection": collection_id,
        "geometry": bbox_to_geometry(bbox),
        "bbox": [float(v) for v in bbox],
        "properties": properties,
        "assets": assets,
        "links": list(spec.get("links") or []),
    }


def _item_interval(item: dict[str, Any]) -> tuple[str | None, str | None]:
    p = item.get("properties") or {}
    start = p.get("start_datetime") or p.get("datetime")
    end = p.get("end_datetime") or p.get("datetime")
    return start, end


def collection_extent(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Spatial and temporal extent of a Collection from its member Items."""
    boxes = [list(i["bbox"]) for i in items if i.get("bbox")]
    starts = [s for s, _ in (_item_interval(i) for i in items) if s]
    ends = [e for _, e in (_item_interval(i) for i in items) if e]
    return {
        "spatial": {"bbox": [union_bbox(boxes)]},
        "temporal": {"interval": [[min(starts) if starts else None, max(ends) if ends else None]]},
    }


def build_raster_collection(spec: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the Collection document from the specs' ``collection`` block plus the
    extent and ``proj:code`` summary observed on its Items.

    Passed through from ``spec`` when present: ``title``, ``description``,
    ``license``, ``keywords``, ``providers``, ``item_assets``, ``summaries``,
    ``assets`` (collection-level, e.g. a statewide VRT), ``links``.
    """
    collection_id = spec["id"]
    summaries = dict(spec.get("summaries") or {})
    codes = sorted({(i.get("properties") or {}).get("proj:code") for i in items} - {None})
    if codes:
        summaries["proj:code"] = codes
    extensions = list(spec.get("stac_extensions") or [])
    if spec.get("item_assets") and ITEM_ASSETS_EXT not in extensions:
        extensions.append(ITEM_ASSETS_EXT)
    doc: dict[str, Any] = {
        "type": "Collection",
        "stac_version": STAC_VERSION,
        "stac_extensions": extensions,
        "id": collection_id,
        "title": spec.get("title") or collection_id,
        "description": spec.get("description") or f"STAC collection {collection_id}",
        "license": spec.get("license") or "proprietary",
        "keywords": list(spec.get("keywords") or []),
        "providers": list(spec.get("providers") or []),
        "extent": collection_extent(items) if items else {
            "spatial": {"bbox": [[-180.0, -90.0, 180.0, 90.0]]},
            "temporal": {"interval": [[None, None]]},
        },
        "summaries": summaries,
        "item_assets": dict(spec.get("item_assets") or {}),
        "assets": dict(spec.get("assets") or {}),
        "links": list(spec.get("links") or []),
    }
    return _prune(doc) | {"links": doc["links"]}  # links may legitimately be empty
