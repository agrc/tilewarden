"""Read-only local web viewer for tilewarden GeoPackages."""

from __future__ import annotations

import json
import math
import mimetypes
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import geopandas as gpd

from tilewarden.cleanup import (
    CANDIDATE_EXTENT_LAYER,
    CANDIDATES_LAYER,
    KEEP_EXTENT_LAYER,
    RETAINED_TILES_LAYER,
    CleanupError,
    load_cleanup_manifest,
)

MAX_TILE_FEATURES = 5_000
_DETAIL_LAYER_PATTERN = re.compile(r"tile_footprints_l(\d+)")
CLEANUP_REVIEW_LAYERS = frozenset({CANDIDATES_LAYER, CANDIDATE_EXTENT_LAYER, KEEP_EXTENT_LAYER})


class ViewerError(ValueError):
    """Raised when viewer input cannot be opened safely."""


class InventoryGeoPackage:
    def __init__(self, path: Path, summary_path: Path | None = None) -> None:
        self.path = path.resolve()
        if not self.path.is_file():
            raise ViewerError(f"GeoPackage does not exist: {path}")

        self.layers = self._discover_layers()
        if not self.layers:
            raise ViewerError("GeoPackage has no tile_footprints_lNN layers.")

        self.has_extents = self._has_layer("tile_extents")
        self.summary_path = self._resolve_summary_path(summary_path)
        self.summary = self._load_summary()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)

    def _content_tables(self) -> set[str]:
        try:
            with self._connect() as connection:
                rows = connection.execute("SELECT table_name FROM gpkg_contents").fetchall()
        except sqlite3.Error as exc:
            raise ViewerError(f"Could not read GeoPackage: {exc}") from exc
        return {row[0] for row in rows}

    def _discover_layers(self) -> dict[int, str]:
        layers: dict[int, str] = {}
        for table_name in self._content_tables():
            match = _DETAIL_LAYER_PATTERN.fullmatch(table_name)
            if match is not None:
                layers[int(match.group(1))] = table_name
        return dict(sorted(layers.items()))

    def _has_layer(self, layer_name: str) -> bool:
        return layer_name in self._content_tables()

    def _resolve_summary_path(self, summary_path: Path | None) -> Path | None:
        if summary_path is not None:
            resolved = summary_path.resolve()
            if not resolved.is_file():
                raise ViewerError(f"Summary JSON does not exist: {summary_path}")
            return resolved

        suffix = "-tile-footprints.gpkg"
        if not self.path.name.endswith(suffix):
            return None
        candidate = self.path.with_name(f"{self.path.name.removesuffix(suffix)}-summary.json")
        return candidate if candidate.is_file() else None

    def _load_summary(self) -> dict[str, object] | None:
        if self.summary_path is None:
            return None
        try:
            summary = json.loads(self.summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ViewerError(f"Could not read summary JSON: {exc}") from exc
        if not isinstance(summary, dict):
            raise ViewerError("Summary JSON must contain an object.")
        return summary

    def level_metadata(self) -> list[dict[str, object]]:
        summary_levels = {
            item.get("level"): item
            for item in (self.summary or {}).get("levels_summary", [])
            if isinstance(item, dict)
        }
        extent_by_level: dict[int, dict[str, object]] = {}
        if self.has_extents:
            extent_frame = gpd.read_file(self.path, layer="tile_extents")
            extent_by_level = {
                int(row["level"]): {
                    "tile_count": int(row["tile_count"]),
                    "bounds": list(row.geometry.bounds),
                }
                for _, row in extent_frame.iterrows()
            }

        levels: list[dict[str, object]] = []
        with self._connect() as connection:
            for level, layer_name in self.layers.items():
                extent = extent_by_level.get(level, {})
                summary = summary_levels.get(level, {})
                bounds = extent.get("bounds")
                if bounds is None:
                    bounds_row = connection.execute(
                        """
                        SELECT min_x, min_y, max_x, max_y
                        FROM gpkg_contents
                        WHERE table_name = ?
                        """,
                        (layer_name,),
                    ).fetchone()
                    if bounds_row is not None and all(value is not None for value in bounds_row):
                        bounds = list(bounds_row)
                tile_count = extent.get("tile_count") or summary.get("tile_count")
                if tile_count is None:
                    tile_count = connection.execute(
                        f'SELECT COUNT(*) FROM "{layer_name}"'
                    ).fetchone()[0]
                levels.append(
                    {
                        "level": level,
                        "tile_count": int(tile_count),
                        "bounds": bounds,
                        "has_extent": level in extent_by_level,
                    }
                )
        return levels

    def extent(self, level: int) -> dict[str, object]:
        self._require_level(level)
        if not self.has_extents:
            raise ViewerError("This inventory has no dissolved extent layer.")
        frame = gpd.read_file(
            self.path,
            layer="tile_extents",
            where=f"level = {level}",
        )
        if frame.empty:
            raise ViewerError(f"No dissolved extent exists for level {level}.")
        return _feature_collection(frame.to_crs(epsg=4326), truncated=False)

    def tiles(self, level: int, bbox: tuple[float, float, float, float]) -> dict[str, object]:
        layer_name = self._require_level(level)
        frame = gpd.read_file(
            self.path,
            layer=layer_name,
            bbox=bbox,
            rows=slice(0, MAX_TILE_FEATURES + 1),
        )
        truncated = len(frame) > MAX_TILE_FEATURES
        if truncated:
            frame = frame.iloc[:MAX_TILE_FEATURES].copy()
        if not frame.empty:
            frame["gcs_url"] = [
                _gcs_console_url(bucket, blob_name)
                for bucket, blob_name in zip(frame["bucket"], frame["blob_name"], strict=True)
            ]
            frame["image_url"] = [
                _public_gcs_url(bucket, blob_name)
                for bucket, blob_name in zip(frame["bucket"], frame["blob_name"], strict=True)
            ]
            frame = frame.to_crs(epsg=4326)
        return _feature_collection(frame, truncated=truncated)

    def _require_level(self, level: int) -> str:
        try:
            return self.layers[level]
        except KeyError as exc:
            raise ViewerError(f"Level {level} is not available.") from exc


class CleanupGeoPackage:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        if not self.path.is_file():
            raise ViewerError(f"GeoPackage does not exist: {path}")
        layers = _geopackage_layers(self.path)
        if not CLEANUP_REVIEW_LAYERS <= layers:
            raise ViewerError("GeoPackage is missing cleanup review layers.")
        self.has_retained_tiles = RETAINED_TILES_LAYER in layers
        suffix = "-plan.gpkg"
        if not self.path.name.endswith(suffix):
            raise ViewerError("Cleanup review GeoPackage name must end with -plan.gpkg.")
        self.manifest_path = self.path.with_name(
            f"{self.path.name.removesuffix(suffix)}-manifest.json"
        )
        try:
            self.summary = load_cleanup_manifest(self.manifest_path)
        except CleanupError as exc:
            raise ViewerError(str(exc)) from exc
        self.level = int(self.summary["level"])
        self.plan_id = str(self.summary["plan_id"])
        keep = gpd.read_file(self.path, layer=KEEP_EXTENT_LAYER)
        if keep.empty or set(keep["plan_id"].astype(str)) != {self.plan_id}:
            raise ViewerError("Cleanup review GeoPackage does not match its manifest.")

    def level_metadata(self) -> list[dict[str, object]]:
        extent = gpd.read_file(self.path, layer=CANDIDATE_EXTENT_LAYER)
        summary = self.summary["summary"]
        return [
            {
                "level": self.level,
                "tile_count": int(summary["candidate_count"]),
                "bounds": list(extent.total_bounds),
                "has_extent": True,
            }
        ]

    def geometry_layer(self, layer: str) -> dict[str, object]:
        frame = gpd.read_file(self.path, layer=layer)
        return _feature_collection(frame.to_crs(epsg=4326), truncated=False)

    def candidates(self, bbox: tuple[float, float, float, float]) -> dict[str, object]:
        return self._tiles(CANDIDATES_LAYER, bbox)

    def retained_tiles(self, bbox: tuple[float, float, float, float]) -> dict[str, object]:
        if not self.has_retained_tiles:
            raise ViewerError("Cleanup review GeoPackage has no retained tiles layer.")
        return self._tiles(RETAINED_TILES_LAYER, bbox)

    def _tiles(self, layer: str, bbox: tuple[float, float, float, float]) -> dict[str, object]:
        frame = gpd.read_file(
            self.path,
            layer=layer,
            bbox=bbox,
            rows=slice(0, MAX_TILE_FEATURES + 1),
        )
        truncated = len(frame) > MAX_TILE_FEATURES
        if truncated:
            frame = frame.iloc[:MAX_TILE_FEATURES].copy()
        if not frame.empty:
            frame["gcs_url"] = [
                _gcs_console_url(bucket, blob_name)
                for bucket, blob_name in zip(frame["bucket"], frame["blob_name"], strict=True)
            ]
            frame["image_url"] = [
                _public_gcs_url(bucket, blob_name)
                for bucket, blob_name in zip(frame["bucket"], frame["blob_name"], strict=True)
            ]
            frame = frame.to_crs(epsg=4326)
        return _feature_collection(frame, truncated=truncated)


class ViewerApplication:
    def __init__(self, source: InventoryGeoPackage | CleanupGeoPackage) -> None:
        self.source = source
        self.web_dir = Path(__file__).with_name("web")

    def dispatch(self, target: str) -> tuple[int, str, bytes]:
        parsed = urlsplit(target)
        path = unquote(parsed.path)
        if path == "/api/metadata":
            cleanup_mode = isinstance(self.source, CleanupGeoPackage)
            return _json_response(
                200,
                {
                    "mode": "cleanup" if cleanup_mode else "inventory",
                    "levels": self.source.level_metadata(),
                    "has_extents": True if cleanup_mode else self.source.has_extents,
                    "has_retained_tiles": (
                        self.source.has_retained_tiles if cleanup_mode else False
                    ),
                    "summary": self.source.summary,
                },
            )

        if isinstance(self.source, CleanupGeoPackage):
            try:
                if path == "/api/cleanup/keep-extent":
                    return _json_response(200, self.source.geometry_layer(KEEP_EXTENT_LAYER))
                if path == "/api/cleanup/candidate-extent":
                    return _json_response(200, self.source.geometry_layer(CANDIDATE_EXTENT_LAYER))
                if path == "/api/cleanup/candidates":
                    query = parse_qs(parsed.query)
                    bbox = _parse_bbox(query.get("bbox", [None])[0])
                    return _json_response(200, self.source.candidates(bbox))
                if path == "/api/cleanup/retained-tiles":
                    query = parse_qs(parsed.query)
                    bbox = _parse_bbox(query.get("bbox", [None])[0])
                    return _json_response(200, self.source.retained_tiles(bbox))
            except ViewerError as exc:
                return _json_response(400, {"error": str(exc)})
            except Exception as exc:
                return _json_response(400, {"error": str(exc)})

        match = re.fullmatch(r"/api/levels/(\d+)/(extent|tiles)", path)
        if match is not None:
            level = int(match.group(1))
            resource = match.group(2)
            try:
                if resource == "extent":
                    return _json_response(200, self.source.extent(level))
                query = parse_qs(parsed.query)
                bbox = _parse_bbox(query.get("bbox", [None])[0])
                return _json_response(200, self.source.tiles(level, bbox))
            except ViewerError as exc:
                status = 404 if resource == "extent" else 400
                return _json_response(status, {"error": str(exc)})

        if path == "/":
            path = "/index.html"
        elif path.startswith("/static/"):
            path = path.removeprefix("/static")
        asset_path = (self.web_dir / path.removeprefix("/")).resolve()
        if self.web_dir.resolve() not in asset_path.parents or not asset_path.is_file():
            return _json_response(404, {"error": "Not found."})
        content_type = mimetypes.guess_type(asset_path.name)[0] or "application/octet-stream"
        return 200, content_type, asset_path.read_bytes()


def create_app(
    geopackage_path: Path,
    *,
    summary_path: Path | None = None,
) -> ViewerApplication:
    layers = _geopackage_layers(geopackage_path)
    if CLEANUP_REVIEW_LAYERS <= layers:
        if summary_path is not None:
            raise ViewerError("--summary is not supported for cleanup review GeoPackages.")
        return ViewerApplication(CleanupGeoPackage(geopackage_path))
    return ViewerApplication(InventoryGeoPackage(geopackage_path, summary_path))


def _geopackage_layers(path: Path) -> set[str]:
    if not path.is_file():
        raise ViewerError(f"GeoPackage does not exist: {path}")
    try:
        with sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True) as connection:
            return {row[0] for row in connection.execute("SELECT table_name FROM gpkg_contents")}
    except sqlite3.Error as exc:
        raise ViewerError(f"Could not read GeoPackage: {exc}") from exc


