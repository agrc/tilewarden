import json
import sqlite3
import threading
import urllib.request

import geopandas as gpd
import pytest
from shapely import Polygon

from tilewarden import viewer
from tilewarden.cleanup import create_cleanup_plan
from tilewarden.footprints import webmercator_tile_bounds, webmercator_tile_ring
from tilewarden.inventory import SourceObject, Tile, build_inventory
from tilewarden.output import write_inventory_outputs
from tilewarden.viewer import MAX_TILE_FEATURES, ViewerError, create_app, make_server


@pytest.fixture
def viewer_app(tmp_path):
    inventory = build_inventory(
        [
            SourceObject("Terrain/2/0/0", None, None),
            SourceObject("Terrain/2/1/0", None, None),
            SourceObject("Terrain/2/3/3", None, None),
        ],
        layout="auto",
        level_filter=None,
    )
    output_files, _summary_path, _summary = write_inventory_outputs(
        inventory,
        output_dir=tmp_path,
        bucket="example-bucket",
        prefix="Terrain/",
        layout="auto",
        matrix_set="webmercator",
        levels_option=None,
        processing_time_seconds=0.1,
    )
    return create_app(output_files[2])


@pytest.fixture
def cleanup_viewer_app(tmp_path):
    inventory = build_inventory(
        [
            SourceObject("Terrain/6/1/1", None, None, "100", 10),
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
    keep = gpd.GeoDataFrame(
        [{"geometry": Polygon(webmercator_tile_ring(Tile(6, 1, 1, "", None, None)))}],
        crs=3857,
    )
    extent_path = tmp_path / "keep.gpkg"
    keep.to_file(extent_path, layer="keep", driver="GPKG")
    plan = create_cleanup_plan(
        output_files[6],
        level=6,
        extent_path=extent_path,
        output_dir=tmp_path / "cleanup",
    )
    return create_app(plan.geopackage)


def response_json(response):
    return json.loads(response[2])


def test_metadata_discovers_levels_summary_and_extent(viewer_app):
    status, content_type, body = viewer_app.dispatch("/api/metadata")
    payload = json.loads(body)

    assert status == 200
    assert content_type == "application/json"
    assert payload["has_extents"] is True
    assert payload["levels"][0]["level"] == 2
    assert payload["levels"][0]["tile_count"] == 3
    assert len(payload["levels"][0]["bounds"]) == 4
    assert payload["summary"]["bucket"] == "example-bucket"


def test_extent_returns_wgs84_multipart_geojson(viewer_app):
    response = viewer_app.dispatch("/api/levels/2/extent")
    payload = response_json(response)

    assert response[0] == 200
    assert payload["truncated"] is False
    assert len(payload["features"]) == 1
    assert payload["features"][0]["geometry"]["type"] == "MultiPolygon"


def test_tiles_filters_by_webmercator_bbox_and_adds_gcs_url(viewer_app):
    tile = Tile(2, 0, 0, "", None, None)
    min_x, min_y, max_x, max_y = webmercator_tile_bounds(tile)
    inset = 1
    target = (
        f"/api/levels/2/tiles?bbox={min_x + inset},{min_y + inset},{max_x - inset},{max_y - inset}"
    )

    response = viewer_app.dispatch(target)
    payload = response_json(response)

    assert response[0] == 200
    assert payload["truncated"] is False
    assert len(payload["features"]) == 1
    properties = payload["features"][0]["properties"]
    assert properties["column"] == 0
    assert properties["row"] == 0
    assert properties["blob_name"] == "Terrain/2/0/0"
    assert properties["gcs_url"].endswith("/example-bucket/Terrain/2/0/0")
    assert properties["image_url"] == (
        "https://storage.googleapis.com/example-bucket/Terrain/2/0/0"
    )


@pytest.mark.parametrize(
    "bbox",
    [None, "1,2,3", "a,2,3,4", "1,2,1,4", "1,2,inf,4"],
)
def test_tiles_rejects_invalid_bbox(viewer_app, bbox):
    query = "" if bbox is None else f"?bbox={bbox}"
    response = viewer_app.dispatch(f"/api/levels/2/tiles{query}")

    assert response[0] == 400
    assert "bbox" in response_json(response)["error"]


def test_create_app_rejects_non_geopackage(tmp_path):
    invalid_path = tmp_path / "invalid.gpkg"
    invalid_path.write_text("not sqlite", encoding="utf-8")

    with pytest.raises(ViewerError, match="Could not read GeoPackage"):
        create_app(invalid_path)


def test_create_app_does_not_treat_partial_cleanup_layers_as_review(monkeypatch, viewer_app):
    monkeypatch.setattr(viewer, "_geopackage_layers", lambda _path: {viewer.CANDIDATES_LAYER})

    application = create_app(viewer_app.source.path)

    assert isinstance(application.source, viewer.InventoryGeoPackage)


def test_legacy_inventory_uses_detail_layer_catalog_bounds(viewer_app):
    with sqlite3.connect(viewer_app.source.path) as connection:
        connection.execute("DELETE FROM gpkg_contents WHERE table_name = 'tile_extents'")

    legacy_app = create_app(viewer_app.source.path)
    payload = response_json(legacy_app.dispatch("/api/metadata"))

    assert payload["has_extents"] is False
    assert payload["levels"][0]["has_extent"] is False
    assert len(payload["levels"][0]["bounds"]) == 4


def test_static_assets_are_served_and_paths_cannot_escape(viewer_app):
    index = viewer_app.dispatch("/")
    javascript = viewer_app.dispatch("/static/viewer.js")
    escaped = viewer_app.dispatch("/../pyproject.toml")

    assert index[0] == 200
    assert index[1] == "text/html"
    assert b"TileWarden" in index[2]
    assert b'id="bucket-name"' in index[2]
    assert b'id="source-badge"' in index[2]
    assert javascript[0] == 200
    assert javascript[1] == "text/javascript"
    assert b"state.metadata.summary.bucket" in javascript[2]
    assert b"/api/cleanup/candidates" in javascript[2]
    assert b"/api/cleanup/retained-tiles" in javascript[2]
    assert b"cleanupCandidateStyle" in javascript[2]
    assert b'"Cleanup plan"' in javascript[2]
    assert b'"Inventory"' in javascript[2]
    assert b'method: "POST"' not in javascript[2]
    assert escaped[0] == 404


def test_server_delivers_api_over_loopback(viewer_app):
    server = make_server(viewer_app, port=0)
    thread = threading.Thread(target=server.handle_request)
    thread.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{server.server_port}/api/metadata"
        ) as response:
            payload = json.load(response)
        assert payload["levels"][0]["level"] == 2
    finally:
        thread.join(timeout=2)
        server.server_close()


def test_tiles_caps_large_responses(monkeypatch, viewer_app):
    source = viewer_app.source
    original_read_file = viewer.gpd.read_file
    detail = original_read_file(source.path, layer="tile_footprints_l02").iloc[[0]]
    rows = gpd.GeoDataFrame(
        [detail.iloc[0].to_dict() for _ in range(MAX_TILE_FEATURES + 1)],
        geometry=[Polygon(detail.geometry.iloc[0].exterior.coords)] * (MAX_TILE_FEATURES + 1),
        crs=detail.crs,
    )

    monkeypatch.setattr(viewer.gpd, "read_file", lambda *_args, **_kwargs: rows)
    payload = source.tiles(2, (-1, -1, 1, 1))

    assert payload["truncated"] is True
    assert len(payload["features"]) == MAX_TILE_FEATURES


def test_cleanup_viewer_exposes_read_only_plan_metadata(cleanup_viewer_app):
    payload = response_json(cleanup_viewer_app.dispatch("/api/metadata"))

    assert payload["mode"] == "cleanup"
    assert payload["summary"]["bucket"] == "example-bucket"
    assert payload["summary"]["summary"]["candidate_count"] == 1
    assert payload["has_retained_tiles"] is True
    assert payload["levels"] == [
        {
            "level": 6,
            "tile_count": 1,
            "bounds": payload["levels"][0]["bounds"],
            "has_extent": True,
        }
    ]


def test_cleanup_viewer_supports_plans_without_retained_tile_layer(monkeypatch, cleanup_viewer_app):
    layers = viewer._geopackage_layers(cleanup_viewer_app.source.path)
    monkeypatch.setattr(
        viewer,
        "_geopackage_layers",
        lambda _path: layers - {viewer.RETAINED_TILES_LAYER},
    )

    app = create_app(cleanup_viewer_app.source.path)
    metadata = response_json(app.dispatch("/api/metadata"))

    assert metadata["has_retained_tiles"] is False
    assert (
        app.dispatch("/api/cleanup/retained-tiles?bbox=-20037509,-20037509,20037509,20037509")[0]
        == 400
    )


def test_cleanup_viewer_serves_keep_extent_retained_tiles_and_candidates(cleanup_viewer_app):
    keep = response_json(cleanup_viewer_app.dispatch("/api/cleanup/keep-extent"))
    candidate_extent = response_json(cleanup_viewer_app.dispatch("/api/cleanup/candidate-extent"))
    retained = response_json(
        cleanup_viewer_app.dispatch(
            "/api/cleanup/retained-tiles?bbox=-20037509,-20037509,20037509,20037509"
        )
    )
    candidates = response_json(
        cleanup_viewer_app.dispatch(
            "/api/cleanup/candidates?bbox=-20037509,-20037509,20037509,20037509"
        )
    )

    assert len(keep["features"]) == 1
    assert len(candidate_extent["features"]) == 1
    assert [feature["properties"]["blob_name"] for feature in retained["features"]] == [
        "Terrain/6/1/1",
        "Terrain/6/15/1",
    ]
    assert [feature["properties"]["blob_name"] for feature in candidates["features"]] == [
        "Terrain/6/33/33"
    ]
    assert candidates["features"][0]["properties"]["generation"] == "102"


def test_cleanup_viewer_has_no_mutating_routes(cleanup_viewer_app):
    response = cleanup_viewer_app.dispatch("/api/cleanup/apply")

    assert response[0] == 404


def test_cleanup_viewer_translates_data_source_errors(monkeypatch, cleanup_viewer_app):
    monkeypatch.setattr(
        viewer.gpd,
        "read_file",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("broken layer")),
    )

    response = cleanup_viewer_app.dispatch("/api/cleanup/candidate-extent")

    assert response[0] == 400
    assert response_json(response) == {"error": "broken layer"}
