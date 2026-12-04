#!/usr/bin/env python3
"""Inject faults into an existing archive's slice files (live demos/tests).

The manifest is intentionally left untouched, so the service compares damaged
on-disk bytes against the original SHA-256 values.

Examples
--------
python tools/corrupt_slice.py corrupt --id demo --stripe 0 --role data0 \
    --offsets 100,200
python tools/corrupt_slice.py delete  --id demo --stripe 1 --role parity
python tools/corrupt_slice.py truncate --id demo --stripe 2 --role data1
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.codec import ALL_ROLES, slice_filename  # noqa: E402
from app.manifest import ARCHIVE_DIRNAME, load_manifest  # noqa: E402


def _data_dir() -> Path:
    return Path(os.environ.get("ARCHIVE_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _slice_path(data_dir: Path, archive_id: str, stripe: int, role: str) -> Path:
    return data_dir / ARCHIVE_DIRNAME / archive_id / slice_filename(stripe, role)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=_data_dir())
    parser.add_argument("--id", required=True, help="archive id (档号)")
    parser.add_argument("--stripe", type=int, required=True)
    parser.add_argument("--role", required=True, choices=list(ALL_ROLES))
    sub = parser.add_subparsers(dest="mode", required=True)

    p_corrupt = sub.add_parser("corrupt", help="flip bytes at given offsets")
    p_corrupt.add_argument("--offsets", type=str, default="0,1,4096")
    p_corrupt.add_argument("--flip", type=lambda x: int(x, 0), default=0xFF)

    sub.add_parser("delete", help="remove the slice file entirely")
    sub.add_parser("truncate", help="keep only the first half of the slice")

    args = parser.parse_args(argv)

    manifest = load_manifest(args.data_dir, args.id)
    info = manifest.slice(args.stripe, args.role)
    path = _slice_path(args.data_dir, args.id, args.stripe, args.role)

    if args.mode == "delete":
        path.unlink(missing_ok=True)
        print(f"[delete] {path} (was {info.length} bytes, manifest sha256={info.sha256[:16]}...)")
        return 0

    if not path.is_file():
        print(f"[error] slice file missing: {path}", file=sys.stderr)
        return 2

    blob = bytearray(path.read_bytes())
    if args.mode == "truncate":
        keep = max(0, len(blob) // 2)
        path.write_bytes(bytes(blob[:keep]))
        print(f"[truncate] {path}: {len(blob)} -> {keep} bytes")
        return 0

    offsets = [int(x) for x in args.offsets.split(",") if x != ""]
    changed = []
    for off in offsets:
        if 0 <= off < len(blob):
            blob[off] ^= args.flip & 0xFF
            changed.append(off)
    path.write_bytes(bytes(blob))
    print(f"[corrupt] {path}: flipped offsets {changed} (mask 0x{args.flip:02x})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
