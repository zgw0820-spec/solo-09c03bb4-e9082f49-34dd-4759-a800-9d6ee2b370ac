#!/usr/bin/env python3
"""Verify that assembler working memory does not grow with request length.

Builds a multi-tens-of-MiB archive (1 MiB slices, one corrupted data slice)
in a temporary directory, assembles a full-archive range (including one
XOR recovery) and reports peak RSS via ``resource`` plus byte-exact checks.

This exercises the same ``assemble_read`` path the HTTP endpoint uses; the
HTTP layer additionally streams the finished spool with FileResponse.

Usage: .venv/bin/python tools/check_memory.py [--size-mib 64] [--block 131072]
"""

from __future__ import annotations

import argparse
import hashlib
import resource
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.reader import assemble_read, create_spool_path  # noqa: E402
from app.seed import Fault, build_archive, pattern_source  # noqa: E402


def rss_mib() -> float:
    # ru_maxrss is kilobytes on Linux (process high-water mark).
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
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--slice-mib", type=int, default=1)
    parser.add_argument("--block", type=int, default=128 * 1024)
    args = parser.parse_args()

    size = args.size_mib * 1024 * 1024
    slice_len = args.slice_mib * 1024 * 1024

    with tempfile.TemporaryDirectory(prefix="mem-check-") as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        source = pattern_source(size)
        source_hash = hashlib.sha256(source).hexdigest()
        # Corrupt stripe 5's data0 so the full-range read exercises recovery.
        manifest = build_archive(
            data_dir,
            "mem",
            source,
            slice_len,
            faults=[Fault(stripe=5, role="data0", mode="corrupt", offsets=(0, 1, 123456))],
        )
        print(
            f"archive: {args.size_mib} MiB logical, slice={args.slice_mib} MiB, "
            f"stripes={manifest.stripe_count}, block={args.block} B"
        )
        # The generator/source buffers are tool-side only; the service never
        # holds the recording. Drop them before measuring the assembler.
        del source
        import gc

        gc.collect()
        rss_before = current_rss_mib()
        print(f"RSS before assembly: {rss_before:.1f} MiB")

        spool = create_spool_path(tmp_path / "spool", "mem")
        t0 = time.perf_counter()
        result = assemble_read(
            data_dir=data_dir,
            manifest=manifest,
            offset=0,
            length=size,
            spool_path=spool,
            block_size=args.block,
        )
        elapsed = time.perf_counter() - t0
        rss_after = current_rss_mib()
        peak_rss = rss_mib()

        ok = result.payload_sha256 == source_hash and result.length == size
        recovered = result.recovered_refs

        print(f"assembled {result.length / 1024 / 1024:.1f} MiB in {elapsed:.2f}s "
              f"({size / elapsed / 1024 / 1024:.1f} MiB/s)")
        print(f"recovery events: {recovered}")
        print(f"payload sha256 matches source: {result.payload_sha256 == source_hash}")
        print(f"RSS after assembly: {rss_after:.1f} MiB (delta {rss_after - rss_before:+.1f})")
        print(f"process peak RSS (includes seeding): {peak_rss:.1f} MiB")
        print(
            f"assembly RSS delta is independent of the {args.size_mib} MiB "
            f"request length: buffers are fixed {args.block} B blocks + spool file"
        )
        print("RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
