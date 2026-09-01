"""GeoPackage writer for per-level tile footprint layers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from itertools import groupby
from pathlib import Path

import geopandas as gpd
from shapely import MultiPolygon, Polygon, coverage_union_all, get_parts, union_all

from tilewarden.footprints import (
    WEBMERCATOR_ORIGIN_X,
    WEBMERCATOR_ORIGIN_Y,
    WEBMERCATOR_WKID,
    WEBMERCATOR_WORLD_WIDTH,
    webmercator_tile_ring,
)
from tilewarden.inventory import Tile


def write_inventory_geopackage(
    *,
    output_dir: Path,
    bucket: str,
    prefix: str,
    layout: str,
    matrix_set: str,
    tiles_by_level: dict[int, list[Tile]],
    progress: Callable[[], None] | None = None,
) -> Path:
    path = output_dir / f"{_safe_name(bucket)}-tile-footprints.gpkg"
    if path.exists():
        path.unlink()

    extent_rows: list[dict[str, object]] = []
    for index, (level, tiles) in enumerate(sorted(tiles_by_level.items())):
        extent_rows.append(
            _write_level_layer(
                path,
                level=level,
                bucket=bucket,
                prefix=prefix,
                layout=layout,
                matrix_set=matrix_set,
                tiles=tiles,
                progress=progress,
                append=index > 0,
            )
        )

    extent_frame = gpd.GeoDataFrame(
        extent_rows,
        geometry="geom",
        crs=f"EPSG:{WEBMERCATOR_WKID}",
    )
    extent_frame.to_file(path, layer="tile_extents", driver="GPKG", mode="a")

    return path


def _level_table_name(level: int) -> str:
    return f"tile_footprints_l{level:02d}"


def _write_level_layer(
    path: Path,
    *,
    level: int,
    bucket: str,
    prefix: str,
    layout: str,
    matrix_set: str,
    tiles: list[Tile],
    progress: Callable[[], None] | None,
    append: bool,
) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    first_tile = tiles[0]
    min_column = max_column = first_tile.column
    min_row = max_row = first_tile.row
    min_date_created = max_date_created = first_tile.date_created
    min_date_last_modified = max_date_last_modified = first_tile.date_last_modified
    for tile in tiles:
        rows.append(
            {
                "bucket": bucket,
                "prefix": prefix,
                "layout": layout,
                "matrix_set": matrix_set,
                "level": tile.level,
                "column": tile.column,
                "row": tile.row,
                "blob_name": tile.blob_name,
                "generation": tile.generation,
                "size_bytes": tile.size_bytes,
                "date_created": _isoformat(tile.date_created),
                "date_last_modified": _isoformat(tile.date_last_modified),
                "wkid": WEBMERCATOR_WKID,
                "geom": Polygon(webmercator_tile_ring(tile)),
            }
        )
        min_column = min(min_column, tile.column)
        max_column = max(max_column, tile.column)
        min_row = min(min_row, tile.row)
        max_row = max(max_row, tile.row)
        min_date_created, max_date_created = _updated_range(
            min_date_created,
            max_date_created,
            tile.date_created,
        )
        min_date_last_modified, max_date_last_modified = _updated_range(
            min_date_last_modified,
            max_date_last_modified,
            tile.date_last_modified,
        )
        if progress is not None:
            progress()

    frame = gpd.GeoDataFrame(rows, geometry="geom", crs=f"EPSG:{WEBMERCATOR_WKID}")
    frame.to_file(
        path,
        layer=_level_table_name(level),
        driver="GPKG",
        mode="a" if append else "w",
    )

    extent_geometry = _dissolved_tile_extent(level, tiles)
    return {
        "bucket": bucket,
        "prefix": prefix,
        "layout": layout,
        "matrix_set": matrix_set,
        "level": level,
        "tile_count": len(tiles),
        "min_column": min_column,
        "max_column": max_column,
        "min_row": min_row,
        "max_row": max_row,
        "min_date_created": _isoformat(min_date_created),
        "max_date_created": _isoformat(max_date_created),
        "min_date_last_modified": _isoformat(min_date_last_modified),
        "max_date_last_modified": _isoformat(max_date_last_modified),
        "wkid": WEBMERCATOR_WKID,
        "geom": extent_geometry,
    }


def _dissolved_tile_extent(level: int, tiles: list[Tile]) -> MultiPolygon:
    return _dissolved_coordinate_extent(
        level,
        ((tile.row, tile.column) for tile in tiles),
    )


def _dissolved_coordinate_extent(
    level: int,
    coordinates: Iterable[tuple[int, int]],
) -> MultiPolygon:
    rectangles: list[Polygon] = []
    active_runs: dict[tuple[int, int], int] = {}
    previous_row: int | None = None

    for row, row_coordinates in groupby(coordinates, key=lambda coordinate: coordinate[0]):
        columns: list[int] = []
        previous_column: int | None = None
        for _row, column in row_coordinates:
            if column != previous_column:
                columns.append(column)
                previous_column = column

        runs = _consecutive_runs(columns)
        if previous_row is None or row != previous_row + 1:
            rectangles.extend(
                _run_rectangles(
                    level,
                    active_runs,
                    previous_row if previous_row is not None else row,
                )
            )
            active_runs.clear()

        for run, start_row in list(active_runs.items()):
            if run not in runs:
                rectangles.append(_tile_rectangle(level, run, start_row, previous_row))
                del active_runs[run]
        for run in runs:
            active_runs.setdefault(run, row)
        previous_row = row

    if previous_row is not None:
        rectangles.extend(_run_rectangles(level, active_runs, previous_row))

    extent = union_all(get_parts(coverage_union_all(rectangles)))
    return MultiPolygon([extent]) if isinstance(extent, Polygon) else extent


def _consecutive_runs(columns: list[int]) -> set[tuple[int, int]]:
    runs: set[tuple[int, int]] = set()
    start = previous = columns[0]
    for column in columns[1:]:
        if column != previous + 1:
            runs.add((start, previous))
            start = column
        previous = column
    runs.add((start, previous))
    return runs


def _run_rectangles(
    level: int,
    active_runs: dict[tuple[int, int], int],
    end_row: int,
) -> list[Polygon]:
    return [
        _tile_rectangle(level, run, start_row, end_row) for run, start_row in active_runs.items()
    ]


def _tile_rectangle(
    level: int,
    column_run: tuple[int, int],
    start_row: int,
    end_row: int | None,
) -> Polygon:
    tile_span = WEBMERCATOR_WORLD_WIDTH / 2**level
    start_column, end_column = column_run
    left = WEBMERCATOR_ORIGIN_X + start_column * tile_span
    right = WEBMERCATOR_ORIGIN_X + (end_column + 1) * tile_span
    top = WEBMERCATOR_ORIGIN_Y - start_row * tile_span
    last_row = end_row if end_row is not None else start_row
    bottom = WEBMERCATOR_ORIGIN_Y - (last_row + 1) * tile_span
    return Polygon(((left, bottom), (left, top), (right, top), (right, bottom), (left, bottom)))


def _updated_range(
    minimum: datetime | None,
    maximum: datetime | None,
    value: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    if value is None:
        return minimum, maximum
    if minimum is None or value < minimum:
        minimum = value
    if maximum is None or value > maximum:
        maximum = value
    return minimum, maximum


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _safe_name(value: str) -> str:
    return "".join(
        character if character.isalnum() or character in {"-", "_", "."} else "_"
        for character in value
    )
