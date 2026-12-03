"""Tests for the raster registrar orchestration (stubbed STAC API, stubbed headers).

Run: `python -m pytest tests/test_register_rasters.py -q`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stacmap import register_rasters as RR
from stacmap.raster_headers import HeaderCache
from stacmap.stac_client import StacClient

HEADER = {
    "bbox": [-99.6, 29.8, -98.9, 30.4], "bbox_native": [0.0, 0.0, 10.0, 10.0],
    "code": "EPSG:6343", "epsg": 6343, "shape": [10, 10],
    "transform": [1.0, 0.0, 0.0, 0.0, -1.0, 10.0, 0.0, 0.0, 1.0], "res": [1.0, 1.0],
    "dtype": "float32", "nodata": -9999.0, "count": 1,
}


def _spec(item_id: str, updated: str = "2026-10-02T18:05:55Z") -> dict:
    return {
        "id": item_id, "primary": "dtm", "updated": updated,
        "assets": {"dtm": {"href": f"https://corral.example/{item_id}/{item_id}_dtm_1m.tif"}},
    }


SPECS = {
    "collection": {"id": "texas-terrain-1m", "title": "Texas Terrain", "license": "CC0-1.0"},
    "defaults": {"properties": {"terrain:vertical_datum": "NAVD88"}},
    "items": [_spec("kerr"), _spec("kendall")],
}


class FakeStac:
    """Records writes; serves a configurable set of existing items."""

    def __init__(self, existing: list[dict] | None = None, collection_exists: bool | None = None):
        self.existing = existing or []
        self._exists = collection_exists if collection_exists is not None else bool(existing)
        self.calls: list[tuple[str, str]] = []
        self.collections: list[dict] = []
        self.deleted: list[str] = []

    def collection_exists(self, cid):
        return self._exists

    def list_items(self, cid):
        return list(self.existing)

    def upsert_item(self, cid, item):
        if not self._exists:  # pgstac: an Item needs its Collection first
            raise AssertionError(f"upsert of {item['id']} before collection {cid} exists")
        self.calls.append(("upsert", item["id"]))

    def ensure_collection(self, coll):
        self.calls.append(("ensure_collection", coll["id"]))
        self.collections.append(coll)
        self._exists = True

    def update_collection(self, coll):
        self.calls.append(("update_collection", coll["id"]))
        self.collections.append(coll)

    def delete_item(self, cid, iid):
        self.deleted.append(iid)
        return True

    def close(self):
        pass


def _reader(seen: list[str]):
    def read(href: str) -> dict:
        seen.append(href)
        return dict(HEADER)
    return read


def test_first_run_creates_collection_before_items_then_writes_back_the_extent():
    stac, seen = FakeStac(), []
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader(seen))

    assert result.registered == ["kerr", "kendall"]
    assert len(seen) == 2 and seen[0].endswith("kerr_dtm_1m.tif")
    assert stac.calls == [("ensure_collection", "texas-terrain-1m"), ("upsert", "kerr"), ("upsert", "kendall"),
                          ("update_collection", "texas-terrain-1m")]
    assert stac.collections[0]["extent"]["spatial"]["bbox"] == [[-180.0, -90.0, 180.0, 90.0]]  # placeholder
    coll = stac.collections[-1]
    assert coll["extent"]["spatial"]["bbox"] == [[-99.6, 29.8, -98.9, 30.4]]
    assert coll["summaries"]["proj:code"] == ["EPSG:6343"]
    assert result.items[0]["properties"]["terrain:vertical_datum"] == "NAVD88"


def test_register_updates_an_existing_collection_instead_of_creating():
    stac = FakeStac(existing=[{"id": "kerr", "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}}])
    RR.register(SPECS, stac_client=stac, header_reader=_reader([]))
    assert ("update_collection", "texas-terrain-1m") in stac.calls
    assert ("ensure_collection", "texas-terrain-1m") not in stac.calls


def test_dry_run_reads_headers_but_writes_nothing():
    stac, seen, lines = FakeStac(), [], []
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader(seen), dry_run=True, log=lines.append)
    assert len(seen) == 2
    assert stac.calls == [] and stac.collections == [] and stac.deleted == []
    assert result.dry_run and result.registered == ["kerr", "kendall"]
    assert any("would upsert texas-terrain-1m/kerr" in l for l in lines)
    assert any("would write collection" in l for l in lines)


def test_skip_unchanged_uses_stored_item_and_reads_no_header():
    stored = {"id": "kerr", "bbox": [-99.6, 29.8, -98.9, 30.4],
              "properties": {"updated": "2026-10-02T18:05:55Z", "datetime": "2026-10-02T18:05:55Z"},
              "assets": {"dtm": {"href": "https://corral.example/kerr/kerr_dtm_1m.tif"}}}
    stac, seen = FakeStac(existing=[stored]), []
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader(seen), skip_unchanged=True)

    assert result.skipped_unchanged == ["kerr"]
    assert result.registered == ["kendall"]
    assert len(seen) == 1 and seen[0].endswith("kendall_dtm_1m.tif")
    assert ("upsert", "kerr") not in stac.calls
    # the skipped item still counts toward the extent
    assert stac.collections[-1]["extent"]["spatial"]["bbox"] == [[-99.6, 29.8, -98.9, 30.4]]


def test_skip_unchanged_still_rewrites_when_properties_or_hrefs_moved():
    stored = {"id": "kerr", "bbox": [-99.6, 29.8, -98.9, 30.4],
              "properties": {"updated": "2026-10-02T18:05:55Z", "texas_terrain:run_id": 453},
              "assets": {"dtm": {"href": "https://corral.example/kerr/kerr_dtm_1m.tif"}}}
    same = dict(_spec("kerr"), properties={"texas_terrain:run_id": 453})
    assert RR._unchanged(stored, same)
    # same build stamp, different run id (a re-run that kept the timestamp) -> not unchanged
    assert not RR._unchanged(stored, dict(same, properties={"texas_terrain:run_id": 454}))
    # same stamp, file moved -> not unchanged
    moved = dict(same, assets={"dtm": {"href": "https://elsewhere.example/kerr_dtm_1m.tif"}})
    assert not RR._unchanged(stored, moved)
    # no stamp in the specs -> never skipped
    assert not RR._unchanged(stored, {k: v for k, v in same.items() if k != "updated"})


def test_header_cache_round_trips_and_skips_the_reader(tmp_path):
    path = tmp_path / "headers.json"
    cache = HeaderCache(path)
    stac, seen = FakeStac(), []
    RR.register(SPECS, stac_client=stac, header_reader=_reader(seen), header_cache=cache)
    assert len(seen) == 2 and path.exists()

    seen2: list[str] = []
    RR.register(SPECS, stac_client=FakeStac(), header_reader=_reader(seen2), header_cache=HeaderCache(path))
    assert seen2 == []  # served from cache (same href + updated)

    seen3: list[str] = []
    bumped = dict(SPECS, items=[_spec("kerr", updated="2027-01-01T00:00:00Z"), _spec("kendall")])
    RR.register(bumped, stac_client=FakeStac(), header_reader=_reader(seen3), header_cache=HeaderCache(path))
    assert len(seen3) == 1 and seen3[0].endswith("kerr_dtm_1m.tif")  # only the re-delivered county


def test_prune_deletes_a_few_stale_items_but_refuses_a_large_share():
    existing = [{"id": i, "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}} for i in
                ["kerr", "kendall"] + [f"c{n}" for n in range(20)]]
    # 20 of 22 stale -> refused without force
    stac = FakeStac(existing=existing)
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader([]))
    assert stac.deleted == [] and len(result.prune_refused) == 20

    # forced -> pruned
    stac = FakeStac(existing=existing)
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader([]), force=True)
    assert sorted(stac.deleted) == sorted(f"c{n}" for n in range(20)) and result.prune_refused == []

    # a single stale item out of many -> under the cap, pruned without force
    many = [{"id": i, "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}} for i in
            ["kerr", "kendall", "ghost"] + [f"k{n}" for n in range(30)]]
    specs = dict(SPECS, items=[_spec("kerr"), _spec("kendall")] + [_spec(f"k{n}") for n in range(30)])
    stac = FakeStac(existing=many)
    RR.register(specs, stac_client=stac, header_reader=_reader([]))
    assert stac.deleted == ["ghost"]


def test_extent_written_back_excludes_what_is_about_to_be_pruned():
    far_away = {"id": "ghost", "bbox": [10.0, 10.0, 11.0, 11.0], "properties": {}}
    many = [far_away] + [{"id": i, "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}}
                         for i in ["kerr", "kendall"] + [f"k{n}" for n in range(30)]]
    specs = dict(SPECS, items=[_spec("kerr"), _spec("kendall")] + [_spec(f"k{n}") for n in range(30)])
    stac = FakeStac(existing=many)
    RR.register(specs, stac_client=stac, header_reader=_reader([]))
    assert stac.deleted == ["ghost"]
    assert stac.collections[-1]["extent"]["spatial"]["bbox"] == [[-99.6, 29.8, -98.9, 30.4]]

    # refused prune (over the cap, no --force): the stale items stay members, so they stay in the extent
    stac = FakeStac(existing=[far_away, {"id": "kerr", "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}}])
    result = RR.register(dict(SPECS, items=[_spec("kerr")]), stac_client=stac, header_reader=_reader([]))
    assert result.prune_refused == ["ghost"] and stac.deleted == []
    assert stac.collections[-1]["extent"]["spatial"]["bbox"] == [[-99.6, 10.0, 11.0, 30.4]]


def test_a_bad_header_aborts_before_any_write_and_keeps_the_cache(tmp_path):
    path = tmp_path / "headers.json"

    def read(href: str) -> dict:
        if "kendall" in href:
            raise RuntimeError(f"{href}: raster has no CRS")
        return dict(HEADER)

    stac = FakeStac()
    with pytest.raises(RuntimeError, match="no CRS"):
        RR.register(SPECS, stac_client=stac, header_reader=read, header_cache=HeaderCache(path))
    assert stac.calls == [] and stac.collections == []
    assert "kerr_dtm_1m.tif" in path.read_text()  # the header already read was saved


def test_prune_never_runs_with_empty_specs_or_only():
    existing = [{"id": "kerr", "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}},
                {"id": "ghost", "bbox": [-99.6, 29.8, -98.9, 30.4], "properties": {}}]
    stac = FakeStac(existing=existing)
    RR.register(dict(SPECS, items=[]), stac_client=stac, header_reader=_reader([]))
    assert stac.deleted == []

    stac = FakeStac(existing=existing)
    result = RR.register(SPECS, stac_client=stac, header_reader=_reader([]), only={"kerr"})
    assert result.registered == ["kerr"] and stac.deleted == []
    # untouched existing items still shape the collection extent
    assert stac.collections[-1]["extent"]["spatial"]["bbox"] == [[-99.6, 29.8, -98.9, 30.4]]

    with pytest.raises(ValueError, match="not in the specs"):
        RR.register(SPECS, stac_client=FakeStac(), header_reader=_reader([]), only={"nowhere"})


def test_register_against_the_http_client_hits_the_transactions_routes():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path[path.index("/collections"):] if "/collections" in path else path))
        if request.method == "GET" and path.endswith("/collections/texas-terrain-1m"):
            return httpx.Response(200, json={"id": "texas-terrain-1m"})
        if request.method == "GET" and path.endswith("/items"):
            return httpx.Response(200, json={"features": [], "links": []})
        if request.method in ("PUT", "POST", "DELETE"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    client = StacClient(url="https://stac.example/api/v1", token="t", transport=httpx.MockTransport(handler))
    try:
        RR.register(SPECS, stac_client=client, header_reader=_reader([]))
    finally:
        client.close()

    assert ("PUT", "/collections/texas-terrain-1m/items/kerr") in seen
    assert ("PUT", "/collections/texas-terrain-1m/items/kendall") in seen
    assert ("PUT", "/collections/texas-terrain-1m") in seen  # extent write-back on the existing collection
    assert ("POST", "/collections") not in seen


def test_first_run_over_http_posts_the_collection_before_the_items_and_falls_back_on_405():
    seen: list[tuple[str, str]] = []
    created = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal created
        path = request.url.path
        route = path[path.index("/collections"):]
        seen.append((request.method, route))
        if request.method == "GET" and route == "/collections/texas-terrain-1m":
            return httpx.Response(200 if created else 404, json={"id": "texas-terrain-1m"})
        if request.method == "GET" and route.endswith("/items"):
            return httpx.Response(200, json={"features": [], "links": []})
        if request.method == "POST" and route == "/collections":
            created = True
            return httpx.Response(201, json={})
        if request.method == "PUT" and route == "/collections/texas-terrain-1m":
            return httpx.Response(405)  # older stac-fastapi-pgstac: PUT /collections only
        if request.method == "PUT" and route == "/collections":
            return httpx.Response(200, json={})
        if request.method == "PUT" and "/items/" in route:
            assert created, f"item written before the collection existed: {route}"
            return httpx.Response(200, json={})
        return httpx.Response(404)

    client = StacClient(url="https://stac.example/api/v1", token="t", transport=httpx.MockTransport(handler))
    try:
        RR.register(SPECS, stac_client=client, header_reader=_reader([]))
    finally:
        client.close()

    writes = [r for r in seen if r[0] in ("POST", "PUT")]
    assert writes == [("POST", "/collections"),
                      ("PUT", "/collections/texas-terrain-1m/items/kerr"),
                      ("PUT", "/collections/texas-terrain-1m/items/kendall"),
                      ("PUT", "/collections/texas-terrain-1m"), ("PUT", "/collections")]


def test_list_items_follows_next_links():
    pages = {
        "/api/v1/collections/c/items": {"features": [{"id": "a"}],
                                        "links": [{"rel": "next", "href": "https://stac.example/api/v1/collections/c/items?token=next:a"}]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("token") == "next:a":
            return httpx.Response(200, json={"features": [{"id": "b"}], "links": []})
        return httpx.Response(200, json=pages[request.url.path])

    client = StacClient(url="https://stac.example/api/v1", transport=httpx.MockTransport(handler))
    try:
        assert [f["id"] for f in client.list_items("c")] == ["a", "b"]
    finally:
        client.close()


def test_list_items_follows_post_next_links_rerooted_onto_our_host_and_caps_pages():
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.method == "POST":
            body = json.loads(request.content)
            return httpx.Response(200, json={"features": [{"id": body["token"]}], "links": []})
        # the API behind the proxy advertises its internal hostname in the next link
        return httpx.Response(200, json={"features": [{"id": "a"}], "links": [
            {"rel": "next", "method": "POST", "href": "http://stac-fastapi:8080/api/v1/search",
             "body": {"collections": ["c"], "token": "next:a"}}]})

    client = StacClient(url="https://stac.example/api/v1", token="t", transport=httpx.MockTransport(handler))
    try:
        assert [f["id"] for f in client.list_items("c")] == ["a", "next:a"]
        assert set(hosts) == {"stac.example"}
    finally:
        client.close()

    assert client._local_href("http://stac-fastapi:8080/api/v1/search?x=1") == "https://stac.example/api/v1/search?x=1"
    assert client._local_href("https://stac.example/api/v1/search") == "https://stac.example/api/v1/search"

    def endless(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"features": [{"id": "x"}], "links": [
            {"rel": "next", "href": "https://stac.example/api/v1/collections/c/items?token=more"}]})

    client = StacClient(url="https://stac.example/api/v1", transport=httpx.MockTransport(endless))
    try:
        with pytest.raises(RuntimeError, match="more than 3 pages"):
            client.list_items("c", max_pages=3)
    finally:
        client.close()


def test_cli_dry_run_needs_no_token(tmp_path, monkeypatch, capsys):
    specs_path = tmp_path / "specs.json"
    specs_path.write_text(json.dumps(SPECS))
    monkeypatch.setenv("STAC_URL", "https://stac.example/api/v1")
    monkeypatch.delenv("STAC_TOKEN", raising=False)
    monkeypatch.setattr(RR, "read_raster_header", lambda href: dict(HEADER))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    real_init = StacClient.__init__

    def patched_init(self, *a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        real_init(self, *a, **kw)

    monkeypatch.setattr(StacClient, "__init__", patched_init)
    rc = RR.main(["--specs", str(specs_path), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "would register 2 item(s)" in out


def test_bridge_refuses_to_reconcile_the_terrain_collection(capsys):
    from bridge import cli as bridge_cli

    assert "texas-terrain-1m" in bridge_cli.PROTECTED_COLLECTIONS
    rc = bridge_cli.main(["reconcile", "--collection", "texas-terrain-1m"])
    assert rc == 2
    assert "texas-terrain-1m" in capsys.readouterr().err