def make_server(
    application: ViewerApplication,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
) -> ThreadingHTTPServer:
    class ViewerRequestHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                status, content_type, body = application.dispatch(self.path)
            except (OSError, sqlite3.Error) as exc:
                status, content_type, body = _json_response(500, {"error": str(exc)})
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    return ThreadingHTTPServer((host, port), ViewerRequestHandler)


def _json_response(status: int, value: object) -> tuple[int, str, bytes]:
    return status, "application/json", json.dumps(value).encode("utf-8")


def _parse_bbox(value: str | None) -> tuple[float, float, float, float]:
    if value is None:
        raise ViewerError("bbox is required.")
    try:
        bbox = tuple(float(part) for part in value.split(","))
    except ValueError as exc:
        raise ViewerError("bbox must contain four numbers.") from exc
    if len(bbox) != 4 or not all(math.isfinite(coordinate) for coordinate in bbox):
        raise ViewerError("bbox must contain four finite numbers.")
    min_x, min_y, max_x, max_y = bbox
    if min_x >= max_x or min_y >= max_y:
        raise ViewerError("bbox minimums must be less than maximums.")
    return min_x, min_y, max_x, max_y


def _feature_collection(frame: gpd.GeoDataFrame, *, truncated: bool) -> dict[str, object]:
    collection = json.loads(frame.to_json(drop_id=True))
    collection["truncated"] = truncated
    return collection


def _gcs_console_url(bucket: object, blob_name: object) -> str:
    encoded_bucket = quote(str(bucket), safe="")
    encoded_blob = quote(str(blob_name), safe="/")
    return (
        f"https://console.cloud.google.com/storage/browser/_details/{encoded_bucket}/{encoded_blob}"
    )


def _public_gcs_url(bucket: object, blob_name: object) -> str:
    encoded_bucket = quote(str(bucket), safe="")
    encoded_blob = quote(str(blob_name), safe="/")
    return f"https://storage.googleapis.com/{encoded_bucket}/{encoded_blob}"
