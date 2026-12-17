import json
import sqlite3
import sys
import types
from datetime import UTC, datetime
from io import StringIO
from types import SimpleNamespace

import pytest
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError

from tilewarden import cleanup, cli, gcs
from tilewarden.gcs import ListingParameters
from tilewarden.inventory import SourceObject


def source_object(name, *, date_created=None, date_last_modified=None):
    return SourceObject(
        name=name,
        date_created=date_created,
        date_last_modified=date_last_modified,
    )


def test_inventory_cli_writes_outputs_and_prints_summary(monkeypatch, tmp_path, capsys):
    date_created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    date_last_modified = datetime(2026, 1, 3, 3, 4, 5, tzinfo=UTC)
    perf_counter_values = iter((100.0, 101.25, 101.25))

    def fake_list_source_objects(*, bucket_name, prefix, layout, level_filter, project):
        assert bucket_name == "tiles"
        assert prefix == "Terrain/"
        assert layout == "prefix/z/x/y"
        assert level_filter is None
        assert project == "proj"
        yield from (
            source_object("Terrain/0/0/0"),
            source_object(
                "Terrain/1/0/0",
                date_created=date_created,
                date_last_modified=date_last_modified,
            ),
            source_object("Terrain/1/1/1"),
            source_object("Terrain/readme.txt"),
        )

    monkeypatch.setattr(
        cli,
        "discover_listing_parameters",
        lambda **_kwargs: ListingParameters(layout="prefix/z/x/y", prefix="Terrain/"),
    )
    monkeypatch.setattr(cli, "list_source_objects", fake_list_source_objects)
    monkeypatch.setattr(cli, "perf_counter", lambda: next(perf_counter_values))

    exit_code = cli.main(
        [
            "inventory",
            "tiles",
            "--output",
            str(tmp_path),
            "--prefix",
            "Terrain/",
            "--project",
            "proj",
        ]
    )

    captured = capsys.readouterr()
    summary_path = tmp_path / "tiles-summary.json"
    geopackage_path = tmp_path / "tiles-tile-footprints.gpkg"

    assert exit_code == 0
    assert summary_path.exists()
    assert geopackage_path.exists()
    assert not (tmp_path / "tiles-L01-tile-footprints.gpkg").exists()
    assert "Bucket: tiles" in captured.out
    assert "Prefix: Terrain/" in captured.out
    assert "Layout: prefix/z/x/y" in captured.out
    assert "Skipped object count: 1" in captured.out
    assert "Total tile count: 3" in captured.out
    assert "Total processing time: 1.250 seconds" in captured.out
    assert "Generated file count: 1" in captured.out
    assert "Level  Tiles  Last modified" in captured.out
    assert "Output file" not in captured.out
    assert "2026-01-02" not in captured.out
    assert "2026-01-03" in captured.out
    assert date_created.isoformat() not in captured.out
    assert date_last_modified.isoformat() not in captured.out
    assert "Columns" not in captured.out
    assert "Rows" not in captured.out
    assert str(summary_path) in captured.out
    assert captured.err == ""

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["generated_file_count"] == 1
    assert summary["prefix"] == "Terrain/"
    assert summary["layout"] == "prefix/z/x/y"
    assert summary["total_processing_time_seconds"] == 1.25
    assert summary["min_date_created"] == date_created.isoformat()
    assert summary["max_date_last_modified"] == date_last_modified.isoformat()
    assert [level["level"] for level in summary["levels_summary"]] == [0, 1]

    with sqlite3.connect(geopackage_path) as connection:
        source_dates = connection.execute(
            """
            SELECT date_created, date_last_modified
            FROM tile_footprints_l01
            WHERE blob_name = 'Terrain/1/0/0'
            """
        ).fetchone()

    assert source_dates == (date_created.isoformat(), date_last_modified.isoformat())


