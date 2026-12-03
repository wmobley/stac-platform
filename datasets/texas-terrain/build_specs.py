"""Turn the Texas Terrain portal's county delivery listing into a specs file for
``python -m stacmap.register_rasters``.

This is the only place that knows the portal's JSON shape and Corral's file layout;
the generic registrar sees explicit Items with absolute hrefs. Re-run it whenever
counties are (re)delivered, then re-run the registrar.

Sources (all public, read-only):
  * ``https://lidar.tacc.utexas.edu/lidar/json/county-delivery/`` — a JSON object
    keyed by county slug: ``state``, ``in_flight``, ``run_id``, ``finished_at``,
    ``profile``, ``stage``, ``tiles``.
  * ``https://web.corral.tacc.utexas.edu/texas_terrain/<slug>/`` —
    ``<slug>_dtm_1m.tif``, ``<slug>_hillshade_1m.tif``, ``<slug>_provenance_1m.tif``,
    ``<slug>_provenance.json`` (the survey stack: ``dirname``, ``year``, ...).

Usage::

    python datasets/texas-terrain/build_specs.py                 # writes texas_terrain.json beside this file
    python datasets/texas-terrain/build_specs.py --only kerr,kendall --no-check
    python -m stacmap.register_rasters --specs datasets/texas-terrain/texas_terrain.json --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

HERE = Path(__file__).resolve().parent
DELIVERY_URL = "https://lidar.tacc.utexas.edu/lidar/json/county-delivery/"
BASE_URL = "https://web.corral.tacc.utexas.edu/texas_terrain"

REQUIRED_KEYS = ("finished_at", "run_id", "profile")
_SLUG = re.compile(r"^[a-z][a-z0-9_]*$")
_YEAR_IN_NAME = re.compile(r"-(19|20)(\d{2})-")


class DeliveryFormatError(ValueError):
    """The portal's delivery JSON does not look like what we know how to read."""


def validate_delivery(delivery: Any) -> dict[str, dict[str, Any]]:
    """Check the shape we depend on and return it; raise with the offending county."""
    if not isinstance(delivery, dict) or not delivery:
        raise DeliveryFormatError("delivery JSON is not a non-empty object keyed by county slug")
    for slug, entry in delivery.items():
        if not isinstance(slug, str) or not _SLUG.match(slug):
            raise DeliveryFormatError(f"unexpected county key {slug!r}")
        if not isinstance(entry, dict):
            raise DeliveryFormatError(f"{slug}: entry is not an object")
        missing = [k for k in REQUIRED_KEYS if k not in entry]
        if missing:
            raise DeliveryFormatError(f"{slug}: missing keys {missing}")
        if entry["finished_at"] is not None and not isinstance(entry["finished_at"], str):
            raise DeliveryFormatError(f"{slug}: finished_at is not a string")
        if entry["run_id"] is not None and not isinstance(entry["run_id"], int):
            raise DeliveryFormatError(f"{slug}: run_id is not an integer")
    return delivery


def delivered_counties(delivery: dict[str, dict[str, Any]]) -> list[str]:
    """Slugs with a finished delivery. A county being rebuilt (``in_flight``) keeps
    its last finished files on Corral until the new ones land, so it stays
    registered; dropping it here would make the registrar prune its Item."""
    return sorted(s for s, e in delivery.items() if e.get("finished_at"))


def county_name(slug: str) -> str:
    """``de_witt`` -> ``De Witt``, ``mclennan`` -> ``McLennan``; the portal's slugs
    are lower-case with underscores."""
    words = []
    for w in slug.split("_"):
        if w.startswith("mc") and len(w) > 2:
            words.append("Mc" + w[2:].capitalize())
        else:
            words.append(w.capitalize())
    return " ".join(words)


def iso_z(stamp: str) -> str:
    """Normalise the portal's ``2026-10-02T18:05:55+00:00`` to ``...Z``."""
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def acquisition_span(provenance: dict[str, Any] | None) -> tuple[str | None, str | None, list[str]]:
    """(start, end, survey dirnames) from a county's provenance key.

    Years come from the ``year`` field of each survey in ``stack``; a survey without
    one falls back to the year embedded in its dirname (``usgs-2019-70cm-...``).
    """
    if not provenance:
        return None, None, []
    years: list[int] = []
    surveys: list[str] = []  # the stack lists each survey once per variant; keep one, in order
    for entry in provenance.get("stack") or []:
        name = entry.get("dirname")
        if name and name not in surveys:
            surveys.append(name)
        year = entry.get("year")
        if not isinstance(year, int) and name:
            m = _YEAR_IN_NAME.search(f"-{name}-")
            year = int(m.group(1) + m.group(2)) if m else None
        if isinstance(year, int):
            years.append(year)
    if not years:
        return None, None, surveys
    return f"{min(years)}-01-01T00:00:00Z", f"{max(years)}-12-31T23:59:59Z", surveys


