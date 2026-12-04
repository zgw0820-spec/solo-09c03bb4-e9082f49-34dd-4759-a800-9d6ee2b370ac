from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.seed import Fault, build_archive, pattern_source
from app.codec import ROLE_DATA1, ROLE_PARITY, stripe_count_for

S = 4096
ORIG_LEN = 90_000


@pytest.fixture()
def env(tmp_path):
    data_dir = tmp_path / "data"
    spool_dir = tmp_path / "spool"
    source = pattern_source(ORIG_LEN)

    build_archive(data_dir, "healthy", source, S)
    build_archive(
        data_dir,
        "recover",
        source,
        S,
        faults=[Fault(stripe=1, role="data0", mode="corrupt", offsets=(0, 123))],
    )
    # stripe 2 data1 start: stripe base 2*2S + S = 5S
    fail_offset = 5 * S
    build_archive(
        data_dir,
        "broken",
        source,
        S,
        faults=[
            Fault(stripe=2, role=ROLE_DATA1, mode="corrupt"),
            Fault(stripe=2, role=ROLE_PARITY, mode="corrupt"),
        ],
    )
    settings = Settings(data_dir=data_dir, spool_dir=spool_dir, block_size=512)
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, data_dir, spool_dir, source, fail_offset


def test_health_and_catalogue(env):
    client, _data, _spool, _source, _fail = env
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert set(body["archives"]) == {"healthy", "recover", "broken"}

    r = client.get("/v1/archives")
    assert r.status_code == 200
    ids = {a["archive_id"] for a in r.json()["archives"]}
    assert ids == {"healthy", "recover", "broken"}
    healthy = next(a for a in r.json()["archives"] if a["archive_id"] == "healthy")
    assert healthy["original_length"] == ORIG_LEN
    assert healthy["stripe_count"] == stripe_count_for(ORIG_LEN, S)

    r = client.get("/v1/archives/healthy/manifest")
    assert r.status_code == 200
    assert len(r.json()["slices"]) == healthy["stripe_count"] * 3


def test_direct_read_query_route_and_headers(env):
    client, _data, _spool, source, _fail = env
    offset, length = 10_000, 4_097
    r = client.get(
        "/read", params={"archive_id": "healthy", "offset": offset, "length": length}
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert len(r.content) == length
    assert r.content == source[offset : offset + length]
    assert r.headers["x-payload-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert r.headers["x-read-offset"] == str(offset)
    assert r.headers["x-read-length"] == str(length)
    assert r.headers["x-recovery-events"] == "-"
    assert r.headers["x-stripes-read"]  # non-empty


def test_path_and_post_routes(env):
    client, _data, _spool, source, _fail = env
    offset, length = 100, 5000
    r = client.get(
        f"/v1/archives/healthy/read", params={"offset": offset, "length": length}
    )
    assert r.status_code == 200
    assert r.content == source[offset : offset + length]

    r = client.post("/read", json={"archive_id": "healthy", "offset": offset, "length": length})
    assert r.status_code == 200
    assert r.content == source[offset : offset + length]

    r = client.get("/api/v1/read", params={"archive_id": "healthy", "offset": 0, "length": 16})
    assert r.status_code == 200
    assert r.content == source[0:16]


def test_recovery_over_http(env):
    client, _data, _spool, source, _fail = env
    offset, length = 2 * S, S  # corrupted stripe1 data0
    r = client.get(
        "/read", params={"archive_id": "recover", "offset": offset, "length": length}
    )
    assert r.status_code == 200, r.text
    assert r.content == source[offset : offset + length]
    assert "stripe=1:data0:recovered" in r.headers["x-recovery-events"]
    assert r.headers["x-recovered-slices"] == "stripe=1:data0"
    assert r.headers["x-payload-sha256"] == hashlib.sha256(r.content).hexdigest()


def test_recovery_failure_reports_first_offset_no_partial_body(env):
    client, _data, _spool, _source, fail_offset = env
    offset, length = fail_offset - 2_000, 3_000  # crosses into damaged data1
    r = client.get(
        "/read", params={"archive_id": "broken", "offset": offset, "length": length}
    )
    assert r.status_code == 409
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "unrecoverable_slice"
    assert body["offset"] == fail_offset
    assert body["stripe"] == 2
    assert body["slice_role"] == ROLE_DATA1
    assert body["reason"] == "helper_checksum_failed"
    # The error is a small JSON document, never the requested recording bytes.
    assert "application/json" in r.headers["content-type"]
    assert len(r.content) < 4096
    assert len(r.content) < length


def test_range_out_of_bounds_is_400(env):
    client, _data, _spool, _source, _fail = env
    r = client.get(
        "/read", params={"archive_id": "healthy", "offset": ORIG_LEN, "length": 1}
    )
    assert r.status_code == 400
    body = r.json()
    assert body["code"] == "range_out_of_bounds"
    assert body["original_length"] == ORIG_LEN
    assert body["requested_end"] == ORIG_LEN + 1

    r = client.get(
        "/read", params={"archive_id": "healthy", "offset": ORIG_LEN - 1, "length": 2}
    )
    assert r.status_code == 400


def test_unknown_archive_is_404(env):
    client, _data, _spool, _source, _fail = env
    r = client.get("/read", params={"archive_id": "ghost", "offset": 0, "length": 10})
    assert r.status_code == 404
    assert r.json()["code"] == "archive_not_found"
    assert "healthy" in r.json()["available"]


@pytest.mark.parametrize(
    "params",
    [
        {"archive_id": "healthy", "offset": -1, "length": 10},
        {"archive_id": "healthy", "offset": 0, "length": 0},
        {"archive_id": "healthy", "offset": 0, "length": -3},
        {"offset": 0, "length": 10},  # missing archive_id
        {"archive_id": "healthy", "offset": "abc", "length": 10},
    ],
)
def test_invalid_parameters_are_422(env, params):
    client, *_ = env
    r = client.get("/read", params=params)
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_parameter"


def test_parameter_aliases_are_accepted(env):
    client, _data, _spool, source, _fail = env
    offset, length = 200, 3000
    # GET aliases: archive / start / len
    r = client.get(
        "/read",
        params={"archive": "healthy", "start": offset, "len": length},
    )
    assert r.status_code == 200, r.text
    assert r.content == source[offset : offset + length]

    # Alternative aliases id / start_byte / size on the path route.
    r = client.get(
        "/v1/archives/healthy/read",
        params={"start_byte": offset, "size": length},
    )
    assert r.status_code == 200
    assert r.content == source[offset : offset + length]

    # POST with alias field names.
    r = client.post(
        "/read",
        json={"id": "healthy", "start": offset, "size": length},
    )
    assert r.status_code == 200
    assert r.content == source[offset : offset + length]

    # No id at all -> consistent 422.
    r = client.get("/read", params={"offset": 0, "length": 10})
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_parameter"


def test_spool_files_are_cleaned_after_requests(env):
    client, _data, spool_dir, _source, _fail = env
    r = client.get(
        "/read", params={"archive_id": "healthy", "offset": 0, "length": 1024}
    )
    assert r.status_code == 200
    # BackgroundTask unlinks the spool after the response is sent.
    leftovers = list(spool_dir.glob("read-*.bin"))
    assert leftovers == []