def test_print_summary_formats_tile_counts_with_commas(tmp_path):
    date_created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    date_last_modified = datetime(2026, 1, 3, 3, 4, 5, tzinfo=UTC)
    inventory = cli.build_inventory(
        [
            source_object(
                f"11/{column}/0",
                date_created=date_created,
                date_last_modified=date_last_modified,
            )
            for column in range(1234)
        ],
        layout="auto",
        level_filter=None,
    )
    stdout = StringIO()

    cli.print_summary(
        inventory=inventory,
        stats=inventory.level_stats(),
        bucket="tiles",
        prefix="",
        layout="auto",
        matrix_set="webmercator",
        output_dir=tmp_path,
        summary_path=tmp_path / "tiles-summary.json",
        processing_time_seconds=12.345,
        stdout=stdout,
    )

    output = stdout.getvalue()

    assert "Total tile count: 1,234" in output
    assert "Total processing time: 12.345 seconds" in output
    assert "   11  1,234" in output
    assert "2026-01-02" not in output
    assert "2026-01-03" in output
    assert date_created.isoformat() not in output
    assert date_last_modified.isoformat() not in output
    assert "Output file" not in output


def test_print_summary_formats_date_ranges_as_dates(tmp_path):
    inventory = cli.build_inventory(
        [
            source_object(
                "3/0/0",
                date_created=datetime(2025, 7, 29, 5, 39, 25, tzinfo=UTC),
                date_last_modified=datetime(2025, 7, 29, 5, 39, 25, tzinfo=UTC),
            ),
            source_object(
                "3/1/0",
                date_created=datetime(2025, 7, 30, 1, 2, 3, tzinfo=UTC),
                date_last_modified=datetime(2025, 8, 1, 4, 5, 6, tzinfo=UTC),
            ),
        ],
        layout="auto",
        level_filter=None,
    )
    stdout = StringIO()

    cli.print_summary(
        inventory=inventory,
        stats=inventory.level_stats(),
        bucket="tiles",
        prefix="",
        layout="auto",
        matrix_set="webmercator",
        output_dir=tmp_path,
        summary_path=tmp_path / "tiles-summary.json",
        processing_time_seconds=0.5,
        stdout=stdout,
    )

    output = stdout.getvalue()

    assert "2025-07-29 to 2025-07-30" not in output
    assert "2025-07-29 to 2025-08-01" in output
    assert "05:39:25" not in output


def test_inventory_cli_progress_always_updates_listing_and_writing(monkeypatch, tmp_path, capsys):
    def fake_list_source_objects(*, bucket_name, prefix, layout, level_filter, project):
        yield from (
            source_object("Terrain/0/0/0"),
            source_object("Terrain/1/0/0"),
            source_object("Terrain/1/1/1"),
            source_object("Terrain/readme.txt"),
        )

    events = []

    class FakeTqdm:
        def __init__(self, *, total, desc, unit, file, bar_format, **_kwargs):
            self.desc = desc
            self.file = file
            events.append(("start", desc, total, unit, bar_format))
            print(desc, file=file)

        def update(self, n=1):
            events.append(("update", self.desc, n))

        def close(self):
            events.append(("close", self.desc))

    fake_tqdm = types.ModuleType("tqdm")
    fake_tqdm.tqdm = FakeTqdm
    monkeypatch.setitem(sys.modules, "tqdm", fake_tqdm)
    monkeypatch.setattr(
        cli,
        "discover_listing_parameters",
        lambda **_kwargs: ListingParameters(layout="prefix/z/x/y", prefix="Terrain/"),
    )
    monkeypatch.setattr(cli, "list_source_objects", fake_list_source_objects)

    exit_code = cli.main(
        [
            "inventory",
            "tiles",
            "--output",
            str(tmp_path),
            "--prefix",
            "Terrain/",
            "--progress",
            "always",
        ]
    )

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Overall progress" in captured.err
    assert (
        "start",
        "Overall progress",
        2,
        " phases",
        "{desc}: {n:,.0f}/{total:,.0f} phases",
    ) in events
    assert (
        "start",
        "Listing and parsing objects",
        None,
        " objects",
        "{desc}: {n:,.0f} objects [{elapsed}, {rate_fmt}]",
    ) in events
    assert (
        "start",
        "Writing GeoPackage features",
        3,
        " tiles",
        "{desc}: {percentage:3.0f}%|{bar}| "
        "{n:,.0f}/{total:,.0f} tiles [{elapsed}<{remaining}, {rate_fmt}]",
    ) in events
    assert events.count(("update", "Listing and parsing objects", 1)) == 4
    assert events.count(("update", "Writing GeoPackage features", 1)) == 3


