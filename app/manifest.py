"""Manifest model, JSON persistence and the archive registry.

The manifest is the trusted catalogue of a local archive.  It records the
original (pre-padding) length and the SHA-256 of every fixed-length slice.
The on-disk layout is convention-based:

    <data_dir>/
        manifests/<archive_id>.json
        archives/<archive_id>/stripe-<nnnnn>-<role>.bin
        source/<archive_id>.bin          # pristine master, used by examples
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .codec import (
    ALL_ROLES,
    LAYOUT_VERSION,
    slice_filename,
    stripe_count_for,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

MANIFEST_DIRNAME = "manifests"
ARCHIVE_DIRNAME = "archives"
SOURCE_DIRNAME = "source"


class ManifestError(Exception):
    """Raised when a manifest is missing fields or internally inconsistent."""


@dataclass(frozen=True)
class SliceInfo:
    stripe: int
    role: str
    length: int
    sha256: str
    filename: str

    @property
    def key(self) -> tuple[int, str]:
        return (self.stripe, self.role)


@dataclass(frozen=True)
class Manifest:
    archive_id: str
    original_length: int
    slice_length: int
    stripe_count: int
    slices: dict[tuple[int, str], SliceInfo]
    layout: str = LAYOUT_VERSION
    version: int = 1
    source_sha256: str | None = None
    created_at: str | None = None
    manifest_path: Path | None = None

    def slice(self, stripe: int, role: str) -> SliceInfo:
        try:
            return self.slices[(stripe, role)]
        except KeyError as exc:
            raise ManifestError(
                f"manifest {self.archive_id!r} has no slice "
                f"stripe={stripe} role={role}"
            ) from exc

    def slice_path(self, data_dir: Path, info: SliceInfo) -> Path:
        return data_dir / ARCHIVE_DIRNAME / self.archive_id / info.filename

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "layout": self.layout,
            "archive_id": self.archive_id,
            "original_length": self.original_length,
            "slice_length": self.slice_length,
            "stripe_count": self.stripe_count,
            "source_sha256": self.source_sha256,
            "created_at": self.created_at,
            "slices": [
                {
                    "stripe": s.stripe,
                    "role": s.role,
                    "length": s.length,
                    "sha256": s.sha256,
                    "file": s.filename,
                }
                for s in sorted(
                    self.slices.values(), key=lambda x: (x.stripe, ALL_ROLES.index(x.role))
                )
            ],
        }

    def summary(self) -> dict[str, Any]:
        return {
            "archive_id": self.archive_id,
            "layout": self.layout,
            "original_length": self.original_length,
            "slice_length": self.slice_length,
            "stripe_count": self.stripe_count,
            "slice_count": len(self.slices),
            "source_sha256": self.source_sha256,
        }


def manifest_path_for(data_dir: Path, archive_id: str) -> Path:
    return data_dir / MANIFEST_DIRNAME / f"{archive_id}.json"


def archive_dir_for(data_dir: Path, archive_id: str) -> Path:
    return data_dir / ARCHIVE_DIRNAME / archive_id


def source_path_for(data_dir: Path, archive_id: str) -> Path:
    return data_dir / SOURCE_DIRNAME / f"{archive_id}.bin"


def build_manifest_dict(
    archive_id: str,
    original_length: int,
    slice_length: int,
    slice_hashes: dict[tuple[int, str], str],
    *,
    source_sha256: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Construct a manifest document with deterministic slice entries."""
    stripe_count = stripe_count_for(original_length, slice_length)
    entries: list[dict[str, Any]] = []
    for stripe in range(stripe_count):
        for role in ALL_ROLES:
            key = (stripe, role)
            digest = slice_hashes.get(key)
            if digest is None:
                raise ManifestError(f"missing hash for {archive_id} stripe={stripe} {role}")
            entries.append(
                {
                    "stripe": stripe,
                    "role": role,
                    "length": slice_length,
                    "sha256": digest,
                    "file": slice_filename(stripe, role),
                }
            )
    return {
        "version": 1,
        "layout": LAYOUT_VERSION,
        "archive_id": archive_id,
        "original_length": original_length,
        "slice_length": slice_length,
        "stripe_count": stripe_count,
        "source_sha256": source_sha256,
        "created_at": created_at,
        "slices": entries,
    }


