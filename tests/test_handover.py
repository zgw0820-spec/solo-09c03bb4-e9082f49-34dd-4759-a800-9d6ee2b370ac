"""Tests for published handover archives (剪辑交接 / cross-segment reads).

Covers the publish API contract (atomic all-or-nothing rejection),
persistence across restart, byte-exact ordered cross-source assembly with
duplicate segments, bounded streaming reuse, manifest-drift detection with
handover-coordinate offsets, and mapping of original recovery failures into
the new archive's coordinate space.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.handover import HANDOVER_KIND, HandoverStore, handover_path_for
from app.main import create_app
from app.seed import Fault, build_archive, pattern_source

S = 4096
ORIG_A = 90_000
ORIG_B = 70_000

# Handover geometry used by most tests:
#   seg0: alpha[10000:15000]                 comp [0, 5000)
#   seg1: beta[2S:3S] (stripe1 data0 damaged) comp [5000, 9096)
#   seg2: alpha[10000:15000] (duplicate)      comp [9096, 14096)
SEGMENTS = [
    {"source_id": "alpha", "offset": 10_000, "length": 5_000},
    {"source_id": "beta", "offset": 2 * S, "length": S},
    {"source_id": "alpha", "offset": 10_000, "length": 5_000},
]
HANDOVER_TOTAL = 5_000 + S + 5_000
HANDOVER_ID = "cut-01"


@pytest.fixture()
def env(tmp_path):
    data_dir = tmp_path / "data"
    spool_dir = tmp_path / "spool"
    handover_dir = data_dir / "compilations"

    source_a = pattern_source(ORIG_A)
    source_b = pattern_source(ORIG_B)
    build_archive(data_dir, "alpha", source_a, S)
    build_archive(
        data_dir,
        "beta",
        source_b,
        S,
        faults=[Fault(stripe=1, role="data0", mode="corrupt", offsets=(0, 123))],
    )
    # stripe 2 data1 starts at 5S; data1 + parity both damaged.
    fail_offset = 5 * S
    build_archive(
        data_dir,
        "broken",
        source_a,
        S,
        faults=[
            Fault(stripe=2, role="data1", mode="corrupt"),
            Fault(stripe=2, role="parity", mode="corrupt"),
        ],
    )

    settings = Settings(
        data_dir=data_dir,
        spool_dir=spool_dir,
        block_size=512,
        handover_dir=handover_dir,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield {
            "client": client,
            "app": app,
            "data_dir": data_dir,
            "spool_dir": spool_dir,
            "handover_dir": handover_dir,
            "source_a": source_a,
            "source_b": source_b,
            "fail_offset": fail_offset,
            "settings": settings,
        }


def _expected_cut(env, offset: int = 0, length: int = HANDOVER_TOTAL) -> bytes:
    full = (
        env["source_a"][10_000:15_000]
        + env["source_b"][2 * S : 3 * S]
        + env["source_a"][10_000:15_000]
    )
    return full[offset : offset + length]


def _publish_cut(client, **overrides):
    body = {"archive_id": HANDOVER_ID, "segments": SEGMENTS}
    body.update(overrides)
    return client.post("/publish", json=body)


# ---------------------------------------------------------------------------
# Publish happy path / API surface
# ---------------------------------------------------------------------------


def test_publish_creates_document_and_reads_cross_segments_byte_exact(env):
    client = env["client"]
    r = _publish_cut(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["archive_id"] == HANDOVER_ID
    assert body["kind"] == HANDOVER_KIND
    assert body["segment_count"] == 3
    assert body["original_length"] == HANDOVER_TOTAL
    assert body["sources"] == ["alpha", "beta"]
    assert body["read"].startswith(f"/read?archive_id={HANDOVER_ID}&offset=0&length=")

    doc_path = handover_path_for(env["handover_dir"], HANDOVER_ID)
    assert doc_path.is_file()
    doc = json.loads(doc_path.read_text(encoding="utf-8"))
    assert doc["kind"] == HANDOVER_KIND
    assert [s["source_id"] for s in doc["segments"]] == ["alpha", "beta", "alpha"]
    assert len(doc["sources"]) == 2
    assert all(len(s["manifest_sha256"]) == 64 for s in doc["sources"])

    r = client.get(
        "/read",
        params={"archive_id": HANDOVER_ID, "offset": 0, "length": HANDOVER_TOTAL},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/octet-stream")
    assert len(r.content) == HANDOVER_TOTAL
    assert r.content == _expected_cut(env)
    assert r.headers["x-archive-id"] == HANDOVER_ID
    assert r.headers["x-archive-kind"] == HANDOVER_KIND
    assert r.headers["x-original-length"] == str(HANDOVER_TOTAL)
    assert r.headers["x-payload-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert r.headers["x-sources-read"] == "alpha,beta"
    assert r.headers["x-handover-segments"] == "0,1,2"
    # The beta segment needed XOR recovery; refs are source-qualified.
    assert r.headers["x-recovered-slices"] == "beta:stripe=1:data0"
    assert "beta:stripe=1:data0:recovered:checksum_or_length_failed" in r.headers[
        "x-recovery-events"
    ]
    assert r.headers["x-stripes-read"] == "alpha#1,beta#1"


@pytest.mark.parametrize(
    "route,payload",
    [
        (
            "/api/v1/publish",
            {
                "new_archive_id": "alias-cut",
                "items": [
                    {"source_archive_id": "alpha", "start": 100, "size": 200},
                ],
            },
        ),
        (
            "/v1/handovers",
            {
                "id": "alias-cut-2",
                "clips": [{"archive_id": "beta", "offset": 0, "length": 16}],
            },
        ),
        (
            "/handovers",
            {
                "name": "alias-cut-3",
                "ranges": [{"source": "alpha", "offset": 0, "length": 16}],
            },
        ),
    ],
)
def test_publish_accepts_alias_routes_and_field_aliases(env, route, payload):
    client = env["client"]
    r = client.post(route, json=payload)
    assert r.status_code == 200, r.text
    new_id = payload.get("new_archive_id") or payload.get("id") or payload.get("name")
    # Each payload declares one 16-byte read at handover offset 0; the source
    # coordinate is the segment's own offset (100 for the first alias case).
    seg = payload["items"][0] if "items" in payload else (
        payload["clips"][0] if "clips" in payload else payload["ranges"][0]
    )
    src_id = seg.get("source_archive_id") or seg.get("archive_id") or seg.get("source")
    src_off = seg.get("offset", seg.get("start", 0))
    src = env["source_a"] if src_id == "alpha" else env["source_b"]
    r2 = client.get("/read", params={"archive_id": new_id, "offset": 0, "length": 16})
    assert r2.status_code == 200, r2.text
    assert r2.content == src[src_off : src_off + 16]


def test_subrange_crosses_segment_boundaries_in_order(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200

    # 100 bytes before the seg0/seg1 boundary at comp 5000, 300 after.
    off, length = 4_900, 400
    r = client.get(
        "/read", params={"archive_id": HANDOVER_ID, "offset": off, "length": length}
    )
    assert r.status_code == 200, r.text
    assert r.content == _expected_cut(env, off, length)
    assert r.headers["x-handover-segments"] == "0,1"

    # Spanning all three segments (starts inside seg0, ends inside seg2).
    off, length = 4_000, 8_000
    r = client.get(
        "/read", params={"archive_id": HANDOVER_ID, "offset": off, "length": length}
    )
    assert r.status_code == 200, r.text
    assert r.content == _expected_cut(env, off, length)
    assert r.headers["x-handover-segments"] == "0,1,2"


def test_duplicate_segment_is_repeated_byte_for_byte(env):
    client = env["client"]
    body = {
        "archive_id": "dup",
        "segments": [
            {"source_id": "alpha", "offset": 0, "length": 100},
            {"source_id": "alpha", "offset": 0, "length": 100},
            {"source_id": "alpha", "offset": 0, "length": 100},
        ],
    }
    r = client.post("/publish", json=body)
    assert r.status_code == 200, r.text
    r = client.get("/read", params={"archive_id": "dup", "offset": 0, "length": 300})
    assert r.status_code == 200
    assert r.content == env["source_a"][0:100] * 3
    assert r.headers["x-handover-segments"] == "0,1,2"


def test_path_style_read_route_serves_handover(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    r = client.get(
        f"/v1/archives/{HANDOVER_ID}/read",
        params={"offset": 0, "length": 128},
    )
    assert r.status_code == 200, r.text
    assert r.content == _expected_cut(env, 0, 128)


def test_post_read_json_serves_handover(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    r = client.post(
        "/read",
        json={"archive_id": HANDOVER_ID, "offset": 4_900, "length": 400},
    )
    assert r.status_code == 200, r.text
    assert r.content == _expected_cut(env, 4_900, 400)


def test_extra_publish_route_and_handover_id_alias(env):
    client = env["client"]
    r = client.post(
        "/api/v1/handover/publish",
        json={
            "handover_id": "ho-alias-4",
            "segments": [{"source_id": "alpha", "offset": 50, "length": 32}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["archive_id"] == "ho-alias-4"
    r2 = client.get("/read", params={"archive_id": "ho-alias-4", "offset": 0, "length": 32})
    assert r2.status_code == 200, r2.text
    assert r2.content == env["source_a"][50:82]


# ---------------------------------------------------------------------------
# Atomic publication rejection
# ---------------------------------------------------------------------------


def test_duplicate_handover_id_is_409_and_document_unchanged(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    doc_path = handover_path_for(env["handover_dir"], HANDOVER_ID)
    before = doc_path.read_bytes()

    r = _publish_cut(client)
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "archive_id_taken"
    assert body["archive_id"] == HANDOVER_ID
    assert body["occupied_by"] == "handover"
    assert doc_path.read_bytes() == before  # no overwrite


def test_new_id_occupies_an_existing_plain_cold_archive(env):
    client = env["client"]
    r = client.post(
        "/publish",
        json={"archive_id": "alpha", "segments": [{"source_id": "alpha", "offset": 0, "length": 1}]},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "archive_id_taken"
    assert r.json()["occupied_by"] == "cold_archive"
    assert not handover_path_for(env["handover_dir"], "alpha").exists()


def test_missing_source_is_404_and_nothing_published(env):
    client = env["client"]
    r = client.post(
        "/publish",
        json={
            "archive_id": "should-not-exist",
            "segments": [{"source_id": "ghost", "offset": 0, "length": 10}],
        },
    )
    assert r.status_code == 404
    body = r.json()
    assert body["code"] == "source_archive_not_found"
    assert body["source_id"] == "ghost"
    assert "alpha" in body["available"]
    assert not handover_path_for(env["handover_dir"], "should-not-exist").exists()


def test_out_of_bounds_segment_is_400_and_nothing_published(env):
    client = env["client"]
    r = client.post(
        "/publish",
        json={
            "archive_id": "oob",
            "segments": [{"source_id": "alpha", "offset": ORIG_A - 10, "length": 11}],
        },
    )
    assert r.status_code == 400
    body = r.json()
    assert body["code"] == "segment_range_out_of_bounds"
    assert body["source_id"] == "alpha"
    assert body["original_length"] == ORIG_A
    assert body["requested_end"] == ORIG_A + 1
    assert not handover_path_for(env["handover_dir"], "oob").exists()


def test_failure_in_later_segment_rejects_whole_publication(env):
    client = env["client"]
    r = client.post(
        "/publish",
        json={
            "archive_id": "atomic",
            "segments": [
                {"source_id": "alpha", "offset": 0, "length": 10},
                {"source_id": "beta", "offset": 0, "length": 10},
                {"source_id": "missing", "offset": 0, "length": 10},
            ],
        },
    )
    assert r.status_code == 404
    assert r.json()["segment_index"] == 2
    assert not handover_path_for(env["handover_dir"], "atomic").exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"segments": [{"source_id": "alpha", "offset": 0, "length": 1}]},  # no id
        {"archive_id": "   ", "segments": []},  # empty id / segments
        {"archive_id": "bad/id", "segments": [{"source_id": "alpha", "offset": 0, "length": 1}]},
        {"archive_id": "bad\\id", "segments": [{"source_id": "alpha", "offset": 0, "length": 1}]},
        {"archive_id": "no-seg", "segments": []},
        {"archive_id": "bad-off", "segments": [{"source_id": "alpha", "offset": -1, "length": 1}]},
        {"archive_id": "bad-len", "segments": [{"source_id": "alpha", "offset": 0, "length": 0}]},
        {"archive_id": "bad-type", "segments": [{"source_id": "alpha", "offset": "x", "length": 1}]},
        {"archive_id": "no-src", "segments": [{"offset": 0, "length": 1}]},
        {"archive_id": "seg-obj", "segments": [["not", "an", "object"]]},
    ],
)
def test_invalid_publish_payloads_are_422(env, payload):
    client = env["client"]
    r = client.post("/publish", json=payload)
    assert r.status_code == 422, (payload, r.text)
    assert r.json()["code"] == "invalid_parameter"
    # No id may have produced a document.
    for candidate in ("bad/id", "bad\\id", "no-seg", "bad-off", "bad-len", "bad-type", "no-src", "seg-obj"):
        assert not handover_path_for(env["handover_dir"], candidate).exists()


def test_handover_cannot_reference_another_handover(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    # Only ordinary stripe archives may be referenced.
    r = client.post(
        "/publish",
        json={
            "archive_id": "nested",
            "segments": [{"source_id": HANDOVER_ID, "offset": 0, "length": 10}],
        },
    )
    assert r.status_code == 404
    assert r.json()["code"] == "source_archive_not_found"
    assert not handover_path_for(env["handover_dir"], "nested").exists()


# ---------------------------------------------------------------------------
# Restart persistence + catalogue
# ---------------------------------------------------------------------------


def test_published_handover_survives_restart(env):
    assert _publish_cut(env["client"]).status_code == 200

    # Simulate a process restart: fresh settings-identical app/stores.
    settings2 = Settings(
        data_dir=env["data_dir"],
        spool_dir=env["spool_dir"],
        block_size=env["settings"].block_size,
        handover_dir=env["handover_dir"],
    )
    app2 = create_app(settings2)
    with TestClient(app2) as client2:
        store = HandoverStore(env["handover_dir"])
        assert HANDOVER_ID in store.ids()
        r = client2.get(
            "/read",
            params={"archive_id": HANDOVER_ID, "offset": 0, "length": HANDOVER_TOTAL},
        )
        assert r.status_code == 200, r.text
        assert r.content == _expected_cut(env)

        health = client2.get("/health").json()
        assert HANDOVER_ID in health["archives"]
        assert HANDOVER_ID in health["handovers"]
        assert set(health["cold_archives"]) == {"alpha", "beta", "broken"}

        listing = client2.get("/v1/archives").json()["archives"]
        ids = {a["archive_id"] for a in listing}
        assert {"alpha", "beta", "broken", HANDOVER_ID} <= ids
        ho_summary = next(a for a in listing if a["archive_id"] == HANDOVER_ID)
        assert ho_summary["kind"] == HANDOVER_KIND
        assert ho_summary["original_length"] == HANDOVER_TOTAL
        assert ho_summary["segment_count"] == 3

        doc = client2.get(f"/v1/archives/{HANDOVER_ID}/manifest").json()
        assert doc["kind"] == HANDOVER_KIND
        assert len(doc["segments"]) == 3

        detail = client2.get(f"/v1/handovers/{HANDOVER_ID}").json()["handover"]
        assert detail["segment_bounds"][0] == {
            "segment_index": 0,
            "offset": 0,
            "length": 5000,
            "end": 5000,
        }


def test_handover_spool_is_cleaned_after_response(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    r = client.get(
        "/read", params={"archive_id": HANDOVER_ID, "offset": 10, "length": 1000}
    )
    assert r.status_code == 200
    leftovers = list(env["spool_dir"].glob("read-*.bin"))
    assert leftovers == []


# ---------------------------------------------------------------------------
# Drift / failure semantics in handover coordinates
# ---------------------------------------------------------------------------


def test_changed_source_manifest_reports_first_handover_offset(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200

    # Drift the alpha manifest (geometry unchanged, fingerprint changed).
    manifest_path = env["data_dir"] / "manifests" / "alpha.json"
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    doc["created_at"] = "2099-01-01T00:00:00+00:00"
    manifest_path.write_text(json.dumps(doc) + "\n", encoding="utf-8")

    # Full handover read: seg0 (alpha) starts at comp 0 -> first bad offset 0.
    r = client.get(
        "/read", params={"archive_id": HANDOVER_ID, "offset": 0, "length": HANDOVER_TOTAL}
    )
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "unrecoverable_slice"
    assert body["reason"] == "source_manifest_mismatch"
    assert body["offset"] == 0
    assert body["source_id"] == "alpha"
    assert body["expected_manifest_sha256"] != body["actual_manifest_sha256"]
    assert "application/json" in r.headers["content-type"]

    # A request covering only the beta segment (comp [5000, 9096)) is served
    # fine even though alpha's manifest drifted (per-source gating/order).
    r = client.get(
        "/read",
        params={"archive_id": HANDOVER_ID, "offset": 5_000, "length": S},
    )
    assert r.status_code == 200, r.text
    assert r.content == env["source_b"][2 * S : 3 * S]

    # A request starting inside the duplicated alpha tail segment reports the
    # mapped coordinate of that segment's first requested byte.
    r = client.get(
        "/read",
        params={"archive_id": HANDOVER_ID, "offset": 9_096 + 100, "length": 50},
    )
    assert r.status_code == 409
    assert r.json()["reason"] == "source_manifest_mismatch"
    assert r.json()["offset"] == 9_096 + 100


def test_deleted_source_manifest_reports_missing_reason(env):
    client = env["client"]
    r = client.post(
        "/publish",
        json={
            "archive_id": "del-src",
            "segments": [
                {"source_id": "alpha", "offset": 0, "length": 100},
                {"source_id": "beta", "offset": 0, "length": 100},
            ],
        },
    )
    assert r.status_code == 200, r.text
    (env["data_dir"] / "manifests" / "beta.json").unlink()

    # Request starts in alpha (healthy) then reaches beta at comp 100.
    r = client.get("/read", params={"archive_id": "del-src", "offset": 0, "length": 200})
    assert r.status_code == 409
    body = r.json()
    assert body["reason"] == "source_manifest_missing"
    assert body["offset"] == 100
    assert body["source_id"] == "beta"


def test_unrecoverable_source_slice_maps_to_first_handover_offset(env):
    client = env["client"]
    prefix = 1_000
    # broken source range [fail_offset-2000, fail_offset+1000); the first
    # unrecoverable source byte is fail_offset (stripe2 data1 start).
    source_off = env["fail_offset"] - 2_000
    source_len = 3_000
    r = client.post(
        "/publish",
        json={
            "archive_id": "cut-broken",
            "segments": [
                {"source_id": "alpha", "offset": 0, "length": prefix},
                {"source_id": "broken", "offset": source_off, "length": source_len},
            ],
        },
    )
    assert r.status_code == 200, r.text

    r = client.get(
        "/read",
        params={"archive_id": "cut-broken", "offset": 0, "length": prefix + source_len},
    )
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "unrecoverable_slice"
    # Mapped handover coordinate: prefix + (fail_offset - source_off) = prefix + 2000.
    assert body["offset"] == prefix + 2_000 == 3_000
    assert body["stripe"] == 2
    assert body["slice_role"] == "data1"
    assert body["reason"] == "helper_checksum_failed"
    assert body["source_id"] == "broken"
    assert len(r.content) < 4096  # JSON error, never partial bytes


def test_handover_read_range_out_of_bounds_is_400(env):
    client = env["client"]
    assert _publish_cut(client).status_code == 200
    r = client.get(
        "/read",
        params={"archive_id": HANDOVER_ID, "offset": HANDOVER_TOTAL, "length": 1},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["code"] == "range_out_of_bounds"
    assert body["original_length"] == HANDOVER_TOTAL
    assert body["requested_end"] == HANDOVER_TOTAL + 1


def test_handover_only_touches_hit_source_stripes(env):
    """A healthy range in the damaged 'broken' archive must read fine."""
    client = env["client"]
    # broken stripe 0 is untouched/healthy; read its first 2000 bytes.
    r = client.post(
        "/publish",
        json={
            "archive_id": "healthy-tail",
            "segments": [{"source_id": "broken", "offset": 0, "length": 2_000}],
        },
    )
    assert r.status_code == 200, r.text
    r = client.get(
        "/read", params={"archive_id": "healthy-tail", "offset": 0, "length": 2_000}
    )
    assert r.status_code == 200, r.text
    assert r.content == env["source_a"][0:2_000]


def test_unknown_handover_id_is_404_with_catalogue(env):
    client = env["client"]
    r = client.get("/read", params={"archive_id": "nope-ho", "offset": 0, "length": 10})
    assert r.status_code == 404
    body = r.json()
    assert body["code"] == "archive_not_found"
    assert "alpha" in body["available"]
