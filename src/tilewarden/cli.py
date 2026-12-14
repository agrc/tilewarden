"""Command line interface for tilewarden."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Thread
from time import perf_counter
from typing import Protocol, TextIO

import humanize

from tilewarden.cleanup import (
    DEFAULT_AUDIT_SYNC_EVERY,
    CleanupError,
    apply_cleanup_manifest,
    create_cleanup_plan,
    load_cleanup_manifest,
)
from tilewarden.gcs import (
    MAX_DELETE_BATCH_SIZE,
    MAX_DELETE_WORKERS,
    GCSListingError,
    discover_listing_parameters,
    list_source_objects,
)
from tilewarden.inventory import build_inventory
from tilewarden.output import write_inventory_outputs
from tilewarden.parsing import (
    SUPPORTED_LAYOUTS,
    LayoutParseError,
    LevelParseError,
    parse_level_filter,
)
from tilewarden.viewer import ViewerError, create_app, make_server

MATRIX_SETS = ("webmercator",)


class _ProgressBar(Protocol):
    total: int | None
    bar_format: str

    def update(self, n: float | None = 1) -> bool | None: ...

    def close(self) -> None: ...

    def set_description(self, desc: str) -> None: ...

    def refresh(self) -> None: ...

    def reset(self, total: int | None = None) -> None: ...


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "inventory":
        return run_inventory(args, stdout=sys.stdout, stderr=sys.stderr)
    if args.command == "viewer":
        return run_viewer(args, stdout=sys.stdout, stderr=sys.stderr)
    if args.command == "cleanup" and args.cleanup_command == "plan":
        return run_cleanup_plan(args, stdout=sys.stdout, stderr=sys.stderr)
    if args.command == "cleanup" and args.cleanup_command == "apply":
        return run_cleanup_apply(
            args,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
        )

    parser.print_help(sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tilewarden",
        description="Inventory tiled map objects and write GeoPackage footprint layers.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inventory_parser = subparsers.add_parser(
        "inventory",
        help="Inventory a Google Cloud Storage bucket.",
        usage=(
            "%(prog)s [-h] bucket-name --output OUTPUT [--levels LEVELS] [--prefix PREFIX] "
            "[--layout {auto,prefix/z/x/y,prefix/z/x/y.ext,prefix/z/y/x,z/x/y,z/x/y.ext,z/y/x}] "
            "[--project PROJECT] [--matrix-set {webmercator}] "
            "[--progress {auto,always,never}]"
        ),
        description=(
            "Inventory a Google Cloud Storage bucket and write one GeoPackage "
            "with a separate layer per level."
        ),
    )
    inventory_parser.add_argument(
        "bucket_name", metavar="bucket-name", help="GCS bucket name to list."
    )
    inventory_parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Output directory for the GeoPackage footprint file and summary JSON file.",
    )
    inventory_parser.add_argument(
        "--levels",
        help="Level filter such as '5', '5-7', or '5,7,10-12'. Omit for all discovered levels.",
    )
    inventory_parser.add_argument(
        "--prefix", default="", help="Optional GCS object prefix to list."
    )
    inventory_parser.add_argument(
        "--layout",
        default="auto",
        choices=sorted(SUPPORTED_LAYOUTS),
        help="Object layout parser to use. Defaults to auto.",
    )
    inventory_parser.add_argument(
        "--project", help="Optional Google Cloud project for the storage client."
    )
    inventory_parser.add_argument(
        "--matrix-set",
        default="webmercator",
        choices=MATRIX_SETS,
        help="Tile matrix set. Only webmercator is currently supported.",
    )
    inventory_parser.add_argument(
        "--progress",
        default="auto",
        choices=("auto", "always", "never"),
        help="Show progress bars and ETA. Defaults to auto, which enables progress in terminals.",
    )

    viewer_parser = subparsers.add_parser(
        "viewer",
        help="View an inventory GeoPackage on a local map.",
        usage="%(prog)s [-h] geopackage [--summary SUMMARY] [--port PORT] [--no-browser]",
        description="Serve an existing tilewarden GeoPackage on localhost.",
    )
    viewer_parser.add_argument(
        "geopackage",
        type=Path,
        help="GeoPackage created by tilewarden inventory.",
    )
    viewer_parser.add_argument(
        "--summary",
        type=Path,
        help="Optional summary JSON. The adjacent summary is discovered by default.",
    )
    viewer_parser.add_argument(
        "--port",
        type=_port_number,
        default=8000,
        help="Local port. Defaults to 8000.",
    )
    viewer_parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the viewer in the default browser.",
    )

    cleanup_parser = subparsers.add_parser(
        "cleanup",
        help="Plan or apply removal of tiles outside a keep extent.",
    )
    cleanup_subparsers = cleanup_parser.add_subparsers(dest="cleanup_command", required=True)
    plan_parser = cleanup_subparsers.add_parser(
        "plan",
        help="Create read-only cleanup review artifacts.",
        usage=(
            "%(prog)s [-h] inventory --level LEVEL --extent EXTENT --output OUTPUT "
            "[--allow-delete-all] [--overwrite] [--progress {auto,always,never}]"
        ),
        description=(
            "Retain 16-by-16 Web Mercator supertiles that intersect or touch an EPSG:3857 "
            "keep extent, and write a review GeoPackage plus an exact deletion manifest."
        ),
    )
    plan_parser.add_argument(
        "inventory",
        type=Path,
        help="GeoPackage created by tilewarden inventory.",
    )
    plan_parser.add_argument("--level", type=int, required=True, help="Tile level to review.")
    plan_parser.add_argument(
        "--extent",
        type=str,
        required=True,
        help="EPSG:3857 Polygon or MultiPolygon extent, optionally as file.gpkg/layer.",
    )
    plan_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output directory for the review GeoPackage and manifest.",
    )
    plan_parser.add_argument(
        "--allow-delete-all",
        action="store_true",
        help="Allow a plan containing every tile at the selected level.",
    )
    plan_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing cleanup plan artifacts.",
    )
    plan_parser.add_argument(
        "--progress",
        default="auto",
        choices=("auto", "always", "never"),
        help="Show planning stages and tile classification progress with ETA. Defaults to auto.",
    )
    apply_parser = cleanup_subparsers.add_parser(
        "apply",
        help="Delete only the exact objects in a reviewed cleanup manifest.",
        usage=(
            "%(prog)s [-h] manifest [--project PROJECT] "
            "[--progress {auto,always,never}] [--workers WORKERS] "
            "[--audit-sync-every RECORDS] [--batch-size BATCH_SIZE] "
            "[--yes] [--confirm-bucket CONFIRM_BUCKET]"
        ),
        description=(
            "Apply a reviewed cleanup manifest using GCS generation preconditions. "
            "Objects replaced since planning are not deleted."
        ),
    )
    apply_parser.add_argument("manifest", type=Path, help="Cleanup manifest JSON to apply.")
    apply_parser.add_argument(
        "--project", help="Optional Google Cloud project for the storage client."
    )
    apply_parser.add_argument(
        "--progress",
        default="auto",
        choices=("auto", "always", "never"),
        help="Show deletion progress. Defaults to auto.",
    )
    apply_parser.add_argument(
        "--workers",
        type=lambda value: _positive_int(value, maximum=MAX_DELETE_WORKERS),
        default=MAX_DELETE_WORKERS,
        help=(
            f"Concurrent deletion requests or batches (1-{MAX_DELETE_WORKERS}). "
            f"Defaults to {MAX_DELETE_WORKERS}."
        ),
    )
    apply_parser.add_argument(
        "--audit-sync-every",
        type=_positive_int,
        default=DEFAULT_AUDIT_SYNC_EVERY,
        metavar="RECORDS",
        help=(
            "Flush and sync the audit log after this many results. "
            f"Defaults to {DEFAULT_AUDIT_SYNC_EVERY}."
        ),
    )
    apply_parser.add_argument(
        "--batch-size",
        type=lambda value: _positive_int(value, maximum=MAX_DELETE_BATCH_SIZE),
        default=MAX_DELETE_BATCH_SIZE,
        help=f"Group up to this many deletes per HTTP request (1-{MAX_DELETE_BATCH_SIZE}). "
        f"Defaults to {MAX_DELETE_BATCH_SIZE}.",
    )
    apply_parser.add_argument(
        "--yes",
        action="store_true",
        help="Enable non-interactive apply; requires --confirm-bucket.",
    )
    apply_parser.add_argument(
        "--confirm-bucket",
        help="Exact bucket confirmation required with --yes.",
    )
    return parser


def run_cleanup_plan(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    try:
        with _cleanup_plan_progress(
            enabled=_should_show_progress(args.progress, stderr), stderr=stderr
        ) as (progress, classification_progress):
            result = create_cleanup_plan(
                args.inventory,
                level=args.level,
                extent_path=args.extent,
                output_dir=args.output,
                allow_delete_all=args.allow_delete_all,
                overwrite=args.overwrite,
                progress=progress,
                classification_progress=classification_progress,
            )
    except CleanupError as exc:
        print(f"Could not create cleanup plan: {exc}", file=stderr)
        return 2

    candidate_percent = result.candidate_count / result.total_count * 100
    print("Cleanup plan created (no objects deleted)", file=stdout)
    print(f"Plan ID: {result.plan_id}", file=stdout)
    print(f"Total tiles: {result.total_count:,}", file=stdout)
    print(f"Retained tiles: {result.retained_count:,}", file=stdout)
    print(
        f"Deletion candidates: {result.candidate_count:,} ({candidate_percent:.2f}%)",
        file=stdout,
    )
    print(
        f"Candidate size: {humanize.naturalsize(result.candidate_size_bytes, binary=True)}",
        file=stdout,
    )
    print(f"Review GeoPackage: {result.geopackage}", file=stdout)
    print(f"Deletion manifest: {result.manifest}", file=stdout)
    print(f"Review command: tilewarden viewer {result.geopackage}", file=stdout)
    return 0


def run_cleanup_apply(
    args: argparse.Namespace,
    *,
    stdin: TextIO,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    try:
        manifest = load_cleanup_manifest(args.manifest)
    except CleanupError as exc:
        print(f"Could not apply cleanup manifest: {exc}", file=stderr)
        return 2

    bucket = str(manifest["bucket"])
    candidate_count = len(manifest["candidates"])
    print("Cleanup manifest ready to apply", file=stdout)
    print(f"Plan ID: {manifest['plan_id']}", file=stdout)
    print(f"Bucket: {bucket}", file=stdout)
    print(f"Level: {manifest['level']}", file=stdout)
    print(f"Deletion candidates: {candidate_count:,}", file=stdout)
    print(f"Boundary rule: {manifest['boundary_rule']}", file=stdout)

    if args.yes or args.confirm_bucket is not None:
        if not args.yes or args.confirm_bucket != bucket:
            print(
                f"Non-interactive apply requires --yes and --confirm-bucket {bucket}.",
                file=stderr,
            )
            return 2
    else:
        if not stdin.isatty():
            print(
                "Refusing non-interactive deletion without --yes and --confirm-bucket.",
                file=stderr,
            )
            return 2
        expected = f"{bucket} {candidate_count}"
        print(f"Type '{expected}' to delete these objects: ", end="", file=stdout, flush=True)
        if stdin.readline().strip() != expected:
            print("Confirmation did not match; no objects were deleted.", file=stderr)
            return 2

    progress_bar = _make_progress_bar(
        enabled=_should_show_progress(args.progress, stderr),
        stderr=stderr,
        total=candidate_count,
        desc="Deleting manifest objects",
        unit=" objects",
        bar_format=(
            "{desc}: {percentage:3.0f}%|{bar}| "
            "{n:,.0f}/{total:,.0f} objects [{elapsed}<{remaining}, {rate_fmt}]"
        ),
    )
    try:
        result = apply_cleanup_manifest(
            args.manifest,
            project=args.project,
            expected_plan_id=str(manifest["plan_id"]),
            expected_bucket=bucket,
            expected_candidate_count=candidate_count,
            progress=_progress_update(progress_bar),
            workers=args.workers,
            audit_sync_every=args.audit_sync_every,
            batch_size=args.batch_size,
        )
    except CleanupError as exc:
        print(f"Could not apply cleanup manifest: {exc}", file=stderr)
        return 1
    finally:
        if progress_bar is not None:
            progress_bar.close()

    print(f"Deleted: {result.deleted_count:,}", file=stdout)
    print(f"Already missing: {result.already_missing_count:,}", file=stdout)
    print(f"Generation mismatches: {result.generation_mismatch_count:,}", file=stdout)
    print(f"Failed: {result.failed_count:,}", file=stdout)
    print(f"Audit log: {result.audit_path}", file=stdout)
    if result.generation_mismatch_count or result.failed_count:
        return 1
    return 0


def run_viewer(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    try:
        application = create_app(args.geopackage, summary_path=args.summary)
        server = make_server(application, host="127.0.0.1", port=args.port)
    except (OSError, ViewerError) as exc:
        print(f"Could not start viewer: {exc}", file=stderr)
        return 1

    url = f"http://127.0.0.1:{server.server_port}"
    print(f"TileWarden viewer: {url}", file=stdout)
    print("Press Ctrl-C to stop.", file=stdout)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _port_number(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _positive_int(value: str, *, maximum: int | None = None) -> int:
    number = int(value)
    if maximum is not None and not 1 <= number <= maximum:
        raise argparse.ArgumentTypeError(f"must be between 1 and {maximum}")
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def run_inventory(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    start_time = perf_counter()

    try:
        level_filter = parse_level_filter(args.levels)
    except LevelParseError as exc:
        print(f"Invalid --levels: {exc}", file=stderr)
        return 2

    effective_prefix = args.prefix
    effective_layout = args.layout
    if _should_discover_listing(prefix=args.prefix, layout=args.layout):
        try:
            discovered = discover_listing_parameters(
                bucket_name=args.bucket_name,
                prefix=args.prefix,
                layout=args.layout,
                project=args.project,
            )
        except GCSListingError as exc:
            print(str(exc), file=stderr)
            return 1
        if discovered is not None:
            if args.layout == "auto":
                effective_layout = discovered.layout
            if args.prefix == "":
                effective_prefix = discovered.prefix

    progress_enabled = _should_show_progress(args.progress, stderr)
    overall_progress = _make_progress_bar(
        enabled=progress_enabled,
        stderr=stderr,
        total=2,
        desc="Overall progress",
        unit=" phases",
        bar_format="{desc}: {n:,.0f}/{total:,.0f} phases",
    )
    try:
        inventory_progress = _make_progress_bar(
            enabled=progress_enabled,
            stderr=stderr,
            total=None,
            desc="Listing and parsing objects",
            unit=" objects",
            bar_format="{desc}: {n:,.0f} objects [{elapsed}, {rate_fmt}]",
        )
        try:
            with closing(
                list_source_objects(
                    bucket_name=args.bucket_name,
                    prefix=effective_prefix,
                    layout=effective_layout,
                    level_filter=level_filter,
                    project=args.project,
                )
            ) as source_objects:
                inventory = build_inventory(
                    source_objects,
                    layout=effective_layout,
                    level_filter=level_filter,
                    progress=_progress_update(inventory_progress),
                )
        except LayoutParseError as exc:
            print(f"Invalid --layout: {exc}", file=stderr)
            return 2
        except GCSListingError as exc:
            print(str(exc), file=stderr)
            return 1
        finally:
            if inventory_progress is not None:
                inventory_progress.close()

        if overall_progress is not None:
            overall_progress.update()

        write_progress = _make_progress_bar(
            enabled=progress_enabled and inventory.total_tile_count > 0,
            stderr=stderr,
            total=inventory.total_tile_count,
            desc="Writing GeoPackage features",
            unit=" tiles",
            bar_format=(
                "{desc}: {percentage:3.0f}%|{bar}| "
                "{n:,.0f}/{total:,.0f} tiles [{elapsed}<{remaining}, {rate_fmt}]"
            ),
        )
        try:
            output_files, summary_path, _summary = write_inventory_outputs(
                inventory,
                output_dir=args.output,
                bucket=args.bucket_name,
                prefix=effective_prefix,
                layout=effective_layout,
                matrix_set=args.matrix_set,
                levels_option=args.levels,
                processing_time_seconds=perf_counter() - start_time,
                progress=_progress_update(write_progress),
            )
        except OSError as exc:
            print(f"Could not write output: {exc}", file=stderr)
            return 1
        finally:
            if write_progress is not None:
                write_progress.close()

        if overall_progress is not None:
            overall_progress.update()
    finally:
        if overall_progress is not None:
            overall_progress.close()

    stats = inventory.level_stats(output_files)
    summary_prefix = (
        inventory.resolved_prefix if inventory.resolved_prefix is not None else effective_prefix
    )
    summary_layout = inventory.resolved_layout or effective_layout
    print_summary(
        inventory=inventory,
        stats=stats,
        bucket=args.bucket_name,
        prefix=summary_prefix,
        layout=summary_layout,
        matrix_set=args.matrix_set,
        output_dir=args.output,
        summary_path=summary_path,
        processing_time_seconds=perf_counter() - start_time,
        stdout=stdout,
    )

    if inventory.total_tile_count == 0:
        print("No matching tiles found.", file=stderr)
        return 1
    return 0


def _should_discover_listing(*, prefix: str, layout: str) -> bool:
    return layout == "auto" or (prefix == "" and layout.startswith("prefix/"))


def _should_show_progress(progress: str, stderr: TextIO) -> bool:
    if progress == "always":
        return True
    if progress == "never":
        return False
    return stderr.isatty()


def _make_progress_bar(
    *,
    enabled: bool,
    stderr: TextIO,
    total: int | None,
    desc: str,
    unit: str,
    bar_format: str,
) -> _ProgressBar | None:
    if not enabled:
        return None

    from tqdm import tqdm

    return tqdm(
        total=total,
        desc=desc,
        unit=unit,
        file=stderr,
        bar_format=bar_format,
        dynamic_ncols=True,
        mininterval=0.5,
    )


def _progress_update(progress_bar: _ProgressBar | None) -> Callable[[], None] | None:
    if progress_bar is None:
        return None

    def update() -> None:
        progress_bar.update()

    return update


@contextmanager
def _cleanup_plan_progress(
    *, enabled: bool, stderr: TextIO
) -> Generator[tuple[Callable[[str], None] | None, Callable[[int, int], None] | None]]:
    progress_bar = _make_progress_bar(
        enabled=enabled,
        stderr=stderr,
        total=None,
        desc="Planning cleanup",
        unit=" tiles",
        bar_format="{desc} [{elapsed}]",
    )
    if progress_bar is None:
        yield None, None
        return

    stopped = Event()
    classified_count = 0

    def stage(description: str) -> None:
        progress_bar.bar_format = "{desc} [{elapsed}]"
        progress_bar.total = None
        progress_bar.reset()
        progress_bar.set_description(description)

    def classification(completed: int, total: int) -> None:
        nonlocal classified_count
        if completed == 0:
            classified_count = 0
            progress_bar.bar_format = (
                "{desc} {percentage:3.0f}%|{bar}| "
                "{n:,.0f}/{total:,.0f} tiles [{elapsed}<{remaining}, {rate_fmt}]"
            )
            progress_bar.reset(total=total)
        progress_bar.update(completed - classified_count)
        classified_count = completed
        if completed == total:
            progress_bar.refresh()

    def refresh() -> None:
        while not stopped.wait(1):
            progress_bar.refresh()

    refresher = Thread(target=refresh, name="cleanup-plan-progress", daemon=True)
    refresher.start()
    try:
        yield stage, classification
    finally:
        stopped.set()
        refresher.join()
        progress_bar.close()


def print_summary(
    *,
    inventory,
    stats,
    bucket: str,
    prefix: str,
    layout: str,
    matrix_set: str,
    output_dir: Path,
    summary_path: Path,
    processing_time_seconds: float,
    stdout: TextIO,
) -> None:
    print("Tile inventory complete", file=stdout)
    print(f"Bucket: {bucket}", file=stdout)
    print(f"Prefix: {prefix or '(none)'}", file=stdout)
    print(f"Layout: {layout}", file=stdout)
    print(f"Matrix set: {matrix_set}", file=stdout)
    print(f"Output directory: {output_dir}", file=stdout)
    print(f"Skipped object count: {inventory.skipped_object_count:,}", file=stdout)
    print(f"Excluded by level count: {inventory.excluded_by_level_count:,}", file=stdout)
    print(f"Total tile count: {inventory.total_tile_count:,}", file=stdout)
    print(
        f"Total processing time: {_format_duration_seconds(processing_time_seconds)}",
        file=stdout,
    )
    generated_file_count = len({stat.output_file for stat in stats if stat.output_file is not None})
    print(f"Generated file count: {generated_file_count:,}", file=stdout)
    print(f"Summary JSON path: {summary_path}", file=stdout)

    if not stats:
        return

    print("", file=stdout)
    rows = [
        (
            str(stat.level),
            f"{stat.tile_count:,}",
            _date_range(stat.min_date_last_modified, stat.max_date_last_modified),
        )
        for stat in stats
    ]
    headers = ("Level", "Tiles", "Last modified")
    widths = tuple(
        max(len(header), *(len(row[index]) for row in rows)) for index, header in enumerate(headers)
    )
    print(_format_summary_row(headers, widths), file=stdout)
    print("  ".join("-" * width for width in widths), file=stdout)
    for row in rows:
        print(_format_summary_row(row, widths), file=stdout)


def _date_range(start, end) -> str:
    if start is None or end is None:
        return "(none)"
    start_date = start.date().isoformat()
    end_date = end.date().isoformat()
    if start_date == end_date:
        return start_date
    return f"{start_date} to {end_date}"


def _format_summary_row(row, widths) -> str:
    level, tiles, last_modified = row
    level_width, tiles_width, last_modified_width = widths
    return f"{level:>{level_width}}  {tiles:>{tiles_width}}  {last_modified:<{last_modified_width}}"


def _format_duration_seconds(seconds: float) -> str:
    return humanize.precisedelta(seconds, minimum_unit="seconds", format="%0.3f")
