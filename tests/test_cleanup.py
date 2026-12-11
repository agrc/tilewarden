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
from tilewarden.footprints import webmercator_tile_ring
from tilewarden.gcs import DeletionResult
from tilewarden.inventory import SourceObject, Tile, build_inventory
from tilewarden.output import write_inventory_outputs


def write_inventory(tmp_path, *, with_generations=True):
    inventory = build_inventory(
        [
            SourceObject(
                "Terrain/2/0/0",
                None,
                None,
                "100" if with_generations else None,
                10,
            ),
            SourceObject("Terrain/2/1/0", None, None, "101", 20),
            SourceObject("Terrain/2/3/3", None, None, "102", 30),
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
        levels_option="2",
        processing_time_seconds=0.1,
    )
    return output_files[2]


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
    extent_path = write_keep_geopackage(tmp_path, Tile(2, 0, 0, "", None, None))

    result = create_cleanup_plan(
        inventory_path,
        level=2,
        extent_path=f"{extent_path}/keep",
        output_dir=tmp_path / "cleanup",
    )

    assert result.candidate_count == 1


def test_cleanup_plan_requires_layer_for_ambiguous_geopackage(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_geopackage(
        tmp_path,
        Tile(2, 0, 0, "", None, None),
        layers=("first", "second"),
    )

    with pytest.raises(CleanupError, match="multiple layers"):
        create_cleanup_plan(
            inventory_path,
            level=2,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_rejects_missing_geopackage_layer(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_geopackage(tmp_path, Tile(2, 0, 0, "", None, None))

    with pytest.raises(CleanupError, match="does not exist"):
        create_cleanup_plan(
            inventory_path,
            level=2,
            extent_path=f"{extent_path}/missing",
            output_dir=tmp_path / "cleanup",
        )


def test_create_cleanup_plan_writes_review_layers_and_guarded_manifest(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))
    stages = []
    classified = []

    result = create_cleanup_plan(
        inventory_path,
        level=2,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
        progress=stages.append,
        classification_progress=lambda completed, total: classified.append((completed, total)),
    )

    assert stages == [
        "Reading level 2 inventory",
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
    assert candidates["blob_name"].tolist() == ["Terrain/2/3/3"]
    assert candidates["generation"].tolist() == ["102"]
    retained = gpd.read_file(result.geopackage, layer=RETAINED_TILES_LAYER)
    assert retained["blob_name"].tolist() == ["Terrain/2/0/0", "Terrain/2/1/0"]
    assert retained["generation"].tolist() == ["100", "101"]
    assert retained["plan_id"].tolist() == [result.plan_id, result.plan_id]
    manifest = load_cleanup_manifest(result.manifest)
    assert manifest["plan_id"] == result.plan_id
    assert "schema_version" not in manifest
    assert manifest["keep_extent_crs"] == "EPSG:3857"
    keep = gpd.read_file(result.geopackage, layer=KEEP_EXTENT_LAYER)
    assert keep.crs.to_epsg() == 3857
    assert shape(manifest["keep_extent"]).equals_exact(
        Polygon(webmercator_tile_ring(Tile(2, 0, 0, "", None, None))), 0
    )
    assert keep.geometry.iloc[0].equals_exact(shape(manifest["keep_extent"]), 0)
    assert manifest["summary"]["candidate_size_bytes"] == 30
    assert manifest["candidates"][0] == {
        "blob_name": "Terrain/2/3/3",
        "generation": "102",
        "size_bytes": 30,
    }


@pytest.mark.parametrize("show_progress", [False, True])
def test_classification_batches_preserve_boundaries_holes_and_row_order(monkeypatch, show_progress):
    keep = Polygon(
        [(0, 0), (10, 0), (10, 10), (0, 10)],
        holes=[[(3, 3), (7, 3), (7, 7), (3, 7)]],
    )
    inventory = gpd.GeoDataFrame(
        geometry=[
            box(11, 0, 12, 1),
            box(10, 0, 11, 1),
            box(-1, -1, 1, 1),
            box(1, 1, 2, 2),
            box(4, 4, 5, 5),
        ],
        index=[8, 3, 15, 2, 21],
        crs=3857,
    )
    monkeypatch.setattr(cleanup, "CLASSIFICATION_BATCH_SIZE", 2)
    updates = []

    mask = cleanup._classify_tiles(
        inventory,
        keep,
        progress=(lambda completed, total: updates.append((completed, total)))
        if show_progress
        else None,
    )

    assert mask.tolist() == [True, False, False, False, True]
    assert inventory[mask].index.tolist() == [8, 21]
    assert inventory[~mask].index.tolist() == [3, 15, 2]
    assert updates == ([(0, 5), (2, 5), (4, 5), (5, 5)] if show_progress else [])


@pytest.mark.parametrize("crs", [4326, None])
def test_cleanup_plan_rejects_non_webmercator_or_missing_crs(tmp_path, crs):
    inventory_path = write_inventory(tmp_path)
    frame = gpd.GeoDataFrame(
        [{"geometry": Polygon(webmercator_tile_ring(Tile(2, 0, 0, "", None, None)))}],
        crs=crs,
    )
    extent_path = tmp_path / "wrong-crs.gpkg"
    frame.to_file(extent_path, layer="keep", driver="GPKG")

    with pytest.raises(CleanupError, match="EPSG:3857"):
        create_cleanup_plan(
            inventory_path,
            level=2,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_manifest_rejects_wrong_extent_crs(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))
    result = create_cleanup_plan(
        inventory_path,
        level=2,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    manifest["keep_extent_crs"] = "EPSG:4326"
    result.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(CleanupError, match="EPSG:3857"):
        load_cleanup_manifest(result.manifest)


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
            level=2,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_keeps_tiles_that_only_touch_extent(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))

    result = create_cleanup_plan(
        inventory_path,
        level=2,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )

    candidates = gpd.read_file(result.geopackage, layer=CANDIDATES_LAYER)
    assert "Terrain/2/1/0" not in candidates["blob_name"].tolist()


def test_cleanup_plan_requires_generations(tmp_path):
    inventory_path = write_inventory(tmp_path, with_generations=False)
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))

    with pytest.raises(CleanupError, match="without GCS generations"):
        create_cleanup_plan(
            inventory_path,
            level=2,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_plan_requires_explicit_delete_all_override(tmp_path):
    inventory_path = write_inventory(tmp_path)
    polygon = Polygon(webmercator_tile_ring(Tile(2, 2, 2, "", None, None))).buffer(-1000)
    extent_path = tmp_path / "keep.gpkg"
    gpd.GeoDataFrame([{"geometry": polygon}], crs=3857).to_file(
        extent_path, layer="keep", driver="GPKG"
    )

    with pytest.raises(CleanupError, match="--allow-delete-all"):
        create_cleanup_plan(
            inventory_path,
            level=2,
            extent_path=extent_path,
            output_dir=tmp_path / "cleanup",
        )


def test_cleanup_manifest_rejects_modified_candidates(tmp_path):
    inventory_path = write_inventory(tmp_path)
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))
    result = create_cleanup_plan(
        inventory_path,
        level=2,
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
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))
    plan = create_cleanup_plan(
        inventory_path,
        level=2,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )

    def fake_delete_source_objects(*, bucket_name, candidates, project, workers, batch_size):
        assert bucket_name == "example-bucket"
        assert candidates == [{"blob_name": "Terrain/2/3/3", "generation": "102", "size_bytes": 30}]
        assert project == "proj"
        assert workers == 8
        assert batch_size == 50
        yield DeletionResult("Terrain/2/3/3", "102", "generation_mismatch")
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
    extent_path = write_keep_extent(tmp_path, Tile(2, 0, 0, "", None, None))
    plan = create_cleanup_plan(
        inventory_path,
        level=2,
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
