"""Tests for the Texas Terrain adapter (datasets/texas-terrain/build_specs.py):
delivery-JSON validation, item spec shape, and the refusal paths.

Run: `python -m pytest tests/test_texas_terrain_specs.py -q`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("build_specs", ROOT / "datasets" / "texas-terrain" / "build_specs.py")
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)

DELIVERY = {
    "kerr": {"state": "lattice", "in_flight": False, "run_id": 453,
             "finished_at": "2026-10-02T18:05:55+00:00", "profile": "buildings-in", "stage": None,
             "tiles": {"lo": "built", "mid": "built", "hi": "built"}},
    "de_witt": {"state": "lattice", "in_flight": False, "run_id": 181,
                "finished_at": "2026-08-29T16:42:09+00:00", "profile": "buildings-in", "stage": None,
                "tiles": {}},
    "pending": {"state": "queued", "in_flight": True, "run_id": None,
                "finished_at": None, "profile": "buildings-in", "stage": "compose", "tiles": {}},
    # being rebuilt, but its last finished files are still on Corral: stays registered
    "mclennan": {"state": "lattice", "in_flight": True, "run_id": 120,
                 "finished_at": "2026-08-20T10:00:00+00:00", "profile": "buildings-in", "stage": "compose",
                 "tiles": {}},
}

PROVENANCE = {
    "county": "Kerr", "product": "buildings-in", "run_id": 453,
    "stack": [
        {"index": 1, "dirname": "usgs-2018-70cm-lower-colorado-san-bernard", "year": 2018},
        {"index": 2, "dirname": "usgs-2019-70cm-hurricane", "year": 2019},
        {"index": 3, "dirname": "stratmap-2011-50cm-blanco-kendall-kerr"},  # no year field -> from name
        # the portal lists every survey once per variant (bare-earth, buildings-in)
        {"index": 4, "dirname": "usgs-2019-70cm-hurricane", "year": 2019, "variant": "buildings-in"},
    ],
}


def test_validate_delivery_accepts_the_known_shape_and_names_the_bad_county():
    assert B.validate_delivery(DELIVERY) is DELIVERY
    with pytest.raises(B.DeliveryFormatError, match="kerr: missing keys"):
        B.validate_delivery({"kerr": {"state": "lattice"}})
    with pytest.raises(B.DeliveryFormatError, match="unexpected county key"):
        B.validate_delivery({"Kerr County": DELIVERY["kerr"]})
    with pytest.raises(B.DeliveryFormatError):
        B.validate_delivery([])
    with pytest.raises(B.DeliveryFormatError, match="run_id"):
        B.validate_delivery({"kerr": dict(DELIVERY["kerr"], run_id="453")})


def test_only_finished_counties_are_delivered():
    assert B.delivered_counties(DELIVERY) == ["de_witt", "kerr", "mclennan"]  # in_flight kept, unfinished dropped


def test_item_spec_shape_and_acquisition_span():
    spec = B.build_item_spec("kerr", DELIVERY["kerr"], PROVENANCE)
    assert spec["id"] == "kerr"
    assert spec["title"] == "Kerr County, Texas: 1 m DTM (buildings-in)"
    assert spec["primary"] == "dtm"
    assert spec["created"] == spec["updated"] == "2026-10-02T18:05:55Z"
    assert spec["start_datetime"] == "2011-01-01T00:00:00Z"
    assert spec["end_datetime"] == "2019-12-31T23:59:59Z"
    assert spec["properties"]["texas_terrain:run_id"] == 453
    assert spec["properties"]["terrain:surface"] == "buildings-in"
    assert spec["properties"]["texas_terrain:surveys"] == [
        "usgs-2018-70cm-lower-colorado-san-bernard", "usgs-2019-70cm-hurricane",
        "stratmap-2011-50cm-blanco-kendall-kerr",
    ]  # deduplicated across variants, order kept
    assert spec["assets"]["dtm"]["href"] == "https://web.corral.tacc.utexas.edu/texas_terrain/kerr/kerr_dtm_1m.tif"
    assert spec["assets"]["provenance_key"]["href"].endswith("/kerr/kerr_provenance.json")
    assert set(spec["assets"]) == {"dtm", "hillshade", "provenance", "provenance_key"}
    assert spec["links"][0]["rel"] == "describedby"


def test_item_spec_without_provenance_has_no_span_and_county_names_are_humanised():
    spec = B.build_item_spec("de_witt", DELIVERY["de_witt"], None)
    assert "start_datetime" not in spec
    assert spec["title"].startswith("De Witt County")
    assert spec["assets"]["dtm"]["href"].endswith("/de_witt/de_witt_dtm_1m.tif")
    assert B.county_name("mclennan") == "McLennan"
    assert B.county_name("mcmullen") == "McMullen"
    assert B.county_name("fort_bend") == "Fort Bend"


def test_build_specs_merges_collection_json_and_refuses_unreachable_assets(tmp_path):
    collection_json = tmp_path / "collection.json"
    collection_json.write_text(json.dumps({"collection": {"id": "texas-terrain-1m"}, "defaults": {"properties": {"gsd": 1.0}}}))

    def ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("_provenance.json") and request.method == "GET":
            return httpx.Response(200, json=PROVENANCE)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(ok)) as client:
        specs = B.build_specs(collection_json=collection_json, delivery=DELIVERY, client=client, log=lambda *_: None)
    assert specs["collection"]["id"] == "texas-terrain-1m"
    assert specs["defaults"] == {"properties": {"gsd": 1.0}}
    assert [i["id"] for i in specs["items"]] == ["de_witt", "kerr", "mclennan"]
    assert specs["items"][1]["start_datetime"] == "2011-01-01T00:00:00Z"

    def missing_hillshade(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD" and request.url.path.endswith("_hillshade_1m.tif"):
            return httpx.Response(404)
        return ok(request)

    with httpx.Client(transport=httpx.MockTransport(missing_hillshade)) as client:
        with pytest.raises(RuntimeError, match="unreachable assets"):
            B.build_specs(collection_json=collection_json, delivery=DELIVERY, client=client, log=lambda *_: None)

    with pytest.raises(ValueError, match="unknown counties"):
        B.build_specs(collection_json=collection_json, delivery=DELIVERY, client=None, only={"atlantis"})
