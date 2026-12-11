"""Google Cloud Storage listing and guarded deletion adapter."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from itertools import islice

from google.api_core.exceptions import GoogleAPIError, NotFound, PreconditionFailed
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import storage

from tilewarden.inventory import SourceObject
from tilewarden.parsing import parse_blob_name, resolve_layout, resolve_prefix

DISCOVERY_SAMPLE_SIZE = 50
MAX_DELETE_WORKERS = 32


@dataclass(frozen=True, slots=True)
class ListingParameters:
    layout: str
    prefix: str


class GCSListingError(RuntimeError):
    """Raised when bucket listing fails."""


class GCSDeletionError(RuntimeError):
    """Raised when guarded deletion cannot be initialized."""


@dataclass(frozen=True, slots=True)
class DeletionResult:
    blob_name: str
    generation: str
    outcome: str
    error: str | None = None


def delete_source_objects(
    *,
    bucket_name: str,
    candidates: list[dict[str, object]],
    project: str | None,
    workers: int = 1,
) -> Generator[DeletionResult]:
    """Delete exact manifest objects with generation-match preconditions."""

    if not 1 <= workers <= MAX_DELETE_WORKERS:
        raise GCSDeletionError(f"Deletion workers must be between 1 and {MAX_DELETE_WORKERS}.")

    try:
        client = storage.Client(project=project)
        bucket = client.bucket(bucket_name)
    except (DefaultCredentialsError, GoogleAPIError) as exc:
        message = f"Could not initialize deletion for gs://{bucket_name}: {exc}"
        raise GCSDeletionError(message) from exc

    if workers == 1:
        for candidate in candidates:
            yield _delete_source_object(bucket, candidate)
        return

    remaining = iter(candidates)
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        pending = {
            executor.submit(_delete_source_object, bucket, candidate)
            for candidate in islice(remaining, workers)
        }
        while pending:
            completed, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                # Refill only after the caller has recorded the result.
                yield future.result()
                if (candidate := next(remaining, None)) is not None:
                    pending.add(executor.submit(_delete_source_object, bucket, candidate))
    finally:
        executor.shutdown(cancel_futures=True)


def _delete_source_object(bucket: storage.Bucket, candidate: dict[str, object]) -> DeletionResult:
    blob_name = str(candidate["blob_name"])
    generation = str(candidate["generation"])
    try:
        bucket.delete_blob(blob_name, if_generation_match=int(generation))
    except NotFound:
        return DeletionResult(blob_name, generation, "already_missing")
    except PreconditionFailed:
        return DeletionResult(blob_name, generation, "generation_mismatch")
    except GoogleAPIError as exc:
        return DeletionResult(blob_name, generation, "failed", str(exc))
    return DeletionResult(blob_name, generation, "deleted")


def list_source_objects(
    *,
    bucket_name: str,
    prefix: str,
    layout: str,
    level_filter: set[int] | None,
    project: str | None,
) -> Iterator[SourceObject]:
    """Yield source object metadata from a GCS bucket using only list operations."""

    try:
        client = storage.Client(project=project)
        bucket = client.bucket(bucket_name)
        listing_prefixes = _listing_prefixes(
            prefix=prefix,
            layout=layout,
            level_filter=level_filter,
        )
        if listing_prefixes is None:
            yield from _source_objects_from_blobs(bucket.list_blobs(prefix=prefix or None))
            return

        for listing_prefix in listing_prefixes:
            yield from _source_objects_from_blobs(bucket.list_blobs(prefix=listing_prefix))
    except (DefaultCredentialsError, GoogleAPIError) as exc:
        raise GCSListingError(f"Could not list gs://{bucket_name}: {exc}") from exc


def discover_listing_parameters(
    *,
    bucket_name: str,
    prefix: str,
    layout: str,
    project: str | None,
    max_results: int = DISCOVERY_SAMPLE_SIZE,
) -> ListingParameters | None:
    """Infer a concrete layout and tile prefix from a bounded sample of blob names."""

    try:
        client = storage.Client(project=project)
        bucket = client.bucket(bucket_name)
        for blob in bucket.list_blobs(prefix=prefix or None, max_results=max_results):
            discovered = _discover_listing_parameters(blob.name, layout)
            if discovered is not None:
                return discovered
        return None
    except (DefaultCredentialsError, GoogleAPIError) as exc:
        raise GCSListingError(f"Could not list gs://{bucket_name}: {exc}") from exc


def _source_objects_from_blobs(blobs: Iterator[object]) -> Iterator[SourceObject]:
    for blob in blobs:
        yield SourceObject(
            name=blob.name,
            date_created=blob.time_created,
            date_last_modified=blob.updated,
            generation=str(blob.generation) if blob.generation is not None else None,
            size_bytes=blob.size,
        )


def _discover_listing_parameters(blob_name: str, layout: str) -> ListingParameters | None:
    if layout == "auto":
        resolved_layout = resolve_layout(blob_name, layout)
        if resolved_layout is None:
            return None
        resolved_prefix = resolve_prefix(blob_name, layout)
        if resolved_prefix is None:
            return None
        return ListingParameters(layout=resolved_layout, prefix=resolved_prefix)

    if parse_blob_name(blob_name, layout) is None:
        return None

    resolved_prefix = resolve_prefix(blob_name, layout)
    if resolved_prefix is None:
        return None
    return ListingParameters(layout=layout, prefix=resolved_prefix)


def _listing_prefixes(
    *, prefix: str, layout: str, level_filter: set[int] | None
) -> list[str] | None:
    if level_filter is None or layout == "auto":
        return None
    if layout.startswith("prefix/") and prefix == "":
        return None
    return [f"{prefix}{level}/" for level in sorted(level_filter)]