def county_hrefs(slug: str, base_url: str = BASE_URL) -> dict[str, str]:
    b = f"{base_url.rstrip('/')}/{slug}/{slug}"
    return {
        "dtm": f"{b}_dtm_1m.tif",
        "hillshade": f"{b}_hillshade_1m.tif",
        "provenance": f"{b}_provenance_1m.tif",
        "provenance_key": f"{b}_provenance.json",
    }


def build_item_spec(slug: str, entry: dict[str, Any], provenance: dict[str, Any] | None,
                    *, base_url: str = BASE_URL) -> dict[str, Any]:
    hrefs = county_hrefs(slug, base_url)
    start, end, surveys = acquisition_span(provenance)
    finished = iso_z(entry["finished_at"])
    spec: dict[str, Any] = {
        "id": slug,
        "title": f"{county_name(slug)} County, Texas: 1 m DTM ({entry.get('profile') or 'buildings-in'})",
        "primary": "dtm",
        "created": finished,
        "updated": finished,
        "properties": {
            "terrain:surface": entry.get("profile") or "buildings-in",
            "texas_terrain:county": slug,
            "texas_terrain:run_id": entry.get("run_id"),
        },
        "assets": {key: {"href": href} for key, href in hrefs.items()},
        "links": [
            {"rel": "describedby", "href": f"https://lidar.tacc.utexas.edu/lidar/county/{slug}/",
             "type": "text/html", "title": f"{county_name(slug)} County on the Texas Terrain portal"},
        ],
    }
    if start and end:
        spec["start_datetime"], spec["end_datetime"] = start, end
    if surveys:
        spec["properties"]["texas_terrain:surveys"] = surveys
    return spec


def _fetch_json(client: httpx.Client, url: str) -> Any:
    resp = client.get(url)
    resp.raise_for_status()
    return resp.json()


def _check_hrefs(client: httpx.Client, hrefs: dict[str, str]) -> list[str]:
    """HEAD every asset; return the keys that are not reachable."""
    bad = []
    for key, href in hrefs.items():
        try:
            r = client.head(href)
            if r.status_code >= 400:
                bad.append(f"{key} ({r.status_code})")
        except httpx.HTTPError as exc:
            bad.append(f"{key} ({type(exc).__name__})")
    return bad


def build_specs(
    *,
    collection_json: Path,
    delivery: dict[str, dict[str, Any]],
    client: httpx.Client | None,
    only: set[str] | None = None,
    with_provenance: bool = True,
    check: bool = True,
    base_url: str = BASE_URL,
    log=print,
) -> dict[str, Any]:
    head = json.loads(collection_json.read_text())
    slugs = delivered_counties(delivery)
    if only:
        unknown = only - set(delivery)
        if unknown:
            raise ValueError(f"--only names unknown counties: {sorted(unknown)}")
        slugs = [s for s in slugs if s in only]
    items = []
    problems: list[str] = []
    for slug in slugs:
        entry = delivery[slug]
        hrefs = county_hrefs(slug, base_url)
        provenance = None
        if client is not None and with_provenance:
            try:
                provenance = _fetch_json(client, hrefs["provenance_key"])
            except (httpx.HTTPError, ValueError) as exc:
                problems.append(f"{slug}: provenance key unreadable ({type(exc).__name__})")
        if client is not None and check:
            bad = _check_hrefs(client, hrefs)
            if bad:
                problems.append(f"{slug}: unreachable assets {bad}")
        items.append(build_item_spec(slug, entry, provenance, base_url=base_url))
        log(f"{slug}: run {entry.get('run_id')} finished {entry.get('finished_at')}"
            f"{' surveys ' + str(len((provenance or {}).get('stack') or [])) if provenance else ''}")
    if problems:
        raise RuntimeError("refusing to write specs; fix upstream first:\n  " + "\n  ".join(problems))
    return {"collection": head["collection"], "defaults": head.get("defaults") or {}, "items": items}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Build the Texas Terrain specs file for stacmap.register_rasters.")
    p.add_argument("--delivery-url", default=DELIVERY_URL)
    p.add_argument("--base-url", default=BASE_URL)
    p.add_argument("--collection-json", default=str(HERE / "collection.json"))
    p.add_argument("--out", default=str(HERE / "texas_terrain.json"))
    p.add_argument("--only", default=None, help="Comma-separated county slugs, e.g. kerr,kendall")
    p.add_argument("--no-provenance", action="store_true",
                   help="Skip fetching each county's provenance key (no acquisition span).")
    p.add_argument("--no-check", action="store_true", help="Skip HEAD checks of every asset href.")
    args = p.parse_args(argv)

    only = {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        delivery = validate_delivery(_fetch_json(client, args.delivery_url))
        specs = build_specs(
            collection_json=Path(args.collection_json),
            delivery=delivery,
            client=client,
            only=only,
            with_provenance=not args.no_provenance,
            check=not args.no_check,
            base_url=args.base_url,
        )
    out = Path(args.out)
    out.write_text(json.dumps(specs, indent=2) + "\n")
    print(f"wrote {len(specs['items'])} item spec(s) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
