"""Unit tests for the pure raster Item / Collection builders.

Run: `python -m pytest tests/test_rasters.py -q`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stacmap import rasters as R
from stacmap.stac import RASTER_EXT

KERR_HEADER = {
    "bbox": [-99.6, 29.8, -98.9, 30.4],
    "bbox_native": [426979.0, 3294565.0, 507955.0, 3351234.0],
    "code": "EPSG:6343",
    "epsg": 6343,
    "shape": [56669, 80976],
    "transform": [1.0, 0.0, 426979.0, 0.0, -1.0, 3351234.0, 0.0, 0.0, 1.0],
    "res": [1.0, 1.0],
    "dtype": "float32",
    "nodata": -9999.0,
    "count": 1,
}

KERR_SPEC = {
    "id": "kerr",
    "title": "Kerr County, Texas: 1 m DTM (buildings-in)",
    "primary": "dtm",
    "start_datetime": "2011-01-01T00:00:00Z",
    "end_datetime": "2019-12-31T23:59:59Z",
    "created": "2026-10-02T18:05:55Z",
    "updated": "2026-10-02T18:05:55Z",
    "properties": {"terrain:surface": "buildings-in", "texas_terrain:run_id": 453},
    "assets": {
        "dtm": {"href": "https://corral.example/texas_terrain/kerr/kerr_dtm_1m.tif"},
        "hillshade": {"href": "https://corral.example/texas_terrain/kerr/kerr_hillshade_1m.tif"},
        "provenance_key": {"href": "https://corral.example/texas_terrain/kerr/kerr_provenance.json"},
    },
    "links": [{"rel": "describedby", "href": "https://portal.example/lidar/county/kerr/", "type": "text/html"}],
}

DEFAULTS = {
    "properties": {"terrain:vertical_datum": "NAVD88", "gsd": 1.0},
    "assets": {
        "dtm": {"roles": ["data"], "raster:bands": [{"unit": "metre"}]},
        "hillshade": {"roles": ["visual", "overlay"], "raster:bands": [{"data_type": "uint8"}]},
        "provenance_key": {"roles": ["metadata"]},
    },
}


def test_item_carries_projection_raster_and_temporal_fields():
    item = R.build_raster_item(KERR_SPEC, KERR_HEADER, collection_id="texas-terrain-1m", defaults=DEFAULTS)

    assert item["id"] == "kerr"
    assert item["collection"] == "texas-terrain-1m"
    assert item["bbox"] == KERR_HEADER["bbox"]
    assert item["geometry"]["type"] == "Polygon"
    assert R.PROJ_EXT in item["stac_extensions"]
    assert RASTER_EXT in item["stac_extensions"]

    p = item["properties"]
    assert p["datetime"] is None
    assert p["start_datetime"] == "2011-01-01T00:00:00Z"
    assert p["end_datetime"] == "2019-12-31T23:59:59Z"
    assert p["created"] == p["updated"] == "2026-10-02T18:05:55Z"
    assert p["proj:code"] == "EPSG:6343"
    assert "proj:epsg" not in p  # projection v2 closes the field set
    assert p["proj:shape"] == [56669, 80976]
    assert p["proj:transform"] == KERR_HEADER["transform"]
    assert p["proj:bbox"] == KERR_HEADER["bbox_native"]
    assert p["gsd"] == 1.0
    assert p["terrain:vertical_datum"] == "NAVD88"   # from defaults
    assert p["terrain:surface"] == "buildings-in"      # from the spec
    assert p["title"] == KERR_SPEC["title"]
    assert item["links"] == KERR_SPEC["links"]


def test_primary_asset_band_is_filled_from_the_header_and_merged_with_defaults():
    item = R.build_raster_item(KERR_SPEC, KERR_HEADER, collection_id="c", defaults=DEFAULTS)
    dtm = item["assets"]["dtm"]

    assert dtm["type"].startswith("image/tiff; application=geotiff")
    assert dtm["roles"] == ["data"]
    band = dtm["raster:bands"][0]
    assert band["unit"] == "metre"            # defaults
    assert band["data_type"] == "float32"      # header
    assert band["nodata"] == -9999.0           # header
    assert band["spatial_resolution"] == 1.0   # header

    hill = item["assets"]["hillshade"]
    assert hill["roles"] == ["visual", "overlay"]
    assert hill["raster:bands"] == [{"data_type": "uint8"}]  # not the primary: header not applied

    key = item["assets"]["provenance_key"]
    assert key["type"] == "application/json"
    assert key["roles"] == ["metadata"]


def test_header_overrides_what_the_specs_claim_about_the_primary_band():
    defaults = {"assets": {"dtm": {"raster:bands": [{"unit": "metre", "data_type": "float64", "nodata": 0}]}}}
    item = R.build_raster_item(KERR_SPEC, KERR_HEADER, collection_id="c", defaults=defaults)
    band = item["assets"]["dtm"]["raster:bands"][0]
    assert band == {"unit": "metre", "data_type": "float32", "nodata": -9999.0, "spatial_resolution": 1.0}


def test_item_falls_back_to_updated_for_datetime_and_requires_some_time():
    spec = {k: v for k, v in KERR_SPEC.items() if k not in ("start_datetime", "end_datetime")}
    item = R.build_raster_item(spec, KERR_HEADER, collection_id="c")
    assert item["properties"]["datetime"] == "2026-10-02T18:05:55Z"
    assert "start_datetime" not in item["properties"]

    bare = {"id": "x", "assets": {"dtm": {"href": "https://e/x.tif"}}}
    with pytest.raises(ValueError, match="datetime"):
        R.build_raster_item(bare, KERR_HEADER, collection_id="c")


def test_item_without_a_crs_declares_a_null_proj_code():
    header = dict(KERR_HEADER, code=None, epsg=None)
    item = R.build_raster_item(KERR_SPEC, header, collection_id="c")
    assert item["properties"]["proj:code"] is None
    assert "proj:epsg" not in item["properties"]


def test_item_rejects_unknown_primary_and_missing_bbox():
    with pytest.raises(ValueError, match="primary"):
        R.build_raster_item(dict(KERR_SPEC, primary="nope"), KERR_HEADER, collection_id="c")
    with pytest.raises(ValueError, match="bbox"):
        R.build_raster_item(KERR_SPEC, dict(KERR_HEADER, bbox=None), collection_id="c")


def test_collection_extent_and_proj_summary_come_from_items():
    kerr = R.build_raster_item(KERR_SPEC, KERR_HEADER, collection_id="c", defaults=DEFAULTS)
    west = R.build_raster_item(
        dict(KERR_SPEC, id="el_paso", start_datetime="2016-01-01T00:00:00Z", end_datetime="2016-12-31T23:59:59Z"),
        dict(KERR_HEADER, bbox=[-106.7, 31.6, -105.9, 32.1], code="EPSG:6342", epsg=6342),
        collection_id="c", defaults=DEFAULTS,
    )
    coll = R.build_raster_collection(
        {"id": "c", "title": "T", "license": "CC0-1.0", "keywords": ["dso:terrain-dem"],
         "item_assets": {"dtm": {"roles": ["data"]}}, "summaries": {"gsd": [1.0]}},
        [kerr, west],
    )
    assert coll["id"] == "c"
    assert coll["license"] == "CC0-1.0"
    assert coll["extent"]["spatial"]["bbox"] == [[-106.7, 29.8, -98.9, 32.1]]
    assert coll["extent"]["temporal"]["interval"] == [["2011-01-01T00:00:00Z", "2019-12-31T23:59:59Z"]]
    assert coll["summaries"]["proj:code"] == ["EPSG:6342", "EPSG:6343"]
    assert coll["summaries"]["gsd"] == [1.0]
    assert R.ITEM_ASSETS_EXT in coll["stac_extensions"]
    assert coll["keywords"] == ["dso:terrain-dem"]
    assert coll["links"] == []


def test_collection_without_items_is_world_extent():
    coll = R.build_raster_collection({"id": "empty"}, [])
    assert coll["extent"]["spatial"]["bbox"] == [[-180.0, -90.0, 180.0, 90.0]]
    assert coll["extent"]["temporal"]["interval"] == [[None, None]]
    assert "summaries" not in coll
