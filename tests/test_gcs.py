from contextlib import closing
from email.parser import Parser
from http import HTTPStatus
from threading import Barrier, Event
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from google.api_core.exceptions import BadRequest, NotFound, PreconditionFailed
from google.auth.credentials import AnonymousCredentials, Credentials
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from requests import Request, Response

from tilewarden import gcs


class FakeBlob:
    def __init__(self, name, *, time_created=None, updated=None, generation=None, size=None):
        self.name = name
        self.time_created = time_created
        self.updated = updated
        self.generation = generation
        self.size = size


class FakeBucket:
    def __init__(self):
        self.calls = []
        self.responses = {
            None: [
                FakeBlob("metadata.json"),
                FakeBlob("Terrain/1/0/0", time_created="created-0", updated="updated-0"),
                FakeBlob("Terrain/1/0/1", time_created="created-1", updated="updated-1"),
            ],
            "Terrain/": [
                FakeBlob(
                    "Terrain/1/0/0",
                    time_created="created-0",
                    updated="updated-0",
                    generation=123,
                    size=456,
                ),
                FakeBlob("Terrain/1/0/1", time_created="created-1", updated="updated-1"),
            ],
            "Terrain/1/": [
                FakeBlob("Terrain/1/0/0", time_created="created-0", updated="updated-0"),
            ],
            "Terrain/3/": [
                FakeBlob("Terrain/3/0/0", time_created="created-3", updated="updated-3"),
            ],
        }

    def list_blobs(self, prefix=None, max_results=None, fields=None):
        self.calls.append((prefix, max_results, fields))
        blobs = self.responses.get(prefix, [])
        if max_results is not None:
            return iter(blobs[:max_results])
        return SimpleNamespace(pages=iter([blobs]))

    def delete_blob(self, blob_name, *, if_generation_match):
        self.calls.append((blob_name, if_generation_match))
        if blob_name == "missing":
            raise NotFound("missing")
        if blob_name == "replaced":
            raise PreconditionFailed("replaced")
        if blob_name == "failed":
            raise BadRequest("failed")


class FakeClient:
    created_with_project = None
    bucket_instance = FakeBucket()

    def __init__(self, project=None):
        self.__class__.created_with_project = project
        self._credentials = AnonymousCredentials()

    def bucket(self, bucket_name):
        self.bucket_name = bucket_name
        return self.bucket_instance


def test_list_source_objects_uses_storage_client_bucket_and_prefix(monkeypatch):
    FakeClient.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)

    source_objects = list(
        gcs.list_source_objects(
            bucket_name="tiles",
            prefix="Terrain/",
            layout="prefix/z/x/y",
            level_filter=None,
            project="proj",
        )
    )

    assert [source_object.name for source_object in source_objects] == [
        "Terrain/1/0/0",
        "Terrain/1/0/1",
    ]
    assert [source_object.date_created for source_object in source_objects] == [
        "created-0",
        "created-1",
    ]
    assert [source_object.date_last_modified for source_object in source_objects] == [
        "updated-0",
        "updated-1",
    ]
    assert source_objects[0].generation == "123"
    assert source_objects[0].size_bytes == 456
    assert FakeClient.created_with_project == "proj"
    assert FakeClient.bucket_instance.calls == [
        ("Terrain/", None, "items(name,timeCreated,updated,generation,size),nextPageToken")
    ]


def test_discover_listing_parameters_uses_bounded_sample(monkeypatch):
    FakeClient.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)

    discovered = gcs.discover_listing_parameters(
        bucket_name="tiles",
        prefix="",
        layout="auto",
        project="proj",
        max_results=2,
    )

    assert discovered == gcs.ListingParameters(layout="prefix/z/x/y", prefix="Terrain/")
    assert FakeClient.bucket_instance.calls == [(None, 2, "items(name),nextPageToken")]


def test_list_source_objects_batches_by_level_for_resolved_layout(monkeypatch):
    FakeClient.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)

    source_objects = list(
        gcs.list_source_objects(
            bucket_name="tiles",
            prefix="Terrain/",
            layout="prefix/z/x/y",
            level_filter={3, 1},
            project=None,
        )
    )

    assert [source_object.name for source_object in source_objects] == [
        "Terrain/1/0/0",
        "Terrain/3/0/0",
    ]
    assert [prefix for prefix, _, _ in FakeClient.bucket_instance.calls] == [
        "Terrain/1/",
        "Terrain/3/",
    ]


def test_list_source_objects_falls_back_to_broad_listing_without_resolved_prefix(monkeypatch):
    FakeClient.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)

    source_objects = list(
        gcs.list_source_objects(
            bucket_name="tiles",
            prefix="",
            layout="prefix/z/x/y",
            level_filter={1},
            project=None,
        )
    )

    assert [source_object.name for source_object in source_objects] == [
        "metadata.json",
        "Terrain/1/0/0",
        "Terrain/1/0/1",
    ]
    assert [prefix for prefix, _, _ in FakeClient.bucket_instance.calls] == [None]