def test_inventory_cli_rejects_invalid_levels(tmp_path, capsys):
    exit_code = cli.main(["inventory", "tiles", "--output", str(tmp_path), "--levels", "3-1"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Invalid --levels" in captured.err


def test_inventory_cli_writes_summary_when_no_matching_tiles(monkeypatch, tmp_path, capsys):
    def fake_list_source_objects(*, bucket_name, prefix, layout, level_filter, project):
        yield source_object("metadata.json")

    monkeypatch.setattr(cli, "discover_listing_parameters", lambda **_kwargs: None)
    monkeypatch.setattr(cli, "list_source_objects", fake_list_source_objects)

    exit_code = cli.main(["inventory", "tiles", "--output", str(tmp_path)])

    captured = capsys.readouterr()
    summary = json.loads((tmp_path / "tiles-summary.json").read_text(encoding="utf-8"))

    assert exit_code == 1
    assert "No matching tiles found." in captured.err
    assert summary["total_tile_count"] == 0
    assert summary["generated_file_count"] == 0


def test_inventory_cli_uses_discovered_prefix_and_layout(monkeypatch, tmp_path, capsys):
    def fake_discover_listing_parameters(*, bucket_name, prefix, layout, project):
        assert bucket_name == "tiles"
        assert prefix == ""
        assert layout == "auto"
        assert project is None
        return ListingParameters(layout="prefix/z/x/y", prefix="Terrain/")

    def fake_list_source_objects(*, bucket_name, prefix, layout, level_filter, project):
        assert prefix == "Terrain/"
        assert layout == "prefix/z/x/y"
        assert level_filter == {1}
        yield source_object("Terrain/1/0/0")

    monkeypatch.setattr(cli, "discover_listing_parameters", fake_discover_listing_parameters)
    monkeypatch.setattr(cli, "list_source_objects", fake_list_source_objects)

    exit_code = cli.main(["inventory", "tiles", "--output", str(tmp_path), "--levels", "1"])

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Prefix: Terrain/" in captured.out
    assert "Layout: prefix/z/x/y" in captured.out


def test_inventory_cli_skips_discovery_when_layout_and_prefix_are_explicit(monkeypatch, tmp_path):
    def fake_discover_listing_parameters(**_kwargs):
        raise AssertionError("discovery should not run")

    def fake_list_source_objects(*, bucket_name, prefix, layout, level_filter, project):
        assert prefix == "Terrain/"
        assert layout == "prefix/z/x/y"
        yield source_object("Terrain/1/0/0")

    monkeypatch.setattr(cli, "discover_listing_parameters", fake_discover_listing_parameters)
    monkeypatch.setattr(cli, "list_source_objects", fake_list_source_objects)

    exit_code = cli.main(
        [
            "inventory",
            "tiles",
            "--output",
            str(tmp_path),
            "--prefix",
            "Terrain/",
            "--layout",
            "prefix/z/x/y",
        ]
    )

    assert exit_code == 0


def test_inventory_cli_rejects_removed_format_option(tmp_path):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "inventory",
                "tiles",
                "--output",
                str(tmp_path),
                "--format",
                "geojson",
            ]
        )

    assert exc_info.value.code == 2


