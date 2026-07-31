import json
import sqlite3
import threading
import urllib.request

import geopandas as gpd
import pytest
from shapely import Polygon

from tilewarden import viewer
from tilewarden.footprints import webmercator_tile_bounds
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
    assert javascript[0] == 200
    assert javascript[1] == "text/javascript"
    assert b"state.metadata.summary.bucket" in javascript[2]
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