def test_inventory_prefetches_one_page_and_surfaces_later_listing_error(monkeypatch):
    second_page_fetched = Event()
    fetches = []

    def pages():
        fetches.append(1)
        yield [FakeBlob("1/0/0"), FakeBlob("1/0/1")]
        fetches.append(2)
        second_page_fetched.set()
        yield [FakeBlob("1/1/0")]
        fetches.append(3)
        raise BadRequest("failed fetching next page")

    bucket = SimpleNamespace(list_blobs=lambda **kwargs: SimpleNamespace(pages=pages()))
    monkeypatch.setattr(FakeClient, "bucket_instance", bucket)
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)

    with closing(
        gcs.list_source_objects(
            bucket_name="tiles", prefix="", layout="z/x/y", level_filter=None, project=None
        )
    ) as objects:
        assert next(objects).name == "1/0/0"
        assert second_page_fetched.wait(5)
        assert fetches == [1, 2]
        assert next(objects).name == "1/0/1"
        assert next(objects).name == "1/1/0"
        with pytest.raises(gcs.GCSListingError, match="failed fetching next page"):
            next(objects)


@pytest.mark.parametrize("workers", [1, 2])
def test_delete_source_objects_uses_exact_names_and_generation_preconditions(monkeypatch, workers):
    FakeClient.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)
    candidates = [
        {"blob_name": "deleted", "generation": "100"},
        {"blob_name": "missing", "generation": "101"},
        {"blob_name": "replaced", "generation": "102"},
        {"blob_name": "failed", "generation": "103"},
    ]

    results = list(
        gcs.delete_source_objects(
            bucket_name="tiles",
            candidates=candidates,
            project="proj",
            workers=workers,
            batch_size=1,
        )
    )

    assert sorted((result.blob_name, result.outcome) for result in results) == [
        ("deleted", "deleted"),
        ("failed", "failed"),
        ("missing", "already_missing"),
        ("replaced", "generation_mismatch"),
    ]
    assert sorted(FakeClient.bucket_instance.calls) == [
        ("deleted", 100),
        ("failed", 103),
        ("missing", 101),
        ("replaced", 102),
    ]


@pytest.mark.parametrize("workers", [1, 2])
def test_delete_checks_credentials_before_starting_any_deletions(monkeypatch, workers):
    class ExpiredCredentials(Credentials):
        def refresh(self, request):
            raise RefreshError("Reauthentication is needed.")

    client = FakeClient()
    client._credentials = ExpiredCredentials()
    client.bucket_instance = FakeBucket()
    monkeypatch.setattr(gcs.storage, "Client", lambda **_: client)
    candidates = [{"blob_name": f"tile/{i}", "generation": "100"} for i in range(10)]

    with pytest.raises(gcs.GCSDeletionError, match="Reauthentication is needed") as error:
        list(
            gcs.delete_source_objects(
                bucket_name="tiles",
                candidates=candidates,
                project=None,
                workers=workers,
                batch_size=1,
            )
        )

    assert "gcloud auth application-default login" in str(error.value)
    assert client.bucket_instance.calls == []


def test_delete_reports_missing_credentials_at_initialization(monkeypatch):
    def missing_credentials(**_kwargs):
        raise DefaultCredentialsError("No credentials found.")

    monkeypatch.setattr(gcs.storage, "Client", missing_credentials)

    with pytest.raises(gcs.GCSDeletionError, match="No credentials found") as error:
        list(
            gcs.delete_source_objects(
                bucket_name="tiles",
                candidates=[{"blob_name": "tile/0", "generation": "100"}],
                project=None,
            )
        )

    assert "gcloud auth application-default login" in str(error.value)


def test_delete_refreshes_credentials_before_deleting(monkeypatch):
    class RefreshableCredentials(Credentials):
        def refresh(self, request):
            self.token = "refreshed"

    credentials = RefreshableCredentials()

    class AuthenticatedBucket(FakeBucket):
        def delete_blob(self, blob_name, *, if_generation_match):
            assert credentials.token == "refreshed"
            super().delete_blob(blob_name, if_generation_match=if_generation_match)

    client = FakeClient()
    client._credentials = credentials
    client.bucket_instance = AuthenticatedBucket()
    monkeypatch.setattr(gcs.storage, "Client", lambda **_: client)

    results = list(
        gcs.delete_source_objects(
            bucket_name="tiles",
            candidates=[{"blob_name": "tile/0", "generation": "100"}],
            project=None,
        )
    )

    assert [result.outcome for result in results] == ["deleted"]
    assert client.bucket_instance.calls == [("tile/0", 100)]


