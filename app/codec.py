"""Stripe geometry, request planning and bounded XOR primitives.

Storage layout (one archive = one manifest + one directory of slice files)::

    logical original byte stream (length = original_length)
      |<----------- stripe 0 ----------->|<----------- stripe 1 ----------->|
      |<-- data0 S -->|<-- data1 S ------>|<-- data0 S -->|<-- data1 S ------>|

Each stripe stores three fixed-length slices of exactly ``slice_length`` (S)
bytes:

* ``data0``  - logical bytes ``[k*2S, k*2S + S)`` of the original
* ``data1``  - logical bytes ``[k*2S + S, k*2S + 2S)`` of the original
* ``parity`` - ``data0 XOR data1`` over all S bytes

The final stripe may contain fewer than 2S real logical bytes; the tail of
its data slices is zero padding so every slice stays exactly S bytes.  The
padding is part of the checksummed slices but is never reachable through a
validated read because every request is constrained to ``original_length``.
"""

from __future__ import annotations

from dataclasses import dataclass

ROLE_DATA0 = "data0"
ROLE_DATA1 = "data1"
ROLE_PARITY = "parity"

#: Data slice roles in logical order.
DATA_ROLES: tuple[str, str] = (ROLE_DATA0, ROLE_DATA1)
#: All three slice roles stored per stripe.
ALL_ROLES: tuple[str, str, str] = (ROLE_DATA0, ROLE_DATA1, ROLE_PARITY)

#: For a failed data role, the two same-stripe slices used to reconstruct it.
RECOVERY_HELPERS: dict[str, tuple[str, str]] = {
    ROLE_DATA0: (ROLE_DATA1, ROLE_PARITY),
    ROLE_DATA1: (ROLE_DATA0, ROLE_PARITY),
}

LAYOUT_VERSION = "stripe-2d1p-v1"


class RangeError(ValueError):
    """A byte range is outside the archive's original length."""

    def __init__(self, offset: int, length: int, original_length: int):
        self.offset = offset
        self.length = length
        self.original_length = original_length
        self.requested_end = offset + length
        super().__init__(
            f"range [{offset}, {offset + length}) is outside original length "
            f"{original_length} (requested end {offset + length})"
        )


def validate_range(offset: int, length: int, original_length: int) -> None:
    """Validate the API range contract.

    The FastAPI query layer already rejects non-integers, negative offsets and
    non-positive lengths; this enforces the archive-length boundary.
    """
    if offset < 0:
        raise RangeError(offset, length, original_length)
    if length <= 0:
        raise RangeError(offset, length, original_length)
    if offset + length > original_length:
        raise RangeError(offset, length, original_length)


def stripe_count_for(original_length: int, slice_length: int) -> int:
    """Number of stripes needed to cover ``original_length`` logical bytes."""
    stripe_span = 2 * slice_length
    return (original_length + stripe_span - 1) // stripe_span


@dataclass(frozen=True)
class SliceWindow:
    """A contiguous piece of the request served by one slice.

    ``logical_start``/``logical_end`` are coordinates in the original archive
    byte stream.  ``slice_start``/``slice_end`` are offsets inside the
    fixed-length slice file.  Both spans have the same length.
    """

    stripe: int
    role: str
    logical_start: int
    logical_end: int
    slice_start: int
    slice_end: int

    @property
    def length(self) -> int:
        return self.logical_end - self.logical_start

    @property
    def first_unrecoverable_offset(self) -> int:
        """First logical request byte this window is responsible for."""
        return self.logical_start


@dataclass(frozen=True)
class ReadPlan:
    offset: int
    length: int
    original_length: int
    slice_length: int
    windows: tuple[SliceWindow, ...]

    @property
    def stripes(self) -> tuple[int, ...]:
        seen: list[int] = []
        for w in self.windows:
            if not seen or seen[-1] != w.stripe:
                # Windows are produced in ascending stripe order; dedupe.
                if w.stripe not in seen:
                    seen.append(w.stripe)
        return tuple(seen)

    @property
    def total_bytes(self) -> int:
        return sum(w.length for w in self.windows)


def plan_read(
    offset: int, length: int, original_length: int, slice_length: int
) -> ReadPlan:
    """Plan exactly the slice windows touched by a request.

    Only stripes intersecting ``[offset, offset + length)`` are returned, and
    within a stripe only the data slices that actually overlap the request.
    Windows are emitted in strict logical order, so concatenating their
    payloads reproduces the requested byte range byte-for-byte.
    """
    validate_range(offset, length, original_length)
    s = slice_length
    stripe_span = 2 * s
    end = offset + length

    first_stripe = offset // stripe_span
    last_stripe = (end - 1) // stripe_span

    windows: list[SliceWindow] = []
    for stripe in range(first_stripe, last_stripe + 1):
        stripe_base = stripe * stripe_span
        stripe_valid_end = min(stripe_base + stripe_span, original_length)

        # Intersect the request with this stripe's valid logical region.
        req_lo = max(offset, stripe_base)
        req_hi = min(end, stripe_valid_end)
        if req_lo >= req_hi:
            continue

        # data0 occupies [stripe_base, stripe_base + S)
        d0_lo = stripe_base
        d0_hi = min(stripe_base + s, original_length)
        lo = max(req_lo, d0_lo)
        hi = min(req_hi, d0_hi)
        if lo < hi:
            windows.append(
                SliceWindow(
                    stripe=stripe,
                    role=ROLE_DATA0,
                    logical_start=lo,
                    logical_end=hi,
                    slice_start=lo - stripe_base,
                    slice_end=hi - stripe_base,
                )
            )

        # data1 occupies [stripe_base + S, stripe_base + 2S)
        d1_lo = stripe_base + s
        d1_hi = min(stripe_base + 2 * s, original_length)
        lo = max(req_lo, d1_lo)
        hi = min(req_hi, d1_hi)
        if lo < hi:
            windows.append(
                SliceWindow(
                    stripe=stripe,
                    role=ROLE_DATA1,
                    logical_start=lo,
                    logical_end=hi,
                    slice_start=lo - d1_lo,
                    slice_end=hi - d1_lo,
                )
            )

    plan = ReadPlan(
        offset=offset,
        length=length,
        original_length=original_length,
        slice_length=s,
        windows=tuple(windows),
    )
    if plan.total_bytes != length:
        # Defensive invariant: the windows must tile the request exactly.
        raise RuntimeError(
            f"planning invariant failed: windows cover {plan.total_bytes} "
            f"bytes but request length is {length}"
        )
    return plan


def xor_bytes(a: bytes, b: bytes) -> bytes:
    """Byte-wise XOR of two equal-length buffers.

    The XOR is performed by a single big-integer operation so the inner loop
    runs in C while the allocations stay bounded by the block size.
    """
    if len(a) != len(b):
        raise ValueError(f"xor length mismatch: {len(a)} != {len(b)}")
    if not a:
        return b""
    return (
        int.from_bytes(a, "little") ^ int.from_bytes(b, "little")
    ).to_bytes(len(a), "little")


def slice_filename(stripe: int, role: str) -> str:
    return f"stripe-{stripe:05d}-{role}.bin"
