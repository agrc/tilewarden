import json
from contextlib import nullcontext

import geopandas as gpd
import pytest
from shapely import Polygon, box
from shapely.geometry import shape

from tilewarden import cleanup
from tilewarden.cleanup import (
    CANDIDATE_EXTENT_LAYER,
    CANDIDATES_LAYER,
    KEEP_EXTENT_LAYER,
    RETAINED_TILES_LAYER,
    CleanupError,
    apply_cleanup_manifest,
    create_cleanup_plan,
    load_cleanup_manifest,
)
from tilewarden.footprints import webmercator_tile_bounds, webmercator_tile_ring
from tilewarden.gcs import DeletionResult
from tilewarden.inventory import SourceObject, Tile, build_inventory
from tilewarden.output import write_inventory_outputs


def write_inventory(tmp_path, *, with_generations=True):
    inventory = build_inventory(
        [
            SourceObject(
                "Terrain/6/1/1",
                None,
                None,
                "100" if with_generations else None,
                10,
            ),
            SourceObject("Terrain/6/15/1", None, None, "101", 20),
            SourceObject("Terrain/6/33/33", None, None, "102", 30),
        ],
        layout="auto",
        level_filter=None,
    )
    output_files, _summary_path, _summary = write_inventory_outputs(
        inventory,
        output_dir=tmp_path / "inventory",
        bucket="example-bucket",
        prefix="Terrain/",
        layout="auto",
        matrix_set="webmercator",
        levels_option="6",
        processing_time_seconds=0.1,
    )
    return output_files[6]


def write_keep_extent(tmp_path, tile):
    return write_keep_geopackage(tmp_path, tile)


def write_keep_geopackage(tmp_path, tile, *, layers=("keep",)):
    polygon = Polygon(webmercator_tile_ring(tile))
    frame = gpd.GeoDataFrame([{"geometry": polygon}], crs=3857)
    path = tmp_path / "keep.gpkg"
    for index, layer in enumerate(layers):
        frame.to_file(path, layer=layer, driver="GPKG", mode="w" if index == 0 else "a")
    return path


def test_cleanup_plan_accepts_inline_single_layer_geopackage(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_geopackage(tmp_path, Tile(6, 1, 1, "", None, None))

    result = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=f"{extent_path}/keep",
        output_dir=tmp_path / "cleanup",
    )

    assert result.candidate_count == 1


