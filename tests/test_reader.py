from __future__ import annotations

import hashlib

import pytest

from app.codec import ROLE_DATA0, ROLE_DATA1, ROLE_PARITY, plan_read
from app.manifest import load_manifest
from app.reader import UnrecoverableSlice, assemble_read, create_spool_path
from app.seed import Fault, build_archive, pattern_source

S = 4096
BLOCK = 512  # small blocks in tests to exercise chunk boundaries


def _seed(tmp_path, archive_id="arc", length=60_000, faults=()):
    data_dir = tmp_path / "data"
    source = pattern_source(length)
    manifest = build_archive(
        data_dir, archive_id, source, S, faults=tuple(faults), created_at="test"
    )
    return data_dir, manifest, source


def _read(tmp_path, data_dir, manifest, offset, length, block=BLOCK):
    spool = create_spool_path(tmp_path / "spool", manifest.archive_id)
    result = assemble_read(
        data_dir=data_dir,
        manifest=manifest,
        offset=offset,
        length=length,
        spool_path=spool,
        block_size=block,
    )
    return result


def _spool_bytes(result) -> bytes:
    return result.spool_path.read_bytes()


def test_direct_ranges_match_source_and_hash(tmp_path):
    data_dir, manifest, source = _seed(tmp_path)
    for offset, length in [
        (0, 1),
        (0, S),
        (100, 4096),          # crosses a slice boundary? 100+4096=4196 > S
        (S - 7, 200),         # crosses data0/data1
        (12_000, 3_333),
        (len(source) - 100, 100),  # exact tail
    ]:
        result = _read(tmp_path, data_dir, manifest, offset, length)
        body = _spool_bytes(result)
        assert body == source[offset : offset + length]
        assert hashlib.sha256(body).hexdigest() == result.payload_sha256
        assert len(result.events) == len(plan_read(offset, length, len(source), S).windows)
        assert all(e.mode == "direct" for e in result.events)
        assert result.recovered_refs == []
        result.spool_path.unlink()


def test_corrupt_data_slice_is_recovered_with_three_way_check(tmp_path):
    # stripe 1 data0 spans logical [2S, 3S) = [8192, 12288)
    data_dir, manifest, source = _seed(
        tmp_path,
        faults=[Fault(stripe=1, role=ROLE_DATA0, mode="corrupt", offsets=(0, 10, 4095))],
    )
    offset, length = 2 * S, S
    result = _read(tmp_path, data_dir, manifest, offset, length)
    assert _spool_bytes(result) == source[offset : offset + length]
    assert result.recovered_refs == ["stripe=1:data0"]
    event = [e for e in result.events if e.role == ROLE_DATA0 and e.stripe == 1][0]
    assert event.mode == "recovered"
    assert event.cause == "checksum_or_length_failed"
    # The helper slices were verified and the reconstruction matched the
    # manifest hash; the payload hash is over the exact requested bytes.
    assert result.payload_sha256 == hashlib.sha256(source[offset : offset + length]).hexdigest()


def test_deleted_data_slice_is_recovered(tmp_path):
    # stripe 0 data1 spans [S, 2S); delete the file outright.
    data_dir, manifest, source = _seed(
        tmp_path, faults=[Fault(stripe=0, role=ROLE_DATA1, mode="delete")]
    )
    result = _read(tmp_path, data_dir, manifest, S, S)
    assert _spool_bytes(result) == source[S : 2 * S]
    assert result.recovered_refs == ["stripe=0:data1"]


def test_truncated_data_slice_is_recovered(tmp_path):
    data_dir, manifest, source = _seed(
        tmp_path, faults=[Fault(stripe=2, role=ROLE_DATA0, mode="truncate")]
    )
    offset = 4 * S  # stripe 2 data0 start (stripe k base = k*2S)
    result = _read(tmp_path, data_dir, manifest, offset, S)
    assert _spool_bytes(result) == source[offset : offset + S]
    assert result.recovered_refs == ["stripe=2:data0"]


