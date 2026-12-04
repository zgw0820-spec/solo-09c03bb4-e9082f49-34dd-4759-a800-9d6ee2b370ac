"""Build immutable-style cold archives and the shipped demo dataset.

The seeder is an offline tool/library: it writes the slice files described by
the storage layout and the matching manifest.  Faults can be baked into the
on-disk slices (byte flips, truncation or deletion) while the manifest keeps
the *original* SHA-256 values, which is exactly the damaged-archive situation
the reader must survive or report.
"""

from __future__ import annotations

import hashlib
import random
import struct
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .codec import (
    ALL_ROLES,
    ROLE_DATA0,
    ROLE_DATA1,
    ROLE_PARITY,
    slice_filename,
    stripe_count_for,
    xor_bytes,
)
from .manifest import (
    ARCHIVE_DIRNAME,
    MANIFEST_DIRNAME,
    SOURCE_DIRNAME,
    build_manifest_dict,
    parse_manifest,
    source_path_for,
    write_manifest,
)

# Default demo geometry: 128 KiB slices -> 256 KiB per stripe.
DEFAULT_SLICE_LENGTH = 128 * 1024
DEFAULT_DEMO_LENGTH = 1_000_000
DEFAULT_SEED = 20261204


@dataclass(frozen=True)
class Fault:
    stripe: int
    role: str
    mode: str = "corrupt"  # "corrupt" | "truncate" | "delete"
    offsets: tuple[int, ...] = (0, 1, 4096, 8192)
    flip_mask: int = 0xFF

    def __post_init__(self) -> None:
        if self.role not in ALL_ROLES:
            raise ValueError(f"unknown role {self.role!r}")
        if self.mode not in {"corrupt", "truncate", "delete"}:
            raise ValueError(f"unknown fault mode {self.mode!r}")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pattern_source(length: int, period: int = 256) -> bytes:
    """Deterministic repeating pattern, handy for unit tests."""
    unit = bytes(i % period for i in range(period))
    repeats = (length + period - 1) // period
    return (unit * repeats)[:length]


def make_recording(length: int, seed: int = DEFAULT_SEED) -> bytes:
    """Generate a deterministic, video-like recording with frame markers."""
    rng = random.Random(seed)
    header = b"COLDVIDEO1" + bytes([1])
    header += struct.pack(">Q", length) + struct.pack(">Q", seed & 0xFFFFFFFFFFFFFFFF)
    header = header.ljust(64, b"\x00")

    out = bytearray(header)
    block = 65536
    while len(out) < length:
        block_index = len(out) // block
        take = min(block, length - len(out))
        marker = b"MKRB" + struct.pack(">Q", block_index)  # 12 bytes
        if take <= len(marker):
            out += marker[:take]
            break
        out += marker
        out += rng.randbytes(take - len(marker))
    if len(out) != length:  # pragma: no cover - defensive
        raise RuntimeError(f"recording generation length mismatch {len(out)} != {length}")
    return bytes(out)


def encode_stripe_slices(source: bytes, stripe: int, slice_length: int) -> dict[str, bytes]:
    """Return the three pristine fixed-length slices for one stripe."""
    s = slice_length
    base = stripe * 2 * s
    d0 = source[base : base + s]
    d0 = d0 + b"\x00" * (s - len(d0))
    d1 = source[base + s : base + 2 * s]
    d1 = d1 + b"\x00" * (s - len(d1))
    parity = xor_bytes(d0, d1)
    return {ROLE_DATA0: d0, ROLE_DATA1: d1, ROLE_PARITY: parity}