def write_manifest(data_dir: Path, doc: dict[str, Any]) -> Path:
    path = manifest_path_for(data_dir, doc["archive_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def parse_manifest(doc: dict[str, Any], path: Path | None = None) -> Manifest:
    try:
        archive_id = str(doc["archive_id"])
        original_length = int(doc["original_length"])
        slice_length = int(doc["slice_length"])
        stripe_count = int(doc["stripe_count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ManifestError(f"manifest {path} is missing required numeric fields: {exc}") from exc

    if original_length <= 0 or slice_length <= 0:
        raise ManifestError(f"manifest {path} has non-positive lengths")
    expected_stripes = stripe_count_for(original_length, slice_length)
    if stripe_count != expected_stripes:
        raise ManifestError(
            f"manifest {archive_id}: stripe_count {stripe_count} != expected "
            f"{expected_stripes} for original_length={original_length} "
            f"slice_length={slice_length}"
        )

    raw_slices = doc.get("slices")
    if not isinstance(raw_slices, list) or not raw_slices:
        raise ManifestError(f"manifest {archive_id}: 'slices' must be a non-empty list")

    slices: dict[tuple[int, str], SliceInfo] = {}
    for item in raw_slices:
        try:
            stripe = int(item["stripe"])
            role = str(item["role"])
            length = int(item["length"])
            digest = str(item["sha256"]).lower()
            filename = str(item.get("file") or slice_filename(stripe, role))
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(f"manifest {archive_id}: bad slice entry {item!r}: {exc}") from exc
        if role not in ALL_ROLES:
            raise ManifestError(f"manifest {archive_id}: unknown slice role {role!r}")
        if length != slice_length:
            raise ManifestError(
                f"manifest {archive_id}: slice {stripe}/{role} length {length} "
                f"!= slice_length {slice_length}"
            )
        if not SHA256_RE.match(digest):
            raise ManifestError(f"manifest {archive_id}: bad sha256 for {stripe}/{role}")
        info = SliceInfo(
            stripe=stripe, role=role, length=length, sha256=digest, filename=filename
        )
        if info.key in slices:
            raise ManifestError(f"manifest {archive_id}: duplicate slice {info.key}")
        slices[info.key] = info

    expected_keys = {
        (stripe, role) for stripe in range(stripe_count) for role in ALL_ROLES
    }
    if set(slices) != expected_keys:
        missing = sorted(expected_keys - set(slices))
        extra = sorted(set(slices) - expected_keys)
        raise ManifestError(
            f"manifest {archive_id}: slice set mismatch; missing={missing[:5]} extra={extra[:5]}"
        )

    source_sha256 = doc.get("source_sha256")
    if source_sha256 is not None:
        source_sha256 = str(source_sha256).lower()
        if not SHA256_RE.match(source_sha256):
            raise ManifestError(f"manifest {archive_id}: bad source_sha256")

    return Manifest(
        archive_id=archive_id,
        original_length=original_length,
        slice_length=slice_length,
        stripe_count=stripe_count,
        slices=slices,
        layout=str(doc.get("layout", LAYOUT_VERSION)),
        version=int(doc.get("version", 1)),
        source_sha256=source_sha256,
        created_at=doc.get("created_at"),
        manifest_path=path,
    )


def load_manifest(data_dir: Path, archive_id: str) -> Manifest:
    path = manifest_path_for(data_dir, archive_id)
    if not path.is_file():
        raise FileNotFoundError(f"manifest not found for archive {archive_id!r}: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    manifest = parse_manifest(doc, path=path)
    if manifest.archive_id != archive_id:
        raise ManifestError(
            f"manifest {path} archive_id {manifest.archive_id!r} does not match request {archive_id!r}"
        )
    return manifest


class Registry:
    """In-memory catalogue of all manifests under the data directory."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self._manifests: dict[str, Manifest] = {}
        self.reload()

    def reload(self) -> dict[str, Manifest]:
        self._manifests.clear()
        mdir = self.data_dir / MANIFEST_DIRNAME
        if mdir.is_dir():
            for path in sorted(mdir.glob("*.json")):
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                    manifest = parse_manifest(doc, path=path)
                except (json.JSONDecodeError, OSError, ManifestError) as exc:
                    # A broken manifest must not hide the healthy archives;
                    # the affected id simply is not servable.
                    continue
                self._manifests[manifest.archive_id] = manifest
        return dict(self._manifests)

    def get(self, archive_id: str) -> Manifest | None:
        return self._manifests.get(archive_id)

    def ids(self) -> list[str]:
        return sorted(self._manifests)

    def all(self) -> list[Manifest]:
        return [self._manifests[i] for i in self.ids()]