def test_cleanup_plan_requires_layer_for_ambiguous_geopackage(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_geopackage(
        tmp_path,
        Tile(6, 1, 1, "", None, None),
        layers=("first", "second"),
    )

    with pytest.raises(CleanupError, match="multiple layers"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_rejects_missing_geopackage_layer(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_geopackage(tmp_path, Tile(6, 1, 1, "", None, None))

    with pytest.raises(CleanupError, match="does not exist"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=f"{extent_path}/missing",
            output_dir=tmp_path / "cleanup",
        )


def test_create_cleanup_plan_writes_review_layers_and_guarded_manifest(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    stages = []
    classified = []

    result = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
        progress=stages.append,
        classification_progress=lambda completed, total: classified.append((completed, total)),
    )

    assert stages == [
        "Reading level 6 inventory",
        "Reading keep extent",
        "Classifying 3 tiles",
        "Selecting and sorting tiles",
        "Building deletion manifest (candidates: 1)",
        "Writing candidate tiles (1)",
        "Writing retained tiles (2)",
        "Writing keep extent",
        "Dissolving candidate tiles (1)",
        "Writing candidate extent",
        "Writing deletion manifest",
    ]
    assert classified == [(0, 3), (3, 3)]
    assert result.total_count == 3
    assert result.retained_count == 2
    assert result.candidate_count == 1
    assert result.total_size_bytes == 60
    assert result.candidate_size_bytes == 30
    assert set(gpd.list_layers(result.geopackage)["name"]) == {
        CANDIDATES_LAYER,
        CANDIDATE_EXTENT_LAYER,
        KEEP_EXTENT_LAYER,
        RETAINED_TILES_LAYER,
    }
    candidates = gpd.read_file(result.geopackage, layer=CANDIDATES_LAYER)
    assert candidates["blob_name"].tolist() == ["Terrain/6/33/33"]
    assert candidates["generation"].tolist() == ["102"]
    retained = gpd.read_file(result.geopackage, layer=RETAINED_TILES_LAYER)
    assert retained["blob_name"].tolist() == ["Terrain/6/1/1", "Terrain/6/15/1"]
    assert retained["generation"].tolist() == ["100", "101"]
    assert retained["plan_id"].tolist() == [result.plan_id, result.plan_id]
    manifest = load_cleanup_manifest(result.manifest)
    assert manifest["plan_id"] == result.plan_id
    assert "schema_version" not in manifest
    assert manifest["keep_extent_crs"] == "EPSG:3857"
    assert manifest["boundary_rule"] == "retain_supertiles_intersecting_or_touching"
    assert manifest["supertile_size_tiles"] == 16
    assert manifest["keep_extent_tolerance_meters"] == 0.02
    keep = gpd.read_file(result.geopackage, layer=KEEP_EXTENT_LAYER)
    assert keep.crs.to_epsg() == 3857
    assert keep["boundary_rule"].iloc[0] == manifest["boundary_rule"]
    assert keep["supertile_size_tiles"].iloc[0] == 16
    assert keep["keep_extent_tolerance_meters"].iloc[0] == 0.02
    assert shape(manifest["keep_extent"]).equals_exact(
        Polygon(webmercator_tile_ring(Tile(6, 1, 1, "", None, None))), 0
    )
    assert keep.geometry.iloc[0].equals_exact(shape(manifest["keep_extent"]), 0)
    assert manifest["summary"]["candidate_size_bytes"] == 30
    assert manifest["candidates"][0] == {
        "blob_name": "Terrain/6/33/33",
        "generation": "102",
        "size_bytes": 30,
    }


def test_classification_retains_entire_intersecting_supertile_even_with_missing_tiles():
    tiles = [Tile(6, x, y, "", None, None) for x, y in [(15, 5), (16, 5), (31, 15), (32, 5)]]
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column for tile in tiles], "row": [tile.row for tile in tiles]},
        geometry=[Polygon(webmercator_tile_ring(tile)) for tile in tiles],
        crs=3857,
    )
    keep = Polygon(webmercator_tile_ring(Tile(6, 20, 5, "", None, None))).buffer(-1)

    mask = cleanup._classify_tiles(inventory, keep, level=6)

    assert mask.tolist() == [True, False, False, True]


def test_classification_retains_supertiles_that_touch_keep_extent():
    tiles = [Tile(6, x, 5, "", None, None) for x in (15, 16, 32)]
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column for tile in tiles], "row": [tile.row for tile in tiles]},
        geometry=[Polygon(webmercator_tile_ring(tile)) for tile in tiles],
        crs=3857,
    )
    left, bottom, right, top = webmercator_tile_bounds(Tile(6, 16, 5, "", None, None))
    keep = box(left, bottom + 1, right - 1, top - 1)

    assert cleanup._classify_tiles(inventory, keep, level=6).tolist() == [False, False, True]


def test_classification_clips_supertile_to_low_zoom_world():
    tile = Tile(2, 0, 0, "", None, None)
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column], "row": [tile.row]},
        geometry=[Polygon(webmercator_tile_ring(tile))],
        crs=3857,
    )
    outside_world = box(21_000_000, 21_000_000, 22_000_000, 22_000_000)

    assert cleanup._classify_tiles(inventory, outside_world, level=2).tolist() == [True]


