from __future__ import annotations

import pytest

from app.codec import (
    ROLE_DATA0,
    ROLE_DATA1,
    ROLE_PARITY,
    RangeError,
    plan_read,
    stripe_count_for,
    validate_range,
    xor_bytes,
)

S = 4096
SPAN = 2 * S


def test_stripe_count_and_xor_identity():
    assert stripe_count_for(1, S) == 1
    assert stripe_count_for(S, S) == 1
    assert stripe_count_for(2 * S, S) == 1
    assert stripe_count_for(2 * S + 1, S) == 2
    a = bytes(range(256)) * 16
    b = bytes((i * 37 + 5) & 0xFF for i in range(len(a)))
    assert xor_bytes(xor_bytes(a, b), b) == a
    with pytest.raises(ValueError):
        xor_bytes(b"a", b"ab")


@pytest.mark.parametrize(
    "offset,length",
    [
        (0, 1),
        (0, S),
        (0, 2 * S),
        (1, S + 1),
        (S - 1, 2),            # crosses data0/data1 boundary
        (S, S),                # exactly data1 of stripe 0
        (2 * S - 1, 2),        # crosses stripe boundary
        (3 * S + 10, S - 20),  # inside stripe 1 data1
    ],
)
def test_plan_windows_tile_request(offset, length):
    orig = 10 * SPAN  # plenty of stripes
    plan = plan_read(offset, length, orig, S)
    assert plan.total_bytes == length
    # Windows are contiguous and ordered; reconstruct coordinates.
    cursor = offset
    for w in plan.windows:
        assert w.logical_start == cursor
        assert w.logical_end > w.logical_start
        assert w.length == w.slice_end - w.slice_start
        # Slice offsets stay inside the fixed slice.
        assert 0 <= w.slice_start < w.slice_end <= S
        cursor = w.logical_end
    assert cursor == offset + length
    assert plan.stripes == tuple(sorted(set(plan.stripes)))


def test_plan_only_touches_involved_stripes():
    orig = 8 * SPAN
    plan = plan_read(SPAN + 10, 100, orig, S)  # stripe 1 only
    assert plan.stripes == (1,)
    assert all(w.stripe == 1 for w in plan.windows)

    plan = plan_read(0, SPAN + 1, orig, S)  # stripes 0 and 1
    assert plan.stripes == (0, 1)


def test_plan_final_stripe_zero_padding_excluded():
    # Original ends inside data1 of stripe 2: base=4S, data1 starts at 5S,
    # orig = 5S + 100. The request can reach orig but never the padding.
    orig = 5 * S + 100
    plan = plan_read(orig - 50, 50, orig, S)
    assert len(plan.windows) == 1
    w = plan.windows[0]
    assert w.stripe == 2
    assert w.role == ROLE_DATA1
    assert w.logical_end == orig
    assert w.slice_end == 100  # only the 100 real data1 bytes exist


def test_plan_final_stripe_ending_inside_data0():
    orig = 2 * SPAN + S // 2  # stripe 2, halfway through data0
    plan = plan_read(orig - 10, 10, orig, S)
    assert plan.windows[0].role == ROLE_DATA0
    assert plan.windows[0].slice_end == S // 2
    # No data1 window exists for the tail.
    assert all(w.role != ROLE_DATA1 for w in plan.windows)


@pytest.mark.parametrize("offset,length", [(-1, 10), (0, 0), (0, -5), (10, 100)])
def test_validate_range_rejects_bad(monkeypatch, offset, length):
    orig = 50
    if offset < 0 or length <= 0:
        with pytest.raises(RangeError):
            validate_range(offset, length, orig)
    else:
        with pytest.raises(RangeError) as ei:
            validate_range(offset, length, orig)
        assert ei.value.requested_end == offset + length
