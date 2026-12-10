"""Register externally hosted rasters (COGs that stay where they are) as a STAC
Collection plus one Item per file, over the STAC Transactions API.

The first use is Texas Terrain: 254 county DTMs on Corral. The generic command knows
nothing about counties; a producer-side adapter (``datasets/texas-terrain/
build_specs.py``) turns that portal's delivery listing into the specs file below.

Specs file (JSON) shape::

    {
      "collection": {"id": "texas-terrain-1m", "title": "...", "description": "...",
                     "license": "CC0-1.0", "keywords": [...], "providers": [...],
                     "item_assets": {...}, "summaries": {...}, "assets": {...}, "links": [...]},
      "defaults": {                                   # optional
        "properties": {"terrain:vertical_datum": "NAVD88"},
        "assets": {"dtm": {"roles": ["data"], "raster:bands": [{"unit": "metre"}]}}
      },
      "items": [
        {"id": "kerr", "primary": "dtm",
         "start_datetime": "2011-01-01T00:00:00Z", "end_datetime": "2019-12-31T23:59:59Z",
         "created": "...", "updated": "...",
         "properties": {"terrain:surface": "buildings-in"},
         "assets": {"dtm": {"href": "https://.../kerr_dtm_1m.tif"}, ...}}
      ]
    }

Run order: read every primary raster's header first (a few KB per COG over HTTP; a
bad file aborts before anything is written), create the Collection if it is missing,
upsert the Items, then write the Collection back with the extent and ``proj:code``
summary observed on its Items. Items that left the specs are pruned, with guards:
never when the specs list no Items, never more than 10 % of the collection without
``--force``, and never when ``--only`` restricts the run.

Usage::

    python -m stacmap.register_rasters --specs datasets/texas-terrain/texas_terrain.json --dry-run
    python -m stacmap.register_rasters --specs ... --only kerr,kendall
    python -m stacmap.register_rasters --specs ... --skip-unchanged --header-cache .headers.json
    # honors STAC_URL / STAC_TOKEN (or TAPIS_* to mint a JWT), like register_context
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import rasters as R
from .raster_headers import HeaderCache, HeaderReader, read_raster_header
from .stac_client import StacClient

try:  # local runs pick up STAC_*/TAPIS_* from .env; a no-op in the pod
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

#: Refuse to prune more than this share of a collection without --force.
PRUNE_MAX_FRACTION = 0.10


@dataclass
class RegisterResult:
    collection_id: str
    registered: list[str] = field(default_factory=list)
    skipped_unchanged: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    prune_refused: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    collection: dict[str, Any] | None = None
    dry_run: bool = False


def _unchanged(existing: dict[str, Any] | None, spec: dict[str, Any]) -> bool:
    """An Item is unchanged when the producer's ``updated`` stamp matches what is
    stored and nothing the specs say about it (its properties, its asset hrefs)
    differs. A change to the specs' ``defaults`` alone is not detected; re-run
    without ``--skip-unchanged`` after editing those."""
    if not existing or not spec.get("updated"):
        return False
    props = existing.get("properties") or {}
    if props.get("updated") != spec["updated"]:
        return False
    for key, value in (spec.get("properties") or {}).items():
        if props.get(key) != value:
            return False
    stored_assets = existing.get("assets") or {}
    for key, asset in (spec.get("assets") or {}).items():
        if (stored_assets.get(key) or {}).get("href") != asset.get("href"):
            return False
    return True


def _primary_href(spec: dict[str, Any]) -> str:
    assets = spec.get("assets") or {}
    primary = R.primary_asset_key(spec)
    href = (assets.get(primary) or {}).get("href")
    if not href:
        raise ValueError(f"item {spec.get('id')!r}: primary asset {primary!r} has no href")
    return href


def register(
    specs: dict[str, Any],
    *,
    stac_client: StacClient | None = None,
    header_reader: HeaderReader = read_raster_header,
    header_cache: HeaderCache | None = None,
    prune: bool = True,
    force: bool = False,
    dry_run: bool = False,
    skip_unchanged: bool = False,
    only: set[str] | None = None,
    log=print,
) -> RegisterResult:
    """Upsert the Collection and every Item in ``specs``; prune what left the specs."""
    coll_spec = specs.get("collection") or {}
    collection_id = coll_spec.get("id")
    if not collection_id:
        raise ValueError("specs.collection.id is required")
    defaults = specs.get("defaults") or {}
    spec_items = list(specs.get("items") or [])
    if only:
        spec_items = [s for s in spec_items if s.get("id") in only]
        missing = only - {s.get("id") for s in spec_items}
        if missing:
            raise ValueError(f"--only names ids not in the specs: {sorted(missing)}")
        prune = False  # a partial run must never prune the rest

    result = RegisterResult(collection_id=collection_id, dry_run=dry_run)
    own_client = stac_client is None
    stac_client = stac_client or StacClient()
    cache = header_cache or HeaderCache(None)
    try:
        exists = stac_client.collection_exists(collection_id)
        existing = {i["id"]: i for i in stac_client.list_items(collection_id)} if exists else {}

        # Phase 1: build every Item (header reads) before the first write, so a bad
        # file aborts a run that has changed nothing.
        to_write: list[dict[str, Any]] = []
        members: list[dict[str, Any]] = []  # what the Collection will contain afterwards
        try:
            for spec in spec_items:
                item_id = spec["id"]
                prior = existing.get(item_id)
                if skip_unchanged and _unchanged(prior, spec):
                    result.skipped_unchanged.append(item_id)
                    members.append(prior)
                    continue
                href = _primary_href(spec)
                header = cache.get(href, spec.get("updated"))
                if header is None:
                    header = header_reader(href)
                    cache.put(href, spec.get("updated"), header)
                item = R.build_raster_item(spec, header, collection_id=collection_id, defaults=defaults)
                to_write.append(item)
                members.append(item)
        finally:
            cache.save()  # keep the headers already read even if a later one fails

        # Decide the prune set now so the extent written below excludes it.
        keep = {s["id"] for s in spec_items}
        stale = sorted(set(existing) - keep) if (prune and spec_items) else []
        if stale and len(stale) / len(existing) > PRUNE_MAX_FRACTION and not force:
            result.prune_refused = stale
            log(f"refusing to prune {len(stale)} of {len(existing)} items "
                f"(> {int(PRUNE_MAX_FRACTION * 100)} %) without --force: "
                f"{stale[:10]}{' ...' if len(stale) > 10 else ''}")
            stale = []
        touched = {m["id"] for m in members}
        for item_id, prior in existing.items():
            if item_id not in touched and item_id not in stale:
                members.append(prior)  # untouched on a partial run, still a member

        collection = R.build_raster_collection(coll_spec, members)
        result.items = members
        result.collection = collection

        # Phase 2: writes. pgstac rejects an Item whose Collection does not exist, so
        # a first run creates the Collection (world extent) before the Items and
        # rewrites it with the real extent afterwards.
        if dry_run:
            for item in to_write:
                log(f"would upsert {collection_id}/{item['id']}: {item['properties'].get('proj:code')} "
                    f"bbox={[round(v, 4) for v in item['bbox']]}")
            log(f"would write collection {collection_id}: extent={collection['extent']}")
        else:
            if not exists:
                stac_client.ensure_collection(R.build_raster_collection(coll_spec, []))
            for item in to_write:
                stac_client.upsert_item(collection_id, item)
                log(f"upserted {collection_id}/{item['id']}")
            stac_client.update_collection(collection)
        result.registered = [i["id"] for i in to_write]

        for item_id in stale:
            if dry_run:
                log(f"would prune {collection_id}/{item_id}")
                result.pruned.append(item_id)
            elif stac_client.delete_item(collection_id, item_id):
                log(f"pruned item no longer in specs: {item_id}")
                result.pruned.append(item_id)
        return result
    finally:
        if own_client:
            stac_client.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Register externally hosted rasters as STAC Items.")
    p.add_argument("--specs", required=True, help="Path to the specs JSON (owned by the data producer).")
    p.add_argument("--dry-run", action="store_true", help="Read headers and print what would change; write nothing.")
    p.add_argument("--no-prune", action="store_true", help="Do not delete Items missing from the specs.")
    p.add_argument("--force", action="store_true",
                   help=f"Allow pruning more than {int(PRUNE_MAX_FRACTION * 100)} %% of the collection.")
    p.add_argument("--skip-unchanged", action="store_true",
                   help="Skip Items whose stored updated stamp, properties and asset hrefs match the specs.")
    p.add_argument("--only", default=None,
                   help="Comma-separated Item ids to register (disables pruning), e.g. kerr,kendall.")
    p.add_argument("--header-cache", default=None,
                   help="JSON file caching raster headers by href + updated across runs.")
    args = p.parse_args(argv)

    specs = json.loads(Path(args.specs).read_text())
    only = {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None

    if args.dry_run:
        client = StacClient(token=os.environ.get("STAC_TOKEN") or "dry-run")
    else:
        token = os.environ.get("STAC_TOKEN")
        if not token:
            from .tapis_auth import mint_tapis_jwt

            token = mint_tapis_jwt()
        client = StacClient(token=token)

    try:
        result = register(
            specs,
            stac_client=client,
            header_reader=read_raster_header,  # resolved at call time so tests can stub it
            header_cache=HeaderCache(args.header_cache),
            prune=not args.no_prune,
            force=args.force,
            dry_run=args.dry_run,
            skip_unchanged=args.skip_unchanged,
            only=only,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    verb = "would register" if args.dry_run else "registered"
    print(f"{verb} {len(result.registered)} item(s) -> collection {result.collection_id}"
          f" (skipped unchanged: {len(result.skipped_unchanged)}, pruned: {len(result.pruned)}"
          f"{', prune refused: ' + str(len(result.prune_refused)) if result.prune_refused else ''})")
    return 2 if result.prune_refused else 0


if __name__ == "__main__":
    sys.exit(main())
