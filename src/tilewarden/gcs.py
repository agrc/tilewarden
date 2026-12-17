"""Google Cloud Storage listing and guarded deletion adapter."""

from __future__ import annotations

from collections.abc import Generator, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from itertools import batched, islice

from google.api_core.exceptions import (
    GoogleAPIError,
    NotFound,
    PreconditionFailed,
    from_http_response,
)
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.cloud import storage
from google.cloud.storage.batch import Batch
from google.cloud.storage.retry import DEFAULT_RETRY
from requests import Response
from requests.exceptions import RequestException

from tilewarden.inventory import SourceObject
from tilewarden.parsing import parse_blob_name, resolve_layout, resolve_prefix

DISCOVERY_SAMPLE_SIZE = 50
MAX_DELETE_WORKERS = 32
MAX_DELETE_BATCH_SIZE = 100
_INVENTORY_LIST_FIELDS = "items(name,timeCreated,updated,generation,size),nextPageToken"
_RETRYABLE_BATCH_STATUSES = {408, 429, 500, 502, 503, 504}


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


class _DeletionBatch(Batch):
    def finish(self, raise_exception: bool = True) -> list[Response]:
        # Batch.__exit__ sends the request but discards the per-object responses.
        # Retrying the envelope is safe because every delete is generation-guarded.
        self.responses = DEFAULT_RETRY(super().finish)(raise_exception=raise_exception)
        return self.responses


def delete_source_objects(
    *,
    bucket_name: str,
    candidates: list[dict[str, object]],
    project: str | None,
    workers: int = MAX_DELETE_WORKERS,
    batch_size: int = MAX_DELETE_BATCH_SIZE,
) -> Generator[DeletionResult]:
    """Delete exact manifest objects with generation-match preconditions."""

    if not 1 <= workers <= MAX_DELETE_WORKERS:
        raise GCSDeletionError(f"Deletion workers must be between 1 and {MAX_DELETE_WORKERS}.")
    if not 1 <= batch_size <= MAX_DELETE_BATCH_SIZE:
        raise GCSDeletionError(
            f"Deletion batch size must be between 1 and {MAX_DELETE_BATCH_SIZE}."
        )

    try:
        client = storage.Client(project=project)
        client._credentials.before_request(Request(), "GET", "https://storage.googleapis.com/", {})
        bucket = client.bucket(bucket_name)
    except GoogleAuthError as exc:
        message = (
            f"Could not authenticate deletion for gs://{bucket_name}: {exc} "
            "If using local Application Default Credentials, run "
            "`gcloud auth application-default login`."
        )
        raise GCSDeletionError(message) from exc
    except (GoogleAPIError, RequestException) as exc:
        message = f"Could not initialize deletion for gs://{bucket_name}: {exc}"
        raise GCSDeletionError(message) from exc

    def delete_group(group: tuple[tuple[str, str], ...]) -> list[DeletionResult]:
        if len(group) == 1:
            return [_delete_source_object(bucket, *group[0])]
        return _delete_source_object_batch(client, bucket, group)

    objects = (
        (str(candidate["blob_name"]), str(candidate["generation"])) for candidate in candidates
    )
    remaining = batched(objects, batch_size, strict=False)
    if workers == 1:
        for group in remaining:
            yield from delete_group(group)
        return

    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        pending = {executor.submit(delete_group, group) for group in islice(remaining, workers)}
        while pending:
            completed, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                # Refill only after the caller has recorded the group's results.
                yield from future.result()
                if (group := next(remaining, None)) is not None:
                    pending.add(executor.submit(delete_group, group))
    finally:
        executor.shutdown(cancel_futures=True)


def _delete_source_object(
    bucket: storage.Bucket, blob_name: str, generation: str
) -> DeletionResult:
    try:
        bucket.delete_blob(blob_name, if_generation_match=int(generation))
    except (GoogleAPIError, GoogleAuthError, RequestException) as exc:
        return _delete_failure(blob_name, generation, exc)
    return DeletionResult(blob_name, generation, "deleted")


def _delete_source_object_batch(
    client: storage.Client, bucket: storage.Bucket, group: tuple[tuple[str, str], ...]
) -> list[DeletionResult]:
    try:
        with _DeletionBatch(client, raise_exception=False) as batch:
            for blob_name, generation in group:
                bucket.delete_blob(blob_name, if_generation_match=int(generation))
    except (GoogleAPIError, GoogleAuthError, RequestException, ValueError) as exc:
        error = f"Batch response unavailable; deletion outcome unknown: {exc}"
        return [DeletionResult(name, generation, "failed", error) for name, generation in group]

    results = []
    for (blob_name, generation), response in zip(group, batch.responses, strict=True):
        if 200 <= response.status_code < 300:
            result = DeletionResult(blob_name, generation, "deleted")
        elif response.status_code in _RETRYABLE_BATCH_STATUSES:
            # The batch transport does not retry individual subrequests.
            result = _delete_source_object(bucket, blob_name, generation)
        else:
            result = _delete_failure(blob_name, generation, from_http_response(response))
        results.append(result)
    return results


def _delete_failure(
    blob_name: str, generation: str, exc: GoogleAPIError | GoogleAuthError | RequestException
) -> DeletionResult:
    if isinstance(exc, NotFound):
        return DeletionResult(blob_name, generation, "already_missing")
    if isinstance(exc, PreconditionFailed):
        return DeletionResult(blob_name, generation, "generation_mismatch")
    return DeletionResult(blob_name, generation, "failed", str(exc))


def list_source_objects(
    *,
    bucket_name: str,
    prefix: str,
    layout: str,
    level_filter: set[int] | None,
    project: str | None,
) -> Generator[SourceObject]:
    """Yield source object metadata from a GCS bucket using only list operations."""

    try:
        client = storage.Client(project=project)
        bucket = client.bucket(bucket_name)
        listing_prefixes = _listing_prefixes(
            prefix=prefix,
            layout=layout,
            level_filter=level_filter,
        )
        prefixes: list[str | None] = (
            [prefix or None] if listing_prefixes is None else list(listing_prefixes)
        )
        pages = _inventory_pages(bucket, prefixes)
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            pending = executor.submit(next, pages, None)
            while (page := pending.result()) is not None:
                # Keep only one page ahead while the caller parses the current page.
                pending = executor.submit(next, pages, None)
                yield from _source_objects_from_blobs(page)
        finally:
            executor.shutdown(cancel_futures=True)
    except (GoogleAuthError, GoogleAPIError, RequestException) as exc:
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
        for blob in bucket.list_blobs(
            prefix=prefix or None, max_results=max_results, fields="items(name),nextPageToken"
        ):
            discovered = _discover_listing_parameters(blob.name, layout)
            if discovered is not None:
                return discovered
        return None
    except (GoogleAuthError, GoogleAPIError, RequestException) as exc:
        raise GCSListingError(f"Could not list gs://{bucket_name}: {exc}") from exc


def _inventory_pages(
    bucket: storage.Bucket, prefixes: Iterable[str | None]
) -> Iterator[Iterable[storage.Blob]]:
    for prefix in prefixes:
        yield from bucket.list_blobs(prefix=prefix, fields=_INVENTORY_LIST_FIELDS).pages


def _source_objects_from_blobs(blobs: Iterable[storage.Blob]) -> Iterator[SourceObject]:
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
