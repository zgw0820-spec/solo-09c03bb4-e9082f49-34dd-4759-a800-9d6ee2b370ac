"""Verified, bounded-memory assembly of a byte-range read.

The assembler walks only the planned windows (one per touched data slice) in
logical order and writes the exact requested bytes to a private spool file.
RAM stays bounded by ``block_size`` regardless of request length: slices are
streamed through fixed-size buffers and XOR/hashing happen block by block.

Every byte that reaches the spool is backed by a SHA-256-verified slice:

* direct path  - the needed data slice is streamed in full and its manifest
                  hash must match; the requested window is copied en route.
* recovery path - when the needed data slice is missing or its hash fails,
                  it is rebuilt block-by-block as ``helper1 XOR helper2`` from
                  the other two slices of the same stripe.  Both helpers are
                  fully hashed and the reconstruction is fully hashed; the
                  result is accepted only when all three hashes match the
                  manifest.

If any window cannot be made good the whole spool is discarded and
:class:`UnrecoverableSlice` reports the first logical offset that could not be
recovered.  The API never returns a partial recording.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .codec import RECOVERY_HELPERS, SliceWindow, xor_bytes
from .manifest import (
    Manifest,
    ManifestError,
    SliceInfo,
    manifest_path_for,
    parse_manifest,
)

DIRECT_OK = "ok"
DIRECT_MISSING = "missing"
DIRECT_BAD = "checksum_or_length_failed"


class UnrecoverableSlice(Exception):
    """Raised when the request cannot be fully assembled.

    ``offset`` is the first logical archive byte inside the request that could
    not be provided.
    """

    def __init__(
        self,
        *,
        archive_id: str,
        offset: int,
        stripe: int,
        role: str,
        reason: str,
        message: str,
        extra: dict[str, object] | None = None,
    ):
        self.archive_id = archive_id
        self.offset = offset
        self.stripe = stripe
        self.role = role
        self.reason = reason
        self.extra = extra or {}
        super().__init__(message)


@dataclass(frozen=True)
class RecoveryEvent:
    stripe: int
    role: str
    mode: str  # "direct" | "recovered"
    cause: str = ""  # for recovered slices: why the direct path failed
    #: For handover reads, the id of the source cold archive this event
    #: belongs to.  ``None`` for ordinary single-archive reads.
    source_id: str | None = None


@dataclass
class AssemblyResult:
    spool_path: Path
    offset: int
    length: int
    payload_sha256: str
    stripes_read: tuple[int, ...]
    events: list[RecoveryEvent] = field(default_factory=list)
    #: Catalogue kind of the served archive (``stripe-2d1p-v1`` or the
    #: handover publication kind).
    kind: str = "stripe-2d1p-v1"
    #: Source-qualified stripe refs for handover reads, e.g.
    #: ``("demo#1", "demo-recover#1")``; empty for ordinary reads.
    stripe_refs: tuple[str, ...] = ()
    #: Distinct source cold archives touched by a handover read, in order.
    source_refs: tuple[str, ...] = ()
    #: Handover segment indexes hit by the request, in order.
    segment_indexes: tuple[int, ...] = ()

    @property
    def direct_refs(self) -> list[str]:
        return [_qualified_ref(e) for e in self.events if e.mode == "direct"]

    @property
    def recovered_refs(self) -> list[str]:
        return [_qualified_ref(e) for e in self.events if e.mode == "recovered"]


def _qualified_ref(e: RecoveryEvent) -> str:
    base = f"stripe={e.stripe}:{e.role}"
    return f"{e.source_id}:{base}" if e.source_id else base


@dataclass(frozen=True)
class WindowTask:
    """One slice window to verify/stream, backed by its own manifest.

    ``manifest`` is the source archive's manifest (a handover read may mix
    several source manifests).  When ``manifest`` is ``None`` a
    ``manifest_loader`` is invoked at execution time, after the ordered
    :class:`ManifestGate` for that source has proved the on-disk manifest is
    still the published one.  ``report_offset`` overrides the failure
    coordinate with the outer (handover) byte offset; when ``None`` the
    window's own logical start is used (ordinary reads).
    """

    window: SliceWindow
    archive_id: str
    manifest: Manifest | None = None
    manifest_loader: Any = None
    report_offset: int | None = None
    source_id: str | None = None


@dataclass(frozen=True)
class ManifestGate:
    """Ordered pre-flight check that a source manifest still matches the
    snapshot recorded when a handover was published.

    The gate emits no bytes; when the on-disk source manifest is missing or
    its fingerprint differs it raises :class:`UnrecoverableSlice` at
    ``report_offset`` (the first handover byte covered by that source hit).
    """

    archive_id: str
    source_id: str
    report_offset: int
    data_dir: Path
    expected_manifest_sha256: str


AssemblyStep = WindowTask | ManifestGate


def create_spool_path(spool_dir: Path, archive_id: str) -> Path:
    """Allocate a unique private spool path (file is created, then closed)."""
    spool_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f"read-{archive_id}-", suffix=".bin", dir=str(spool_dir)
    )
    os.close(fd)
    return Path(name)


def unlink_quiet(path: Path | str | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_spool(spool_dir: Path) -> int:
    """Remove leftover request spool files (best effort, returns count)."""
    spool_dir = Path(spool_dir)
    if not spool_dir.is_dir():
        return 0
    removed = 0
    for child in spool_dir.glob("read-*.bin"):
        try:
            child.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _write_window_overlap(
    out, window: SliceWindow, chunk: bytes, chunk_start: int
) -> None:
    """Write the part of ``chunk`` (a slice-coordinate block) inside window."""
    chunk_end = chunk_start + len(chunk)
    lo = max(chunk_start, window.slice_start)
    hi = min(chunk_end, window.slice_end)
    if lo < hi:
        out.write(chunk[lo - chunk_start : hi - chunk_start])


def _hash_file(path: Path, block_size: int) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(block_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _direct_try(
    path: Path,
    info: SliceInfo,
    window: SliceWindow,
    out,
    block_size: int,
) -> str:
    """Verify one needed data slice and stream its window into ``out``.

    Returns :data:`DIRECT_OK`, :data:`DIRECT_MISSING` or :data:`DIRECT_BAD`.
    On a non-OK result ``out`` may contain speculative bytes for this window;
    the caller seeks back to the window start before retrying via recovery.
    """
    if not path.is_file():
        return DIRECT_MISSING

    digest = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(block_size)
                if not chunk:
                    break
                digest.update(chunk)
                _write_window_overlap(out, window, chunk, total)
                total += len(chunk)
    except OSError:
        return DIRECT_BAD

    if total != info.length or digest.hexdigest() != info.sha256:
        return DIRECT_BAD
    return DIRECT_OK


@dataclass
class _RecoveryOutcome:
    ok: bool
    reason: str = ""
    extra: dict[str, object] = field(default_factory=dict)


def _recover(
    manifest: Manifest,
    data_dir: Path,
    window: SliceWindow,
    out,
    block_size: int,
) -> _RecoveryOutcome:
    """Rebuild ``window``'s slice from the other two same-stripe slices.

    Streams the XOR reconstruction into ``out``'s window position while
    hashing both helpers and the reconstruction.  All three hashes must pass.
    """
    needed_info = manifest.slice(window.stripe, window.role)
    helper_roles = RECOVERY_HELPERS[window.role]
    h1_role, h2_role = helper_roles
    info1 = manifest.slice(window.stripe, h1_role)
    info2 = manifest.slice(window.stripe, h2_role)
    path1 = manifest.slice_path(data_dir, info1)
    path2 = manifest.slice_path(data_dir, info2)

    for role, info, path in (
        (h1_role, info1, path1),
        (h2_role, info2, path2),
    ):
        if not path.is_file():
            return _RecoveryOutcome(
                False,
                reason="helper_slice_missing",
                extra={"helper_role": role, "helper_path": str(path)},
            )
        try:
            actual_size = path.stat().st_size
        except OSError as exc:
            return _RecoveryOutcome(
                False, reason="helper_stat_failed", extra={"helper_role": role, "error": str(exc)}
            )
        if actual_size != info.length:
            return _RecoveryOutcome(
                False,
                reason="helper_length_invalid",
                extra={"helper_role": role, "expected": info.length, "actual": actual_size},
            )

    hash1 = hashlib.sha256()
    hash2 = hashlib.sha256()
    hash_recon = hashlib.sha256()
    total = 0
    try:
        with open(path1, "rb") as f1, open(path2, "rb") as f2:
            while total < needed_info.length:
                want = min(block_size, needed_info.length - total)
                b1 = f1.read(want)
                b2 = f2.read(want)
                if len(b1) != want or len(b2) != want:
                    return _RecoveryOutcome(
                        False,
                        reason="helper_truncated_read",
                        extra={"helper_role": h1_role if len(b1) != want else h2_role},
                    )
                hash1.update(b1)
                hash2.update(b2)
                rebuilt = xor_bytes(b1, b2)
                hash_recon.update(rebuilt)
                _write_window_overlap(out, window, rebuilt, total)
                total += len(rebuilt)
    except OSError as exc:
        return _RecoveryOutcome(False, reason="recovery_read_error", extra={"error": str(exc)})

    # Gate 1 & 2: the two source slices must be exactly the manifest slices.
    if hash1.hexdigest() != info1.sha256:
        return _RecoveryOutcome(
            False,
            reason="helper_checksum_failed",
            extra={"helper_role": h1_role, "expected": info1.sha256, "actual": hash1.hexdigest()},
        )
    if hash2.hexdigest() != info2.sha256:
        return _RecoveryOutcome(
            False,
            reason="helper_checksum_failed",
            extra={"helper_role": h2_role, "expected": info2.sha256, "actual": hash2.hexdigest()},
        )
    # Gate 3: the reconstructed slice must be the original data slice.
    if hash_recon.hexdigest() != needed_info.sha256:
        return _RecoveryOutcome(
            False,
            reason="reconstructed_checksum_failed",
            extra={
                "needed_role": window.role,
                "expected": needed_info.sha256,
                "actual": hash_recon.hexdigest(),
            },
        )
    return _RecoveryOutcome(True)


def _run_manifest_gate(gate: ManifestGate) -> Manifest:
    """Verify a hit source manifest still matches the publish snapshot.

    Raises :class:`UnrecoverableSlice` at the gate's outer coordinate when
    the manifest is missing, unreadable, unparseable or fingerprint-drifted.
    """
    path = manifest_path_for(gate.data_dir, gate.source_id)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise UnrecoverableSlice(
            archive_id=gate.archive_id,
            offset=gate.report_offset,
            stripe=-1,
            role="source_manifest",
            reason="source_manifest_missing",
            message=(
                f"handover {gate.archive_id!r}: source archive "
                f"{gate.source_id!r} manifest is unavailable at handover "
                f"offset {gate.report_offset} ({exc})"
            ),
            extra={"source_id": gate.source_id, "manifest_path": str(path)},
        ) from exc

    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != gate.expected_manifest_sha256:
        raise UnrecoverableSlice(
            archive_id=gate.archive_id,
            offset=gate.report_offset,
            stripe=-1,
            role="source_manifest",
            reason="source_manifest_mismatch",
            message=(
                f"handover {gate.archive_id!r}: source manifest "
                f"{gate.source_id!r} differs from the snapshot recorded at "
                f"publication (first unavailable handover offset "
                f"{gate.report_offset})"
            ),
            extra={
                "source_id": gate.source_id,
                "manifest_path": str(path),
                "expected_manifest_sha256": gate.expected_manifest_sha256,
                "actual_manifest_sha256": actual_sha,
            },
        )

    try:
        doc = json.loads(raw.decode("utf-8"))
        manifest = parse_manifest(doc, path=path)
    except (UnicodeDecodeError, json.JSONDecodeError, ManifestError) as exc:
        raise UnrecoverableSlice(
            archive_id=gate.archive_id,
            offset=gate.report_offset,
            stripe=-1,
            role="source_manifest",
            reason="source_manifest_mismatch",
            message=(
                f"handover {gate.archive_id!r}: source manifest "
                f"{gate.source_id!r} no longer parses as a cold archive "
                f"({exc})"
            ),
            extra={"source_id": gate.source_id, "manifest_path": str(path)},
        ) from exc

    if manifest.archive_id != gate.source_id:
        raise UnrecoverableSlice(
            archive_id=gate.archive_id,
            offset=gate.report_offset,
            stripe=-1,
            role="source_manifest",
            reason="source_manifest_mismatch",
            message=(
                f"handover {gate.archive_id!r}: manifest at {path} declares "
                f"archive_id {manifest.archive_id!r} != {gate.source_id!r}"
            ),
            extra={"source_id": gate.source_id, "manifest_path": str(path)},
        )
    return manifest


def run_assembly_steps(
    *,
    data_dir: Path,
    served_archive_id: str,
    request_offset: int,
    expected_length: int,
    spool_path: Path,
    block_size: int,
    steps: Sequence[AssemblyStep],
) -> tuple[list[RecoveryEvent], str, int]:
    """Run ordered gates/windows, streaming verified bytes into the spool.

    This is the shared bounded-memory core for ordinary reads and handover
    (cross-source) reads.  Returns ``(events, payload_sha256, spool_size)``.
    Every failure raises :class:`UnrecoverableSlice` with the first outer
    byte that could not be served; the caller deletes the spool.
    """
    spool_path = Path(spool_path)
    spool_path.parent.mkdir(parents=True, exist_ok=True)

    events: list[RecoveryEvent] = []
    with open(spool_path, "wb+") as out:
        for step in steps:
            if isinstance(step, ManifestGate):
                _run_manifest_gate(step)
                continue

            task = step
            window = task.window
            manifest = task.manifest
            if manifest is None:
                if task.manifest_loader is None:
                    raise RuntimeError("WindowTask requires manifest or manifest_loader")
                manifest = task.manifest_loader()
            info = manifest.slice(window.stripe, window.role)
            slice_path = manifest.slice_path(data_dir, info)
            write_pos = out.tell()

            status = _direct_try(slice_path, info, window, out, block_size)
            if status == DIRECT_OK:
                events.append(
                    RecoveryEvent(
                        stripe=window.stripe,
                        role=window.role,
                        mode="direct",
                        source_id=task.source_id,
                    )
                )
                continue

            # The direct attempt failed: roll back any speculative bytes and
            # lay the recovered window down at the same spool position.
            out.flush()
            out.seek(write_pos)

            outcome = _recover(
                manifest=manifest,
                data_dir=data_dir,
                window=window,
                out=out,
                block_size=block_size,
            )
            if not outcome.ok:
                first_offset = (
                    task.report_offset
                    if task.report_offset is not None
                    else window.first_unrecoverable_offset
                )
                extra: dict[str, object] = {
                    "direct_failure": status,
                    "slice_file": str(slice_path),
                    **outcome.extra,
                }
                if task.source_id is not None:
                    extra["source_id"] = task.source_id
                raise UnrecoverableSlice(
                    archive_id=task.archive_id,
                    offset=first_offset,
                    stripe=window.stripe,
                    role=window.role,
                    reason=outcome.reason,
                    message=(
                        f"archive {task.archive_id!r}: cannot recover "
                        f"stripe {window.stripe} slice {window.role} at "
                        f"offset {first_offset} ({outcome.reason})"
                    ),
                    extra=extra,
                )

            events.append(
                RecoveryEvent(
                    stripe=window.stripe,
                    role=window.role,
                    mode="recovered",
                    cause=status,
                    source_id=task.source_id,
                )
            )

        out.flush()
        spool_size = out.tell()

    if spool_size != expected_length:
        # Internal invariant failure; treat as unrecoverable rather than ever
        # serving a short payload.
        raise UnrecoverableSlice(
            archive_id=served_archive_id,
            offset=request_offset + spool_size,
            stripe=-1,
            role="payload",
            reason="spool_size_mismatch",
            message=f"assembled {spool_size} bytes, expected {expected_length}",
        )

    payload_sha256 = _hash_file(spool_path, block_size)
    return events, payload_sha256, spool_size


def assemble_read(
    *,
    data_dir: Path,
    manifest: Manifest,
    offset: int,
    length: int,
    spool_path: Path,
    block_size: int,
) -> AssemblyResult:
    """Assemble the verified ``[offset, offset+length)`` range into spool.

    Raises :class:`UnrecoverableSlice` (and leaves ``spool_path`` behind for
    the caller to delete) when the range cannot be completed.
    """
    # Imported here so the planning invariant lives next to its only caller.
    from .codec import plan_read

    plan = plan_read(offset, length, manifest.original_length, manifest.slice_length)

    tasks = [
        WindowTask(
            manifest=manifest,
            window=window,
            archive_id=manifest.archive_id,
        )
        for window in plan.windows
    ]
    events, payload_sha256, _spool_size = run_assembly_steps(
        data_dir=data_dir,
        served_archive_id=manifest.archive_id,
        request_offset=offset,
        expected_length=length,
        spool_path=spool_path,
        block_size=block_size,
        steps=tasks,
    )
    return AssemblyResult(
        spool_path=Path(spool_path),
        offset=offset,
        length=length,
        payload_sha256=payload_sha256,
        stripes_read=plan.stripes,
        events=events,
        kind=manifest.layout,
    )