def test_classification_preserves_world_when_low_zoom_supertile_intersects():
    tiles = [Tile(2, x, y, "", None, None) for x, y in [(0, 0), (3, 3)]]
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column for tile in tiles], "row": [tile.row for tile in tiles]},
        geometry=[Polygon(webmercator_tile_ring(tile)) for tile in tiles],
        crs=3857,
    )
    keep = Polygon(webmercator_tile_ring(tiles[0])).buffer(-1)

    assert cleanup._classify_tiles(inventory, keep, level=2).tolist() == [False, False]


def test_classification_preserves_esri_boundary_despite_grid_rounding():
    tile = Tile(19, 80144, 179328, "", None, None)
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column], "row": [tile.row]},
        geometry=[Polygon(webmercator_tile_ring(tile))],
        crs=3857,
    )
    esri_origin = -20037508.342787001
    esri_resolution = 0.29858214164761698
    esri_boundary = esri_origin + tile.column * 256 * esri_resolution
    _, bottom, _, top = webmercator_tile_bounds(tile)
    keep = box(esri_boundary - 1, bottom + 1, esri_boundary, top - 1)

    assert cleanup._classify_tiles(inventory, keep, level=19).tolist() == [False]


def test_classification_deletes_supertile_inside_keep_extent_hole():
    tiles = [Tile(6, x, y, "", None, None) for x, y in [(16, 16), (32, 32)]]
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column for tile in tiles], "row": [tile.row for tile in tiles]},
        geometry=[Polygon(webmercator_tile_ring(tile)) for tile in tiles],
        crs=3857,
    )
    left, _, _, top = webmercator_tile_bounds(tiles[1])
    _, bottom, right, _ = webmercator_tile_bounds(Tile(6, 47, 47, "", None, None))
    hole = box(left - 1, bottom - 1, right + 1, top + 1)
    outer = box(-20_037_508, -20_037_508, 20_037_508, 20_037_508)
    keep = Polygon(outer.exterior.coords, [hole.exterior.coords])

    assert cleanup._classify_tiles(inventory, keep, level=6).tolist() == [False, True]


@pytest.mark.parametrize("column,value", [("column", -1), ("row", 64), ("level", 5)])
def test_cleanup_plan_rejects_invalid_tile_coordinates(tmp_path, column, value):
    inventory_path = write_inventory(tmp_path)
    inventory = gpd.read_file(inventory_path, layer="tile_footprints_l06")
    inventory[column] = value
    inventory_path = tmp_path / "invalid-inventory.gpkg"
    inventory.to_file(inventory_path, layer="tile_footprints_l06", driver="GPKG")
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))

    with pytest.raises(CleanupError, match="Inventory.*(coordinates|level)"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


@pytest.mark.parametrize("show_progress", [False, True])
def test_classification_batches_preserve_row_order(monkeypatch, show_progress):
    tiles = [
        Tile(6, x, y, "", None, None) for x, y in [(33, 1), (16, 1), (0, 1), (15, 15), (48, 1)]
    ]
    keep = Polygon(webmercator_tile_ring(Tile(6, 1, 1, "", None, None))).buffer(-1)
    inventory = gpd.GeoDataFrame(
        {"column": [tile.column for tile in tiles], "row": [tile.row for tile in tiles]},
        geometry=[Polygon(webmercator_tile_ring(tile)) for tile in tiles],
        index=[8, 3, 15, 2, 21],
        crs=3857,
    )
    monkeypatch.setattr(cleanup, "CLASSIFICATION_BATCH_SIZE", 2)
    updates = []

    mask = cleanup._classify_tiles(
        inventory,
        keep,
        level=6,
        progress=(lambda completed, total: updates.append((completed, total)))
        if show_progress
        else None,
    )

    assert mask.tolist() == [True, True, False, False, True]
    assert inventory[mask].index.tolist() == [8, 3, 21]
    assert inventory[~mask].index.tolist() == [15, 2]
    assert updates == ([(0, 5), (2, 5), (4, 5), (5, 5)] if show_progress else [])


@pytest.mark.parametrize("crs", [4326, None])
def test_cleanup_plan_rejects_non_webmercator_or_missing_crs(tmp_path, crs):
    inventory_path = write_inventory(tmp_path)
    frame = gpd.GeoDataFrame(
        [{"geometry": Polygon(webmercator_tile_ring(Tile(6, 1, 1, "", None, None)))}],
        crs=crs,
    )
    extent_path = tmp_path / "wrong-crs.gpkg"
    frame.to_file(extent_path, layer="keep", driver="GPKG")

    with pytest.raises(CleanupError, match="EPSG:3857"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_manifest_rejects_wrong_extent_crs(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    result = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    manifest["keep_extent_crs"] = "EPSG:4326"
    result.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CleanupError, match="EPSG:3857"):
        load_cleanup_manifest(result.manifest)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("supertile_size_tiles", None, "supertile size"),
        ("supertile_size_tiles", True, "supertile size"),
        ("supertile_size_tiles", 8, "supertile size"),
        ("keep_extent_tolerance_meters", None, "keep extent tolerance"),
        ("keep_extent_tolerance_meters", "0.02", "keep extent tolerance"),
        ("keep_extent_tolerance_meters", -1, "keep extent tolerance"),
        ("keep_extent_tolerance_meters", float("nan"), "keep extent tolerance"),
    ],
)
def test_cleanup_manifest_rejects_invalid_supertile_metadata(tmp_path, field, value, error):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    result = create_cleanup_plan(
        inventory_path, level=6, extent_path=extent_path, output_dir=tmp_path / "cleanup"
    )
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    if value is None:
        del manifest[field]
    else:
        manifest[field] = value
    manifest["plan_id"] = cleanup._plan_fingerprint(
        {key: value for key, value in manifest.items() if key not in {"plan_id", "generated_at"}}
    )
    result.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CleanupError, match=error):
        load_cleanup_manifest(result.manifest)


