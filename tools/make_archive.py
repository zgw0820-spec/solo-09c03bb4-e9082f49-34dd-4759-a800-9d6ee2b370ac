#!/usr/bin/env python3
"""Create cold-archive datasets.

Examples
--------
# Build the shipped three-scenario dataset into ./data
python tools/make_archive.py demo

# Build a custom archive from a deterministic synthetic recording
python tools/make_archive.py create --id mycam --length 2000000 \
    --slice-length 131072 \
    --fault 1:data0:corrupt --fault 2:parity:delete

# Build an archive from a pristine source file (the editor's master)
python tools/make_archive.py import --id clip001 --source /path/to/clip.bin \
    --slice-length 65536 --fault 0:data1:truncate
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.codec import ALL_ROLES  # noqa: E402
from app.seed import (  # noqa: E402
    DEFAULT_DEMO_LENGTH,
    DEFAULT_SLICE_LENGTH,
    Fault,
    make_recording,
    build_archive,
    seed_demo_dataset,
)


def _default_data_dir() -> Path:
    import os

    return Path(os.environ.get("ARCHIVE_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _parse_fault(text: str) -> Fault:
    parts = text.split(":")
    if len(parts) < 3:
        raise argparse.ArgumentTypeError(
            f"fault must be STRIPE:ROLE:MODE[:OFFSETS], got {text!r}"
        )
    stripe_s, role, mode = parts[0], parts[1], parts[2]
    if role not in ALL_ROLES:
        raise argparse.ArgumentTypeError(f"role must be one of {ALL_ROLES}, got {role!r}")
    if mode not in {"corrupt", "truncate", "delete"}:
        raise argparse.ArgumentTypeError(f"mode must be corrupt|truncate|delete, got {mode!r}")
    try:
        stripe = int(stripe_s)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"stripe must be an integer, got {stripe_s!r}") from exc
    offsets = (0, 1, 4096, 8192)
    if len(parts) >= 4 and parts[3]:
        try:
            offsets = tuple(int(x) for x in parts[3].split(",") if x != "")
        except ValueError as exc:
            raise argparse.ArgumentTypeError("offsets must be comma-separated integers") from exc
    return Fault(stripe=stripe, role=role, mode=mode, offsets=offsets)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=_default_data_dir(), help="archive data root")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="create demo / demo-recover / demo-failed")
    p_demo.add_argument("--slice-length", type=int, default=DEFAULT_SLICE_LENGTH)
    p_demo.add_argument("--length", type=int, default=DEFAULT_DEMO_LENGTH)

    p_create = sub.add_parser("create", help="create an archive from a synthetic recording")
    p_create.add_argument("--id", required=True)
    p_create.add_argument("--length", type=int, required=True)
    p_create.add_argument("--seed", type=int, default=20261204)
    p_create.add_argument("--slice-length", type=int, default=DEFAULT_SLICE_LENGTH)
    p_create.add_argument("--fault", type=_parse_fault, action="append", default=[])

    p_import = sub.add_parser("import", help="create an archive from a source file")
    p_import.add_argument("--id", required=True)
    p_import.add_argument("--source", type=Path, required=True)
    p_import.add_argument("--slice-length", type=int, default=DEFAULT_SLICE_LENGTH)
    p_import.add_argument("--fault", type=_parse_fault, action="append", default=[])

    args = parser.parse_args(argv)

    if args.command == "demo":
        result = seed_demo_dataset(
            args.data_dir, slice_length=args.slice_length, length=args.length
        )
        for archive_id, manifest in result.items():
            if archive_id == "source":
                continue
            print(
                f"[demo] {archive_id}: original_length={manifest.original_length} "
                f"slice_length={manifest.slice_length} stripes={manifest.stripe_count} "
                f"slices={len(manifest.slices)} -> {args.data_dir}"
            )
        print(f"[demo] pristine source ({len(result['source'])} bytes) written under {args.data_dir / 'source'}")
        return 0

    if args.command == "create":
        source = make_recording(args.length, seed=args.seed)
        manifest = build_archive(
            args.data_dir, args.id, source, args.slice_length, faults=tuple(args.fault)
        )
    else:  # import
        source = args.source.read_bytes()
        manifest = build_archive(
            args.data_dir, args.id, source, args.slice_length, faults=tuple(args.fault)
        )

    print(
        f"[ok] archive {manifest.archive_id}: original_length={manifest.original_length} "
        f"stripes={manifest.stripe_count} slices={len(manifest.slices)} "
        f"faults={len(args.fault)} -> {args.data_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