def test_inventory_cli_help_does_not_include_format_option(capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(
            [
                "inventory",
                "--help",
            ]
        )

    captured = capsys.readouterr()
    assert exc_info.value.code == 0
    assert "--format" not in captured.out
    assert "GeoPackage" in captured.out


def test_viewer_cli_binds_to_loopback_without_opening_browser(monkeypatch, tmp_path, capsys):
    geopackage = tmp_path / "tiles.gpkg"
    geopackage.touch()
    application = object()
    events = []

    class FakeServer:
        server_port = 8123

        def serve_forever(self):
            events.append("serve")

        def server_close(self):
            events.append("close")

    monkeypatch.setattr(cli, "create_app", lambda path, summary_path: application)

    def fake_make_server(app, *, host, port):
        assert app is application
        assert host == "127.0.0.1"
        assert port == 8123
        return FakeServer()

    monkeypatch.setattr(cli, "make_server", fake_make_server)
    monkeypatch.setattr(
        cli.webbrowser,
        "open",
        lambda _url: pytest.fail("browser should not open"),
    )

    exit_code = cli.main(["viewer", str(geopackage), "--port", "8123", "--no-browser"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "http://127.0.0.1:8123" in captured.out
    assert events == ["serve", "close"]


def test_viewer_cli_reports_startup_error(monkeypatch, tmp_path, capsys):
    geopackage = tmp_path / "missing.gpkg"
    monkeypatch.setattr(
        cli,
        "create_app",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(cli.ViewerError("missing")),
    )

    exit_code = cli.main(["viewer", str(geopackage), "--no-browser"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Could not start viewer: missing" in captured.err


@pytest.mark.parametrize(
    ("mode", "terminal", "enabled"),
    [("auto", False, False), ("auto", True, True), ("always", False, True), ("never", True, False)],
)
def test_cleanup_plan_cli_writes_review_summary(
    monkeypatch, tmp_path, capsys, mode, terminal, enabled
):
    inventory = tmp_path / "inventory.gpkg"
    extent = tmp_path / "keep.geojson"
    extent_source = f"{extent}/keep"
    output = tmp_path / "cleanup"
    review = output / "tiles-cleanup-l02-plan.gpkg"
    manifest = output / "tiles-cleanup-l02-manifest.json"
    stages = []
    closed = []
    updates = []
    totals = []

    class FakeProgress:
        def set_description(self, stage):
            stages.append(stage)

        def refresh(self):
            pass

        def reset(self, total=None):
            self.total = total
            totals.append(total)

        def update(self, n=1):
            updates.append(n)

        def close(self):
            closed.append(True)

    def fake_make_progress_bar(**kwargs):
        assert kwargs["enabled"] is enabled
        return FakeProgress() if enabled else None

    monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal)
    monkeypatch.setattr(cli, "_make_progress_bar", fake_make_progress_bar)

    def fake_create_cleanup_plan(
        inventory_path,
        *,
        level,
        extent_path,
        output_dir,
        allow_delete_all,
        overwrite,
        progress,
        classification_progress,
    ):
        assert inventory_path == inventory
        assert level == 2
        assert extent_path == extent_source
        assert output_dir == output
        assert allow_delete_all is True
        assert overwrite is True
        if enabled:
            progress("Classifying 4 tiles")
            classification_progress(0, 4)
            classification_progress(3, 4)
            classification_progress(4, 4)
            progress("Selecting and sorting tiles")
        else:
            assert progress is None
            assert classification_progress is None
        return SimpleNamespace(
            geopackage=review,
            manifest=manifest,
            plan_id="abc123",
            total_count=4,
            retained_count=3,
            candidate_count=1,
            candidate_size_bytes=1024,
        )

    monkeypatch.setattr(cli, "create_cleanup_plan", fake_create_cleanup_plan)

    exit_code = cli.main(
        [
            "cleanup",
            "plan",
            str(inventory),
            "--level",
            "2",
            "--extent",
            extent_source,
            "--output",
            str(output),
            "--allow-delete-all",
            "--overwrite",
            "--progress",
            mode,
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "no objects deleted" in captured.out
    assert "Deletion candidates: 1 (25.00%)" in captured.out
    assert "Candidate size: 1.0 KiB" in captured.out
    assert f"tilewarden viewer {review}" in captured.out
    assert captured.err == ""
    assert stages == (["Classifying 4 tiles", "Selecting and sorting tiles"] if enabled else [])
    assert updates == ([0, 3, 1] if enabled else [])
    assert totals == ([None, 4, None] if enabled else [])
    assert closed == ([True] if enabled else [])


@pytest.mark.parametrize("error", [None, cli.CleanupError("unsafe plan"), KeyboardInterrupt()])
def test_cleanup_plan_progress_refreshes_while_blocked_and_closes(monkeypatch, error):
    from contextlib import nullcontext
    from threading import Event
    from threading import enumerate as enumerate_threads

    refreshed = Event()
    closed = []

    class FakeProgress:
        def set_description(self, stage):
            pass

        def refresh(self):
            assert not closed
            refreshed.set()

        def reset(self, total=None):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "_make_progress_bar", lambda **_kwargs: FakeProgress())

    with pytest.raises(type(error)) if error is not None else nullcontext():
        with cli._cleanup_plan_progress(enabled=True, stderr=sys.stderr) as (progress, _):
            progress("Reading inventory")
            assert refreshed.wait(5), "Elapsed timer did not refresh during a blocked stage"
            if error is not None:
                raise error

    assert closed == [True]
    assert not any(thread.name == "cleanup-plan-progress" for thread in enumerate_threads())


@pytest.mark.parametrize(
    ("help_args", "positional", "option"),
    [
        (["inventory", "--help"], "bucket-name", "--output"),
        (["viewer", "--help"], "geopackage", "--summary"),
        (["cleanup", "plan", "--help"], "inventory", "--level"),
        (["cleanup", "apply", "--help"], "manifest", "--project"),
    ],
)
def test_command_help_lists_positional_before_options(help_args, positional, option, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(help_args)

    usage = capsys.readouterr().out.split("usage: ", 1)[1].split("\n\n", 1)[0]
    normalized_usage = " ".join(usage.split())

    assert exc_info.value.code == 0
    assert normalized_usage.index(positional) < normalized_usage.index(option)


def test_cleanup_plan_cli_reports_safety_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        cli,
        "create_cleanup_plan",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(cli.CleanupError("unsafe plan")),
    )

    exit_code = cli.main(
        [
            "cleanup",
            "plan",
            str(tmp_path / "inventory.gpkg"),
            "--level",
            "2",
            "--extent",
            str(tmp_path / "keep.geojson"),
            "--output",
            str(tmp_path),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Could not create cleanup plan: unsafe plan" in captured.err


def test_cleanup_apply_cli_requires_exact_automation_confirmation(monkeypatch, tmp_path, capsys):
    manifest_path = tmp_path / "cleanup-manifest.json"
    manifest = {
        "plan_id": "abc123",
        "bucket": "tiles",
        "level": 2,
        "boundary_rule": "retain_intersecting_or_touching",
        "candidates": [{"blob_name": "2/3/3", "generation": "100"}],
    }
    monkeypatch.setattr(cli, "load_cleanup_manifest", lambda _path: manifest)
    applied = []

    def fake_apply_cleanup_manifest(
        path,
        *,
        project,
        expected_plan_id,
        expected_bucket,
        expected_candidate_count,
        progress,
        workers,
        audit_sync_every,
        batch_size,
    ):
        applied.append(
            (
                path,
                project,
                expected_plan_id,
                expected_bucket,
                expected_candidate_count,
                workers,
                audit_sync_every,
                batch_size,
            )
        )
        return SimpleNamespace(
            deleted_count=1,
            already_missing_count=0,
            generation_mismatch_count=0,
            failed_count=0,
            audit_path=tmp_path / "audit.jsonl",
        )

    monkeypatch.setattr(
        cli,
        "apply_cleanup_manifest",
        fake_apply_cleanup_manifest,
    )

    exit_code = cli.main(
        [
            "cleanup",
            "apply",
            str(manifest_path),
            "--yes",
            "--confirm-bucket",
            "tiles",
            "--project",
            "proj",
            "--progress",
            "never",
            "--workers",
            "8",
            "--audit-sync-every",
            "100",
            "--batch-size",
            "100",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert applied == [(manifest_path, "proj", "abc123", "tiles", 1, 8, 100, 100)]
    assert "Deleted: 1" in captured.out
    assert "Generation mismatches: 0" in captured.out


def test_cleanup_apply_cli_reports_expired_credentials_before_deletion(
    monkeypatch, tmp_path, capsys
):
    class ExpiredCredentials(Credentials):
        def refresh(self, request):
            raise RefreshError("Reauthentication is needed.")

    manifest_path = tmp_path / "cleanup-manifest.json"
    manifest = {
        "plan_id": "abc123",
        "bucket": "tiles",
        "level": 2,
        "boundary_rule": "retain_intersecting_or_touching",
        "candidates": [{"blob_name": f"tile/{i}", "generation": "100"} for i in range(101)],
    }
    monkeypatch.setattr(cli, "load_cleanup_manifest", lambda _: manifest)
    monkeypatch.setattr(cleanup, "load_cleanup_manifest", lambda _: manifest)
    client = SimpleNamespace(
        _credentials=ExpiredCredentials(),
        bucket=lambda _: pytest.fail("No deletion should be started"),
    )
    monkeypatch.setattr(gcs.storage, "Client", lambda **_: client)

    exit_code = cli.main(
        [
            "cleanup",
            "apply",
            str(manifest_path),
            "--yes",
            "--confirm-bucket",
            "tiles",
            "--progress",
            "never",
        ]
    )

    assert exit_code == 1
    assert "Reauthentication is needed" in capsys.readouterr().err
    assert (tmp_path / "cleanup-audit.jsonl").read_text() == ""


def test_cleanup_apply_cli_uses_performance_defaults():
    args = cli.build_parser().parse_args(["cleanup", "apply", "manifest.json"])

    assert args.workers == 32
    assert args.audit_sync_every == 500
    assert args.batch_size == 100


@pytest.mark.parametrize(
    ("option", "value"),
    [("--workers", "0"), ("--workers", "33"), ("--audit-sync-every", "0"), ("--batch-size", "101")],
)
def test_cleanup_apply_cli_rejects_invalid_performance_options(option, value, tmp_path):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["cleanup", "apply", str(tmp_path / "manifest.json"), option, value])

    assert exc_info.value.code == 2


def test_cleanup_apply_cli_refuses_noninteractive_input(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        cli,
        "load_cleanup_manifest",
        lambda _path: {
            "plan_id": "abc123",
            "bucket": "tiles",
            "level": 2,
            "boundary_rule": "retain_intersecting_or_touching",
            "candidates": [{"blob_name": "2/3/3", "generation": "100"}],
        },
    )
    monkeypatch.setattr(
        cli,
        "apply_cleanup_manifest",
        lambda *_args, **_kwargs: pytest.fail("apply should not run"),
    )

    exit_code = cli.main(["cleanup", "apply", str(tmp_path / "manifest.json")])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Refusing non-interactive deletion" in captured.err


def test_cleanup_apply_cli_requires_typed_bucket_and_count(monkeypatch, tmp_path, capsys):
    class FakeTty(StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(cli.sys, "stdin", FakeTty("tiles 1\n"))
    monkeypatch.setattr(
        cli,
        "load_cleanup_manifest",
        lambda _path: {
            "plan_id": "abc123",
            "bucket": "tiles",
            "level": 2,
            "boundary_rule": "retain_intersecting_or_touching",
            "candidates": [{"blob_name": "2/3/3", "generation": "100"}],
        },
    )
    monkeypatch.setattr(
        cli,
        "apply_cleanup_manifest",
        lambda *_args, **_kwargs: SimpleNamespace(
            deleted_count=0,
            already_missing_count=1,
            generation_mismatch_count=0,
            failed_count=0,
            audit_path=tmp_path / "audit.jsonl",
        ),
    )

    exit_code = cli.main(
        [
            "cleanup",
            "apply",
            str(tmp_path / "manifest.json"),
            "--progress",
            "never",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Type 'tiles 1'" in captured.out
    assert "Already missing: 1" in captured.out


@pytest.mark.parametrize("port", ["0", "65536"])
def test_viewer_cli_rejects_invalid_port(port, tmp_path):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["viewer", str(tmp_path / "tiles.gpkg"), "--port", port])

    assert exc_info.value.code == 2
