"""Cleanup plan generation and guarded application helpers."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO
from uuid import uuid4

import geopandas as gpd
import numpy as np
from numpy.typing import NDArray
from shapely import MultiPolygon, Polygon, box, disjoint, is_valid, prepare, union_all
from shapely.geometry import mapping

from tilewarden.footprints import (
    WEBMERCATOR_ORIGIN_X,
    WEBMERCATOR_ORIGIN_Y,
    WEBMERCATOR_WORLD_WIDTH,
)
from tilewarden.gcs import (
    MAX_DELETE_BATCH_SIZE,
    MAX_DELETE_WORKERS,
    GCSDeletionError,
    delete_source_objects,
)
from tilewarden.geopackage import _level_table_name

DEFAULT_AUDIT_SYNC_EVERY = 500
CLASSIFICATION_BATCH_SIZE = 1_000
SUPERTILE_SIZE = 16
BOUNDARY_RULE = "retain_supertiles_intersecting_or_touching"
# Covers the observed rounding differences between Esri's and XYZ's Web Mercator grids.
KEEP_EXTENT_TOLERANCE_METERS = 0.02
KEEP_EXTENT_LAYER = "cleanup_keep_extent"
CANDIDATE_EXTENT_LAYER = "cleanup_candidate_extent"
CANDIDATES_LAYER = "cleanup_candidates"
RETAINED_TILES_LAYER = "cleanup_retained_tiles"


class CleanupError(ValueError):
    """Raised when a cleanup plan or manifest is unsafe or invalid."""


@dataclass(frozen=True, slots=True)
class CleanupPlanFiles:
    geopackage: Path
    manifest: Path
    plan_id: str
    total_count: int
    retained_count: int
    candidate_count: int
    total_size_bytes: int
    candidate_size_bytes: int


@dataclass(frozen=True, slots=True)
class CleanupApplyResult:
    audit_path: Path
    deleted_count: int
    already_missing_count: int
    generation_mismatch_count: int
    failed_count: int


def create_cleanup_plan(
    inventory_path: Path,
    *,
    level: int,
    extent_path: Path | str,
    output_dir: Path,
    allow_delete_all: bool = False,
    overwrite: bool = False,
    progress: Callable[[str], None] | None = None,
    classification_progress: Callable[[int, int], None] | None = None,
) -> CleanupPlanFiles:
    inventory_path = inventory_path.resolve()
    if not inventory_path.is_file():
        raise CleanupError(f"Inventory GeoPackage does not exist: {inventory_path}")

    if progress is not None:
        progress(f"Reading level {level} inventory")
    inventory = _load_inventory_level(inventory_path, level)
    bucket = _single_text_value(inventory, "bucket")
    matrix_set = _single_text_value(inventory, "matrix_set")
    if matrix_set != "webmercator":
        raise CleanupError(f"Unsupported matrix set for cleanup: {matrix_set}")
    if progress is not None:
        progress("Reading keep extent")
    keep_webmercator = _load_keep_extent(extent_path)
    if progress is not None:
        progress(f"Classifying {len(inventory):,} tiles")
    candidate_mask = _classify_tiles(
        inventory, keep_webmercator, level=level, progress=classification_progress
    )
    if progress is not None:
        progress("Selecting and sorting tiles")
    candidates = inventory[candidate_mask].copy()
    retained = inventory[~candidate_mask].copy()
    candidates = candidates.sort_values(["blob_name", "generation"]).reset_index(drop=True)
    retained = retained.sort_values(["blob_name", "generation"]).reset_index(drop=True)

    total_count = len(inventory)
    candidate_count = len(candidates)
    if candidate_count == 0:
        raise CleanupError(f"No level {level} tiles are outside the retained supertiles.")
    if candidate_count == total_count and not allow_delete_all:
        raise CleanupError(
            "The keep extent does not intersect any selected supertile; pass --allow-delete-all "
            "to create a plan containing every tile at this level."
        )

    if progress is not None:
        progress(f"Building deletion manifest (candidates: {candidate_count:,})")
    total_size_bytes = _sum_sizes(inventory)
    candidate_size_bytes = _sum_sizes(candidates)
    core = {
        "bucket": bucket,
        "level": level,
        "matrix_set": matrix_set,
        "boundary_rule": BOUNDARY_RULE,
        "supertile_size_tiles": SUPERTILE_SIZE,
        "keep_extent_tolerance_meters": KEEP_EXTENT_TOLERANCE_METERS,
        "source_inventory": str(inventory_path),
        "keep_extent": mapping(keep_webmercator),
        "keep_extent_crs": "EPSG:3857",
        "summary": {
            "total_count": total_count,
            "retained_count": total_count - candidate_count,
            "candidate_count": candidate_count,
            "total_size_bytes": total_size_bytes,
            "candidate_size_bytes": candidate_size_bytes,
        },
        "candidates": [
            {
                "blob_name": str(row.blob_name),
                "generation": str(row.generation),
                "size_bytes": _optional_int(row.size_bytes),
            }
            for row in candidates.itertuples()
        ],
    }
    plan_id = _plan_fingerprint(core)
    manifest = {
        **core,
        "plan_id": plan_id,
        "generated_at": datetime.now(UTC).isoformat(),
    }

    safe_bucket = _safe_name(bucket)
    stem = f"{safe_bucket}-cleanup-l{level:02d}"
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    geopackage_path = output_dir / f"{stem}-plan.gpkg"
    manifest_path = output_dir / f"{stem}-manifest.json"
    _require_available((geopackage_path, manifest_path), overwrite=overwrite)

    temporary_geopackage = output_dir / f".{stem}-{uuid4().hex}.gpkg"
    temporary_manifest = output_dir / f".{stem}-{uuid4().hex}.json"
    try:
        _write_review_geopackage(
            temporary_geopackage,
            candidates=candidates,
            retained=retained,
            keep_webmercator=keep_webmercator,
            plan_id=plan_id,
            bucket=bucket,
            level=level,
            total_count=total_count,
            candidate_count=candidate_count,
            candidate_size_bytes=candidate_size_bytes,
            progress=progress,
        )
        if progress is not None:
            progress("Writing deletion manifest")
        temporary_manifest.write_text(
            f"{json.dumps(manifest, indent=2, sort_keys=True)}\n",
            encoding="utf-8",
        )
        os.replace(temporary_geopackage, geopackage_path)
        os.replace(temporary_manifest, manifest_path)
    except Exception as exc:
        temporary_geopackage.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        raise CleanupError(f"Could not write cleanup plan: {exc}") from exc

    return CleanupPlanFiles(
        geopackage=geopackage_path,
        manifest=manifest_path,
        plan_id=plan_id,
        total_count=total_count,
        retained_count=total_count - candidate_count,
        candidate_count=candidate_count,
        total_size_bytes=total_size_bytes,
        candidate_size_bytes=candidate_size_bytes,
    )


def load_cleanup_manifest(path: Path) -> dict[str, object]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CleanupError(f"Could not read cleanup manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise CleanupError("Cleanup manifest must contain a JSON object.")

    required = {
        "plan_id",
        "bucket",
        "level",
        "boundary_rule",
        "matrix_set",
        "source_inventory",
        "keep_extent",
        "summary",
        "candidates",
    }
    missing = sorted(required - manifest.keys())
    if missing:
        raise CleanupError(f"Cleanup manifest is missing: {', '.join(missing)}")
    if manifest.get("keep_extent_crs") != "EPSG:3857":
        raise CleanupError("Cleanup manifest keep extent must use EPSG:3857.")
    if manifest["boundary_rule"] == BOUNDARY_RULE:
        size = manifest.get("supertile_size_tiles")
        tolerance = manifest.get("keep_extent_tolerance_meters")
        if type(size) is not int or size != SUPERTILE_SIZE:
            raise CleanupError(f"Cleanup manifest supertile size must be {SUPERTILE_SIZE} tiles.")
        if type(tolerance) not in (int, float) or tolerance != KEEP_EXTENT_TOLERANCE_METERS:
            raise CleanupError(
                "Cleanup manifest keep extent tolerance must be "
                f"{KEEP_EXTENT_TOLERANCE_METERS} meters."
            )
    if not isinstance(manifest["candidates"], list) or not manifest["candidates"]:
        raise CleanupError("Cleanup manifest must contain at least one candidate.")
    candidate_keys: set[tuple[str, str]] = set()
    for candidate in manifest["candidates"]:
        if (
            not isinstance(candidate, dict)
            or not candidate.get("blob_name")
            or not candidate.get("generation")
        ):
            raise CleanupError("Every cleanup candidate requires blob_name and generation.")
        generation = str(candidate["generation"])
        if not generation.isdigit() or int(generation) <= 0:
            raise CleanupError("Every cleanup candidate generation must be a positive integer.")
        key = (str(candidate["blob_name"]), generation)
        if key in candidate_keys:
            raise CleanupError("Cleanup manifest contains a duplicate candidate.")
        candidate_keys.add(key)
    if not isinstance(manifest["summary"], dict) or manifest["summary"].get(
        "candidate_count"
    ) != len(manifest["candidates"]):
        raise CleanupError("Cleanup manifest candidate count does not match its contents.")

    fingerprint_input = {
        key: value for key, value in manifest.items() if key not in {"plan_id", "generated_at"}
    }
    if manifest["plan_id"] != _plan_fingerprint(fingerprint_input):
        raise CleanupError("Cleanup manifest fingerprint does not match its contents.")
    return manifest


def apply_cleanup_manifest(
    path: Path,
    *,
    project: str | None,
    expected_plan_id: str | None = None,
    expected_bucket: str | None = None,
    expected_candidate_count: int | None = None,
    progress: Callable[[], None] | None = None,
    workers: int = MAX_DELETE_WORKERS,
    audit_sync_every: int = DEFAULT_AUDIT_SYNC_EVERY,
    batch_size: int = MAX_DELETE_BATCH_SIZE,
) -> CleanupApplyResult:
    if audit_sync_every < 1:
        raise CleanupError("Audit sync interval must be a positive number of records.")

    manifest = load_cleanup_manifest(path)
    bucket = str(manifest["bucket"])
    plan_id = str(manifest["plan_id"])
    candidates = manifest["candidates"]
    if expected_plan_id is not None and plan_id != expected_plan_id:
        raise CleanupError("Cleanup manifest changed after confirmation (plan ID mismatch).")
    if expected_bucket is not None and bucket != expected_bucket:
        raise CleanupError("Cleanup manifest changed after confirmation (bucket mismatch).")
    if expected_candidate_count is not None and len(candidates) != expected_candidate_count:
        raise CleanupError(
            "Cleanup manifest changed after confirmation (candidate count mismatch)."
        )
    audit_path = path.with_name(f"{path.stem.removesuffix('-manifest')}-audit.jsonl")
    outcomes: Counter[str] = Counter()

    try:
        with (
            audit_path.open("a", encoding="utf-8") as audit_file,
            closing(
                delete_source_objects(
                    bucket_name=bucket,
                    candidates=candidates,
                    project=project,
                    workers=workers,
                    batch_size=batch_size,
                )
            ) as results,
        ):
            unsynced = 0
            try:
                for result in results:
                    record = {
                        "attempted_at": datetime.now(UTC).isoformat(),
                        "plan_id": plan_id,
                        "bucket": bucket,
                        "blob_name": result.blob_name,
                        "generation": result.generation,
                        "outcome": result.outcome,
                        "error": result.error,
                    }
                    audit_file.write(f"{json.dumps(record, sort_keys=True)}\n")
                    unsynced += 1
                    if unsynced == audit_sync_every:
                        unsynced = 0
                        _sync_audit(audit_file)
                    outcomes[result.outcome] += 1
                    if progress is not None:
                        progress()
            finally:
                if unsynced:
                    _sync_audit(audit_file)
    except GCSDeletionError as exc:
        raise CleanupError(str(exc)) from exc
    except OSError as exc:
        raise CleanupError(f"Could not write cleanup audit log: {exc}") from exc

    return CleanupApplyResult(
        audit_path=audit_path,
        deleted_count=outcomes["deleted"],
        already_missing_count=outcomes["already_missing"],
        generation_mismatch_count=outcomes["generation_mismatch"],
        failed_count=outcomes["failed"],
    )


def _sync_audit(audit_file: TextIO) -> None:
    audit_file.flush()
    os.fsync(audit_file.fileno())


def _classify_tiles(
    inventory: gpd.GeoDataFrame,
    keep_extent: Polygon | MultiPolygon,
    *,
    level: int,
    progress: Callable[[int, int], None] | None = None,
) -> NDArray[np.bool_]:
    total = len(inventory)
    candidate_mask = np.empty(total, dtype=np.bool_)
    matrix_size = 2**level
    tile_span = WEBMERCATOR_WORLD_WIDTH / matrix_size
    buffered_keep_extent = keep_extent.buffer(KEEP_EXTENT_TOLERANCE_METERS)
    prepare(buffered_keep_extent)
    if progress is not None:
        progress(0, total)
    for start in range(0, total, CLASSIFICATION_BATCH_SIZE):
        stop = min(start + CLASSIFICATION_BATCH_SIZE, total)
        columns = inventory["column"].iloc[start:stop].to_numpy()
        rows = inventory["row"].iloc[start:stop].to_numpy()
        start_columns = columns // SUPERTILE_SIZE * SUPERTILE_SIZE
        start_rows = rows // SUPERTILE_SIZE * SUPERTILE_SIZE
        end_columns = np.minimum(start_columns + SUPERTILE_SIZE, matrix_size)
        end_rows = np.minimum(start_rows + SUPERTILE_SIZE, matrix_size)
        supertiles = box(
            WEBMERCATOR_ORIGIN_X + start_columns * tile_span,
            WEBMERCATOR_ORIGIN_Y - end_rows * tile_span,
            WEBMERCATOR_ORIGIN_X + end_columns * tile_span,
            WEBMERCATOR_ORIGIN_Y - start_rows * tile_span,
        )
        candidate_mask[start:stop] = disjoint(buffered_keep_extent, supertiles)
        if progress is not None:
            progress(stop, total)
    return candidate_mask


def _load_inventory_level(path: Path, level: int) -> gpd.GeoDataFrame:
    layer_name = _level_table_name(level)
    try:
        available_layers = set(gpd.list_layers(path)["name"])
    except Exception as exc:
        raise CleanupError(f"Could not read inventory GeoPackage: {exc}") from exc
    if layer_name not in available_layers:
        raise CleanupError(f"Inventory has no level {level} layer ({layer_name}).")
    frame = gpd.read_file(path, layer=layer_name)
    required_columns = {
        "bucket",
        "matrix_set",
        "blob_name",
        "generation",
        "size_bytes",
        "level",
        "column",
        "row",
    }
    missing = sorted(required_columns - set(frame.columns))
    if missing:
        raise CleanupError(
            "Inventory must be regenerated before cleanup; missing columns: " + ", ".join(missing)
        )
    if frame.empty:
        raise CleanupError(f"Inventory level {level} contains no tiles.")
    if frame.crs is None or frame.crs.to_epsg() != 3857:
        raise CleanupError("Cleanup requires an EPSG:3857 inventory.")
    if frame["generation"].isna().any() or (frame["generation"].astype(str) == "").any():
        raise CleanupError(
            "Inventory contains tiles without GCS generations; regenerate it before cleanup."
        )
    if level < 0 or not frame["level"].eq(level).all():
        raise CleanupError("Inventory tiles must match the selected non-negative level.")
    matrix_size = 2**level
    for column in ("column", "row"):
        values = frame[column]
        if (
            values.isna().any()
            or values.dtype.kind not in "iu"
            or (values < 0).any()
            or (values >= matrix_size).any()
        ):
            raise CleanupError(f"Inventory contains invalid tile {column} coordinates.")
    return frame


def _load_keep_extent(source: Path | str) -> Polygon | MultiPolygon:
    path, layer = _parse_extent_source(source)
    try:
        if layer is not None:
            layers = gpd.list_layers(path)
            available_layers = [
                str(name)
                for name, geometry_type in zip(layers["name"], layers["geometry_type"], strict=True)
                if geometry_type is not None
            ]
            if layer not in available_layers:
                available = ", ".join(available_layers) or "none"
                raise CleanupError(
                    f"Keep extent layer does not exist: {layer}. Available layers: {available}."
                )
            frame = gpd.read_file(path, layer=layer)
        elif path.suffix.lower() == ".gpkg":
            layers = gpd.list_layers(path)
            vector_layers = [
                str(name)
                for name, geometry_type in zip(layers["name"], layers["geometry_type"], strict=True)
                if geometry_type is not None
            ]
            if len(vector_layers) > 1:
                available = ", ".join(vector_layers)
                raise CleanupError(
                    f"Keep extent GeoPackage has multiple layers ({available}); "
                    f"select one with --extent file.gpkg/layer-name."
                )
            if len(vector_layers) == 1:
                frame = gpd.read_file(path, layer=vector_layers[0])
            else:
                frame = gpd.read_file(path)
        else:
            frame = gpd.read_file(path)
    except CleanupError:
        raise
    except Exception as exc:
        raise CleanupError(f"Could not read keep extent {path}: {exc}") from exc
    if frame.empty or frame.geometry.isna().any() or frame.geometry.is_empty.any():
        raise CleanupError("Keep extent must contain non-empty polygon geometry.")
    if not frame.geometry.geom_type.isin(("Polygon", "MultiPolygon")).all():
        raise CleanupError("Keep extent must contain only Polygon or MultiPolygon geometry.")
    if frame.crs is None or frame.crs.to_epsg() != 3857:
        raise CleanupError("Keep extent must have an EPSG:3857 coordinate reference system.")
    keep_webmercator = union_all(frame.geometry.array)
    if not isinstance(keep_webmercator, (Polygon, MultiPolygon)) or not is_valid(keep_webmercator):
        raise CleanupError("Keep extent geometry must be valid polygon geometry.")
    return keep_webmercator


def _parse_extent_source(source: Path | str) -> tuple[Path, str | None]:
    path = Path(source)
    if path.exists():
        return path, None
    for parent in path.parents:
        if parent.is_file() and parent.suffix.lower() == ".gpkg":
            layer = path.relative_to(parent).as_posix()
            if layer:
                return parent, layer
    return path, None


def _write_review_geopackage(
    path: Path,
    *,
    candidates: gpd.GeoDataFrame,
    retained: gpd.GeoDataFrame,
    keep_webmercator: Polygon | MultiPolygon,
    plan_id: str,
    bucket: str,
    level: int,
    total_count: int,
    candidate_count: int,
    candidate_size_bytes: int,
    progress: Callable[[str], None] | None = None,
) -> None:
    if progress is not None:
        progress(f"Writing candidate tiles ({len(candidates):,})")
    candidates = candidates.copy()
    candidates["plan_id"] = plan_id
    candidates.to_file(path, layer=CANDIDATES_LAYER, driver="GPKG", mode="w")
    if not retained.empty:
        if progress is not None:
            progress(f"Writing retained tiles ({len(retained):,})")
        retained = retained.copy()
        retained["plan_id"] = plan_id
        retained.to_file(path, layer=RETAINED_TILES_LAYER, driver="GPKG", mode="a")

    common = {
        "plan_id": plan_id,
        "bucket": bucket,
        "level": level,
        "total_count": total_count,
        "candidate_count": candidate_count,
        "candidate_size_bytes": candidate_size_bytes,
        "boundary_rule": BOUNDARY_RULE,
        "supertile_size_tiles": SUPERTILE_SIZE,
        "keep_extent_tolerance_meters": KEEP_EXTENT_TOLERANCE_METERS,
    }
    if progress is not None:
        progress("Writing keep extent")
    keep_frame = gpd.GeoDataFrame([{**common, "geom": keep_webmercator}], geometry="geom", crs=3857)
    keep_frame.to_file(path, layer=KEEP_EXTENT_LAYER, driver="GPKG", mode="a")
    if progress is not None:
        progress(f"Dissolving candidate tiles ({len(candidates):,})")
    candidate_extent = union_all(candidates.geometry.array)
    if progress is not None:
        progress("Writing candidate extent")
    extent_frame = gpd.GeoDataFrame(
        [{**common, "geom": candidate_extent}], geometry="geom", crs=3857
    )
    extent_frame.to_file(path, layer=CANDIDATE_EXTENT_LAYER, driver="GPKG", mode="a")


def _single_text_value(frame: gpd.GeoDataFrame, column: str) -> str:
    values = {str(value) for value in frame[column].dropna().unique()}
    if len(values) != 1:
        raise CleanupError(f"Inventory level must contain exactly one {column} value.")
    return values.pop()


def _sum_sizes(frame: gpd.GeoDataFrame) -> int:
    return sum(_optional_int(value) or 0 for value in frame["size_bytes"])


def _optional_int(value: object) -> int | None:
    if value is None or value != value:
        return None
    return int(value)


def _plan_fingerprint(value: dict[str, object]) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_available(paths: tuple[Path, ...], *, overwrite: bool) -> None:
    existing = [path for path in paths if path.exists()]
    if existing and not overwrite:
        raise CleanupError(
            f"Cleanup plan already exists: {existing[0]}. Pass --overwrite to replace it."
        )


def _safe_name(value: str) -> str:
    return "".join(
        character if character.isalnum() or character in {"-", "_", "."} else "_"
        for character in value
    )