def test_parallel_deletion_only_starts_a_bounded_window_before_audit(monkeypatch):
    class ConcurrentBucket(FakeBucket):
        def delete_blob(self, blob_name, *, if_generation_match):
            super().delete_blob(blob_name, if_generation_match=if_generation_match)
            first_requests.wait(timeout=5)

    first_requests = Barrier(2)
    bucket = ConcurrentBucket()
    FakeClient.bucket_instance = bucket
    monkeypatch.setattr(gcs.storage, "Client", FakeClient)
    candidates = [{"blob_name": f"tile/{i}", "generation": str(i + 100)} for i in range(10)]

    with closing(
        gcs.delete_source_objects(
            bucket_name="tiles", candidates=candidates, project=None, workers=2, batch_size=1
        )
    ) as results:
        first_result = next(results)
        assert first_result.outcome == "deleted"

    assert sorted(bucket.calls) == [("tile/0", 100), ("tile/1", 101)]


class FakeDeletionTransport:
    is_mtls = False

    def __init__(self, *, statuses=None, outer_status=200, drop_last=False):
        self.batches = []
        self.deletes = []
        self.statuses = statuses or {}
        self.outer_status = outer_status
        self.drop_last = drop_last

    def request(self, method, url, *, headers, data, **_kwargs):
        response = Response()
        response.request = Request(method, url).prepare()
        response.status_code = 204
        response._content = b""
        if method == "DELETE":
            self.deletes.append(self.target(url))
            return response

        assert method == "POST"
        assert urlsplit(url).path == "/batch/storage/v1"
        content_type = headers["Content-Type"]
        message = Parser().parsestr(f"Content-Type: {content_type}\n\n{data}")
        targets = []
        for part in message.get_payload():
            verb, sub_url, _ = part.get_payload().splitlines()[0].split()
            assert verb == "DELETE"
            targets.append(self.target(sub_url))
        self.batches.append(targets)

        response.status_code = self.outer_status
        if self.outer_status != 200:
            return response

        response.headers["Content-Type"] = "multipart/mixed; boundary=example"
        parts = []
        for name, _ in targets[:-1] if self.drop_last else targets:
            status = HTTPStatus(self.statuses.get(name, 204))
            parts.append(
                f"--example\r\nContent-Type: application/http\r\n\r\n"
                f"HTTP/1.1 {status.value} {status.phrase}\r\n\r\n\r\n"
            )
        response._content = ("".join(parts) + "--example--\r\n").encode()
        return response

    @staticmethod
    def target(url):
        parsed = urlsplit(url)
        prefix = "/storage/v1/b/tiles/o/"
        assert parsed.path.startswith(prefix)
        name = unquote(parsed.path.removeprefix(prefix))
        query = parse_qs(parsed.query)
        assert "generation" not in query
        (generation,) = query["ifGenerationMatch"]
        return name, generation


def use_test_transport(monkeypatch, transport):
    client = gcs.storage.Client(project="test", credentials=AnonymousCredentials(), _http=transport)
    monkeypatch.setattr(gcs.storage, "Client", lambda **_: client)


@pytest.mark.parametrize("workers", [1, 2])
def test_batch_deletion_limits_requests_and_classifies_each_response(monkeypatch, workers):
    targets = [(f"tile/{i} #?", str(i + 100)) for i in range(102)]
    candidates = [{"blob_name": name, "generation": gen} for name, gen in targets]
    transport = FakeDeletionTransport(
        statuses={targets[i][0]: code for i, code in enumerate([404, 412, 403, 429])}
    )
    use_test_transport(monkeypatch, transport)

    results = list(
        gcs.delete_source_objects(
            bucket_name="tiles",
            candidates=candidates,
            project=None,
            workers=workers,
            batch_size=100,
        )
    )

    assert sorted(transport.batches, key=len, reverse=True) == [targets[:100], targets[100:]]
    assert transport.deletes == [targets[3]]  # Only the throttled subrequest was retried.
    by_name = {result.blob_name: result for result in results}
    assert len(by_name) == len(results) == len(targets)
    assert [by_name[name].generation for name, _ in targets] == [gen for _, gen in targets]
    assert [by_name[name].outcome for name, _ in targets] == [
        "already_missing",
        "generation_mismatch",
        "failed",
        *["deleted"] * 99,
    ]
    assert "403" in by_name[targets[2][0]].error


@pytest.mark.parametrize(
    ("outer_status", "drop_last", "detail"),
    [(404, False, "404"), (200, True, "Expected a response for every request")],
)
def test_batch_deletion_audits_unknown_outcomes_as_failures(
    monkeypatch, outer_status, drop_last, detail
):
    transport = FakeDeletionTransport(outer_status=outer_status, drop_last=drop_last)
    use_test_transport(monkeypatch, transport)
    candidates = [
        {"blob_name": "tile/0", "generation": "100"},
        {"blob_name": "tile/1", "generation": "101"},
    ]

    results = list(
        gcs.delete_source_objects(
            bucket_name="tiles", candidates=candidates, project=None, batch_size=2
        )
    )

    assert [(result.blob_name, result.outcome) for result in results] == [
        ("tile/0", "failed"),
        ("tile/1", "failed"),
    ]
    assert all(
        "deletion outcome unknown" in result.error and detail in result.error for result in results
    )
    assert not transport.deletes
