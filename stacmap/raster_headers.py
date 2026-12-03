"""Read what a STAC Item needs from a remote raster's header, without downloading it.

``read_raster_header`` opens the file with rasterio over ``/vsicurl/`` (HTTP range
requests), so for a cloud-optimized GeoTIFF this is a few kilobytes per file even
when the file is tens of gigabytes. rasterio is imported lazily: the publish
FunctionTask and the test suite never need it, only the raster registrar does.

A small on-disk cache (:class:`HeaderCache`) keyed by href plus the producer's
``updated`` stamp lets a re-run over hundreds of files skip the ones that did not
change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

#: GDAL settings for header-only reads of remote COGs: no directory listings, no
#: sidecar probing, only .tif/.json fetched, generous timeouts for Corral.
GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.json",
    "GDAL_HTTP_TIMEOUT": "60",
    "GDAL_HTTP_MAX_RETRY": "3",
    "GDAL_HTTP_RETRY_DELAY": "2",
    "VSI_CACHE": "TRUE",
}

HeaderReader = Callable[[str], dict[str, Any]]


def _vsicurl(href: str) -> str:
    if href.startswith(("http://", "https://")):
        return "/vsicurl/" + href
    return href


def read_raster_header(href: str) -> dict[str, Any]:
    """Return the header fields :func:`stacmap.rasters.build_raster_item` consumes.

    Keys: ``bbox`` (EPSG:4326 [w,s,e,n]), ``bbox_native``, ``code`` (``"EPSG:6343"``
    or None when the CRS has no authority code), ``epsg`` (int or None), ``shape``
    ([rows, cols]), ``transform`` (9 floats, row-major 3x3), ``res`` ([x, y]),
    ``dtype``, ``nodata``, ``count``.
    """
    try:
        import rasterio
        from rasterio.warp import transform_bounds
    except ImportError as exc:  # pragma: no cover - exercised only without rasterio
        raise RuntimeError(
            "rasterio is required to read raster headers: pip install rasterio "
            "(it is listed in requirements-api.txt, not in the lightweight publish deps)"
        ) from exc

    with rasterio.Env(**GDAL_ENV):
        with rasterio.open(_vsicurl(href)) as ds:
            crs = ds.crs
            epsg = crs.to_epsg() if crs else None
            # An Item needs an EPSG:4326 footprint and clients need an authority code
            # to open the file in the right frame; refuse early rather than register
            # a raster nobody can place.
            if not crs:
                raise RuntimeError(f"{href}: raster has no CRS")
            if not epsg:
                raise RuntimeError(f"{href}: CRS has no EPSG code ({crs.to_string()[:80]})")
            code = f"EPSG:{epsg}"
            native = list(ds.bounds)
            w, s, e, n = transform_bounds(crs, "EPSG:4326", *native, densify_pts=21)
            bbox = [float(w), float(s), float(e), float(n)]
            t = ds.transform
            return {
                "bbox": bbox,
                "bbox_native": [float(v) for v in native],
                "code": code,
                "epsg": epsg,
                "shape": [int(ds.height), int(ds.width)],
                "transform": [t.a, t.b, t.c, t.d, t.e, t.f, 0.0, 0.0, 1.0],
                "res": [float(ds.res[0]), float(ds.res[1])],
                "dtype": str(ds.dtypes[0]) if ds.count else None,
                "nodata": ds.nodata,
                "count": int(ds.count),
            }


class HeaderCache:
    """JSON file cache of headers keyed by (href, updated).

    A missing or unreadable file starts empty; :meth:`save` writes atomically.
    ``updated`` is whatever the specs carry for the Item (the producer's build
    stamp); an Item without one is never served from cache.
    """

    def __init__(self, path: str | os.PathLike[str] | None):
        self.path = Path(path) if path else None
        self._data: dict[str, dict[str, Any]] = {}
        if self.path and self.path.exists():
            try:
                self._data = json.loads(self.path.read_text())
            except (OSError, ValueError):
                self._data = {}

    @staticmethod
    def _key(href: str, updated: str | None) -> str:
        return f"{href}@{updated}"

    def get(self, href: str, updated: str | None) -> dict[str, Any] | None:
        if not updated:
            return None
        return self._data.get(self._key(href, updated))

    def put(self, href: str, updated: str | None, header: dict[str, Any]) -> None:
        if updated:
            self._data[self._key(href, updated)] = header

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)