def test_unrecoverable_reports_first_offset_and_raises(tmp_path):
    # stripe 2: damage data1 AND its parity. Request starts inside stripe2's
    # data0 window, so the first bad requested byte is data1's start = 5S.
    data_dir, manifest, source = _seed(
        tmp_path,
        length=80_000,
        faults=[
            Fault(stripe=2, role=ROLE_DATA1, mode="corrupt"),
            Fault(stripe=2, role=ROLE_PARITY, mode="corrupt"),
        ],
    )
    offset, length = 18_000, 4_000  # [18000,22000) -> data0 tail then data1 head
    with pytest.raises(UnrecoverableSlice) as ei:
        _read(tmp_path, data_dir, manifest, offset, length)
    err = ei.value
    assert err.offset == 5 * S == 20_480
    assert err.stripe == 2
    assert err.role == ROLE_DATA1
    assert err.reason == "helper_checksum_failed"
    assert err.extra["helper_role"] == ROLE_PARITY


def test_missing_helper_makes_recovery_fail(tmp_path):
    # Needed data0 of stripe 0 is missing; helper parity is also missing.
    data_dir, manifest, _source = _seed(
        tmp_path,
        faults=[
            Fault(stripe=0, role=ROLE_DATA0, mode="delete"),
            Fault(stripe=0, role=ROLE_PARITY, mode="delete"),
        ],
    )
    with pytest.raises(UnrecoverableSlice) as ei:
        _read(tmp_path, data_dir, manifest, 0, S)
    assert ei.value.offset == 0
    assert ei.value.reason == "helper_slice_missing"
    assert ei.value.extra["helper_role"] == ROLE_PARITY


def test_corrupt_parity_does_not_block_direct_data_reads(tmp_path):
    data_dir, manifest, source = _seed(
        tmp_path, faults=[Fault(stripe=3, role=ROLE_PARITY, mode="corrupt")]
    )
    # Read both data slices of stripe 3: parity must never be opened.
    offset, length = 6 * S, 2 * S  # stripe 3 base = 3*2S = 6S
    result = _read(tmp_path, data_dir, manifest, offset, length)
    assert _spool_bytes(result) == source[offset : offset + length]
    assert result.recovered_refs == []
    assert {e.role for e in result.events} == {ROLE_DATA0, ROLE_DATA1}


def test_damaged_non_involved_stripe_is_never_read(tmp_path):
    # stripe 4 is made unrecoverable; the request stays in stripe 0. The
    # assembler must succeed because it plans only involved stripes.
    data_dir, manifest, source = _seed(
        tmp_path,
        length=120_000,
        faults=[
            Fault(stripe=4, role=ROLE_DATA0, mode="corrupt"),
            Fault(stripe=4, role=ROLE_PARITY, mode="delete"),
        ],
    )
    result = _read(tmp_path, data_dir, manifest, 10, 8_000)  # [10, 8010) < SPAN
    assert _spool_bytes(result) == source[10 : 10 + 8_000]
    assert result.stripes_read == (0,)


def test_manifest_registry_sees_built_archive(tmp_path):
    data_dir, manifest, _ = _seed(tmp_path)
    loaded = load_manifest(data_dir, "arc")
    assert loaded.original_length == manifest.original_length
    assert len(loaded.slices) == manifest.stripe_count * 3


def test_block_size_smaller_than_window_still_correct(tmp_path):
    # Deliberately tiny blocks vs. slices to stress multi-chunk XOR/hash.
    data_dir, manifest, source = _seed(
        tmp_path,
        faults=[Fault(stripe=0, role=ROLE_DATA0, mode="corrupt", offsets=(5, 9, 100))],
    )
    result = _read(tmp_path, data_dir, manifest, 0, S, block=37)
    assert _spool_bytes(result) == source[0:S]
    assert result.recovered_refs == ["stripe=0:data0"]