def apply_fault(blob: bytes, fault: Fault) -> bytes | None:
    """Return the on-disk slice bytes for a fault, or None for deletion."""
    if fault.mode == "delete":
        return None
    damaged = bytearray(blob)
    if fault.mode == "truncate":
        keep = max(0, len(damaged) // 2)
        return bytes(damaged[:keep])
    for offset in fault.offsets:
        if 0 <= offset < len(damaged):
            damaged[offset] ^= fault.flip_mask & 0xFF
    return bytes(damaged)


def build_archive(
    data_dir: Path | str,
    archive_id: str,
    source: bytes,
    slice_length: int = DEFAULT_SLICE_LENGTH,
    faults: tuple[Fault, ...] | list[Fault] = (),
    *,
    created_at: str | None = None,
):
    """Write one archive's slices, pristine source copy and manifest."""
    data_dir = Path(data_dir)
    if not archive_id or "/" in archive_id or archive_id in {".", ".."}:
        raise ValueError(f"invalid archive_id {archive_id!r}")
    if slice_length <= 0:
        raise ValueError("slice_length must be positive")

    arc_dir = data_dir / ARCHIVE_DIRNAME / archive_id
    arc_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / MANIFEST_DIRNAME).mkdir(parents=True, exist_ok=True)
    (data_dir / SOURCE_DIRNAME).mkdir(parents=True, exist_ok=True)

    original_length = len(source)
    stripe_count = stripe_count_for(original_length, slice_length)

    fault_by_key: dict[tuple[int, str], Fault] = {
        (f.stripe, f.role): f for f in faults
    }
    if len(fault_by_key) != len(list(faults)):
        raise ValueError("duplicate fault for the same stripe/role")

    slice_hashes: dict[tuple[int, str], str] = {}
    for stripe in range(stripe_count):
        slices = encode_stripe_slices(source, stripe, slice_length)
        for role, pristine in slices.items():
            key = (stripe, role)
            # Manifest always records the pristine slice hash.
            slice_hashes[key] = sha256_hex(pristine)

            target = arc_dir / slice_filename(stripe, role)
            fault = fault_by_key.get(key)
            if fault is None:
                target.write_bytes(pristine)
                continue

            on_disk = apply_fault(pristine, fault)
            if on_disk is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(on_disk)

    source_path_for(data_dir, archive_id).write_bytes(source)

    doc = build_manifest_dict(
        archive_id=archive_id,
        original_length=original_length,
        slice_length=slice_length,
        slice_hashes=slice_hashes,
        source_sha256=sha256_hex(source),
        created_at=created_at or datetime.now(timezone.utc).isoformat(),
    )
    manifest_path = write_manifest(data_dir, doc)
    return parse_manifest(doc, path=manifest_path)


def seed_demo_dataset(
    data_dir: Path | str,
    *,
    slice_length: int = DEFAULT_SLICE_LENGTH,
    length: int = DEFAULT_DEMO_LENGTH,
) -> dict[str, object]:
    """Create the three scenario archives used by the shipped examples.

    * ``demo``         - fully healthy; direct reads.
    * ``demo-recover`` - stripe 1 ``data0`` has flipped bytes (checksum fail),
                         recoverable from ``data1`` + ``parity``.
    * ``demo-failed``  - stripe 2 ``data1`` and its ``parity`` are both
                         damaged; a read needing that data1 window is
                         unrecoverable and reports offset 655360.
    """
    data_dir = Path(data_dir)
    source = make_recording(length)

    demo = build_archive(data_dir, "demo", source, slice_length)

    recover = build_archive(
        data_dir,
        "demo-recover",
        source,
        slice_length,
        faults=[Fault(stripe=1, role=ROLE_DATA0, mode="corrupt")],
    )

    failed = build_archive(
        data_dir,
        "demo-failed",
        source,
        slice_length,
        faults=[
            Fault(stripe=2, role=ROLE_DATA1, mode="corrupt", offsets=(100, 200, 5000)),
            Fault(stripe=2, role=ROLE_PARITY, mode="corrupt", offsets=(0, 7, 4096)),
        ],
    )

    return {"demo": demo, "demo-recover": recover, "demo-failed": failed, "source": source}