def test_cleanup_manifest_accepts_legacy_boundary_rule_without_supertile_metadata(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    result = create_cleanup_plan(
        inventory_path, level=6, extent_path=extent_path, output_dir=tmp_path / "cleanup"
    )
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    manifest["boundary_rule"] = "retain_intersecting_or_touching"
    del manifest["supertile_size_tiles"]
    del manifest["keep_extent_tolerance_meters"]
    manifest["plan_id"] = cleanup._plan_fingerprint(
        {key: value for key, value in manifest.items() if key not in {"plan_id", "generated_at"}}
    )
    result.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    assert load_cleanup_manifest(result.manifest) == manifest


def test_cleanup_plan_rejects_non_webmercator_matrix_set(tmp_path):
    inventory_path = write_inventory(tmp_path)
    inventory = gpd.read_file(inventory_path, layer="tile_footprints_l06")
    inventory["matrix_set"] = "other"
    inventory_path = tmp_path / "invalid-matrix.gpkg"
    inventory.to_file(inventory_path, layer="tile_footprints_l06", driver="GPKG")

    with pytest.raises(CleanupError, match="Unsupported matrix set for cleanup: other"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=tmp_path / "unused.gpkg",
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_rejects_wgs84_geojson(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = tmp_path / "keep.geojson"
    extent_path.write_text(
        json.dumps(
            {
                "type": "Polygon",
                "coordinates": [[[-110, 39], [-109, 39], [-109, 40], [-110, 39]]],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CleanupError, match="EPSG:3857"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_keeps_tiles_that_only_touch_extent(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))

    result = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )

    candidates = gpd.read_file(result.geopackage, layer=CANDIDATES_LAYER)
    assert "Terrain/6/15/1" not in candidates["blob_name"].tolist()


def test_cleanup_plan_requires_generations(tmp_path):
    inventory_path = write_inventory(tmp_path, with_generations=False)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))

    with pytest.raises(CleanupError, match="without GCS generations"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_requires_explicit_delete_all_override(tmp_path):
    inventory_path = write_inventory(tmp_path)
    polygon = Polygon(webmercator_tile_ring(Tile(6, 50, 50, "", None, None))).buffer(-1000)
    extent_path = tmp_path / "keep.gpkg"
    gpd.GeoDataFrame([{"geometry": polygon}], crs=3857).to_file(
        extent_path, layer="keep", driver="GPKG"
    )

    with pytest.raises(CleanupError, match="--allow-delete-all"):
        create_cleanup_plan(
            inventory_path,
            level=6,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_manifest_rejects_modified_candidates(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    result = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    manifest["candidates"][0]["blob_name"] = "different/object"
    result.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CleanupError, match="fingerprint"):
        load_cleanup_manifest(result.manifest)


def test_apply_cleanup_manifest_audits_every_outcome(monkeypatch, tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    plan = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )

    def fake_delete_source_objects(*, bucket_name, candidates, project, workers, batch_size):
        assert bucket_name == "example-bucket"
        assert candidates == [
            {"blob_name": "Terrain/6/33/33", "generation": "102", "size_bytes": 30}
        ]
        assert project == "proj"
        assert workers == 8
        assert batch_size == 50
        yield DeletionResult("Terrain/6/33/33", "102", "generation_mismatch")
        yield DeletionResult("other", "200", "failed", "permission denied")

    monkeypatch.setattr("tilewarden.cleanup.delete_source_objects", fake_delete_source_objects)
    progress = []

    result = apply_cleanup_manifest(
        plan.manifest,
        project="proj",
        progress=lambda: progress.append("updated"),
        workers=8,
        batch_size=50,
    )

    records = [
        json.loads(line) for line in result.audit_path.read_text(encoding="utf-8").splitlines()
    ]
    assert result.generation_mismatch_count == 1
    assert result.failed_count == 1
    assert result.deleted_count == 0
    assert progress == ["updated", "updated"]
    assert [record["outcome"] for record in records] == [
        "generation_mismatch",
        "failed",
    ]
    assert records[0]["plan_id"] == plan.plan_id


@pytest.mark.parametrize(
    ("sync_every", "interrupt_after", "sync_counts"),
    [(1, None, [1, 2, 3, 4, 5]), (2, None, [2, 4, 5]), (2, 3, [2, 3])],
)
def test_apply_syncs_audit_groups_including_partial_group(
    monkeypatch, tmp_path, sync_every, interrupt_after, sync_counts
):
    candidates = [{"blob_name": f"tile/{i}", "generation": "100"} for i in range(5)]
    monkeypatch.setattr(
        "tilewarden.cleanup.load_cleanup_manifest",
        lambda _: {"bucket": "tiles", "plan_id": "test", "candidates": candidates},
    )
    monkeypatch.setattr(
        "tilewarden.cleanup.delete_source_objects",
        lambda **_: (
            DeletionResult(candidate["blob_name"], "100", "deleted") for candidate in candidates
        ),
    )
    audit_path = tmp_path / "cleanup-audit.jsonl"
    records_at_sync = []
    monkeypatch.setattr(
        "tilewarden.cleanup.os.fsync",
        lambda _: records_at_sync.append(audit_path.read_text().count("\n")),
    )
    progress_count = 0

    def update_progress():
        nonlocal progress_count
        progress_count += 1
        if progress_count == interrupt_after:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) if interrupt_after else nullcontext():
        apply_cleanup_manifest(
            tmp_path / "cleanup-manifest.json",
            project=None,
            audit_sync_every=sync_every,
            progress=update_progress,
        )

    assert records_at_sync == sync_counts
    assert progress_count == sync_counts[-1]


def test_apply_cleanup_manifest_rejects_scope_changed_after_confirmation(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(6, 1, 1, "", None, None))
    plan = create_cleanup_plan(
        inventory_path,
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )

    with pytest.raises(CleanupError, match="candidate count mismatch"):
        apply_cleanup_manifest(
            plan.manifest,
            project=None,
            expected_plan_id=plan.plan_id,
            expected_bucket="example-bucket",
            expected_candidate_count=2,
        )
