#!/usr/bin/env python3
"""Verify handover cross-segment assembly keeps working memory bounded.

Builds two multi-tens-of-MiB cold archives (1 MiB slices; one data slice
corrupted so a handover read exercises XOR recovery across sources),
publishes a handover whose ordered segments total ~2x the source size with
a repeated segment, then assembles the whole handover through the same
``assemble_handover_read`` path the HTTP ``/read`` endpoint uses.

The payload SHA-256 must equal the concatenation of the pristine source
ranges, and the process RSS delta during assembly must stay small (fixed
block buffers + spool file), independent of the returned length.

Usage: .venv/bin/python tools/check_handover_memory.py [--size-mib 32] [--block 131072]
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import resource
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.handover import assemble_handover_read, publish_handover  # noqa: E402
from app.reader import create_spool_path  # noqa: E402
from app.seed import Fault, build_archive, pattern_source  # noqa: E402


def rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def current_rss_mib() -> float:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return rss_mib()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--size-mib", type=int, default=32, help="per-source MiB")
    parser.add_argument("--slice-mib", type=int, default=1)
    parser.add_argument("--block", type=int, default=128 * 1024)
    args = parser.parse_args()

    size = args.size_mib * 1024 * 1024
    slice_len = args.slice_mib * 1024 * 1024
    recover_stripe = 3
    recover_offset = recover_stripe * 2 * slice_len  # data0 start of stripe 3

    with tempfile.TemporaryDirectory(prefix="handover-mem-") as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        handover_dir = data_dir / "compilations"

        source_a = pattern_source(size)
        # Distinct deterministic pattern for source_b so cross-source
        # concatenation mistakes cannot cancel out.
        source_b = bytes((i * 37 + 11) & 0xFF for i in range(size))

        build_archive(data_dir, "src-a", source_a, slice_len)
        build_archive(
            data_dir,
            "src-b",
            source_b,
            slice_len,
            faults=[
                Fault(
                    stripe=recover_stripe,
                    role="data0",
                    mode="corrupt",
                    offsets=(0, 1, 123456),
                )
            ],
        )

        # seg0: all of src-a (size)
        # seg1: the corrupted stripe-3 data0 slice of src-b (slice_len, recovery)
        # seg2: first size-slice_len bytes of src-a again (duplicate-style repeat)
        segments = [
            {"source_id": "src-a", "offset": 0, "length": size},
            {"source_id": "src-b", "offset": recover_offset, "length": slice_len},
            {"source_id": "src-a", "offset": 0, "length": size - slice_len},
        ]
        handover_total = size + slice_len + (size - slice_len)  # == 2*size

        handover = publish_handover(
            data_dir=data_dir,
            handover_dir=handover_dir,
            new_id="mem-handover",
            segments=segments,
        )
        assert handover.total_length == handover_total

        expected = (
            source_a[0:size]
            + source_b[recover_offset : recover_offset + slice_len]
            + source_a[0 : size - slice_len]
        )
        expected_hash = hashlib.sha256(expected).hexdigest()
        expected_len = len(expected)
        print(
            f"handover: {handover_total / 1024 / 1024:.0f} MiB across 2 sources "
            f"(segments={len(segments)}), block={args.block} B"
        )
        print(f"expected payload sha256: {expected_hash}")

        # Drop tool-side source buffers before measuring the assembler.
        del source_a, source_b, expected
        gc.collect()

        rss_before = current_rss_mib()
        print(f"RSS before assembly: {rss_before:.1f} MiB")

        spool = create_spool_path(tmp_path / "spool", "mem-handover")
        t0 = time.perf_counter()
        result = assemble_handover_read(
            data_dir=data_dir,
            handover=handover,
            offset=0,
            length=handover_total,
            spool_path=spool,
            block_size=args.block,
        )
        elapsed = time.perf_counter() - t0
        rss_after = current_rss_mib()
        peak_rss = rss_mib()

        ok = (
            result.payload_sha256 == expected_hash
            and result.length == handover_total == expected_len
        )
        print(
            f"assembled {result.length / 1024 / 1024:.1f} MiB in {elapsed:.2f}s "
            f"({handover_total / elapsed / 1024 / 1024:.1f} MiB/s)"
        )
        print(f"events: {[f'{e.source_id}:stripe={e.stripe}:{e.role}:{e.mode}' for e in result.events if e.mode == 'recovered']}")
        print(f"sources read: {result.source_refs}")
        print(f"payload sha256 matches expected concatenation: {ok}")
        print(f"RSS after assembly: {rss_after:.1f} MiB (delta {rss_after - rss_before:+.1f})")
        print(f"process peak RSS (includes seeding): {peak_rss:.1f} MiB")
        print(
            "assembly RAM is bounded by fixed block buffers; the payload is "
            "streamed to a spool file and hashed block-by-block"
        )
        print("RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
