"""Published handover archives (剪辑交接档).

A handover is *not* a second encoding of any recording.  It is a small,
persisted ordered playlist of byte segments that reference ordinary stripe
cold archives::

    handover archive id  --->  [ segment 0, segment 1, ... ]  (handover order)

Each segment is ``(source_id, offset, length)`` and denotes the byte range
``source/<source archive>[offset : offset+length]``.  The same segment may
occur more than once.  The handover's logical byte space is the strict
concatenation of its segments, so ``/read?archive_id=<handover-id>`` serves
cross-segment bytes exactly as if the playlist were one archive.

Publication is all-or-nothing: the new id must be unused, every referenced
source must be an ordinary stripe archive, and every segment range must fit
inside its source's ``original_length``.  Only after all checks pass is one
small JSON document atomically written under
``<data_dir>/compilations/<new_id>.json``; restarting the service reloads
it.

At read time each hit source's current manifest is fingerprinted against the
snapshot recorded at publication; any drift, or any slice that fails the
original verify/recover rules, aborts the whole request and reports the first
unfetchable byte **in handover coordinates**.  Assembly reuses the bounded
streaming core in :mod:`app.reader`, so RAM stays O(block size) regardless of
the returned length.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .codec import RangeError, plan_read, validate_range
from .manifest import (
    Manifest,
    ManifestError,
    Registry,
    load_manifest,
    manifest_path_for,
)
from .reader import (
    AssemblyResult,
    ManifestGate,
    WindowTask,
    run_assembly_steps,
)

#: Document ``kind``/``layout`` marker for published handovers.
HANDOVER_KIND = "cold-handover-v1"

#: Directory (under the data root) holding handover documents.
HANDOVER_DIRNAME = "compilations"

#: Maximum number of segments in one publication (defensive bound).
MAX_SEGMENTS = 10_000
MAX_ID_LENGTH = 128

#: Safe archive/handover id charset check.  We allow Unicode letters/digits
#: and a small set of punctuation but never path separators, NUL or control
#: characters, so the id is always a safe single path component.
_ID_FORBIDDEN_RE = re.compile(r"[\x00-\x1f/\\]")


class HandoverError(Exception):
    """A persisted handover document is missing fields or inconsistent."""


class HandoverPublishError(Exception):
    """Rejected publication; mapped to the unified JSON error shape."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        **extra: Any,
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(message)


def validate_id(raw: Any, *, what: str = "档号") -> str:
    """Normalize and safety-check an archive/handover id."""
    if raw is None:
        raise HandoverPublishError(
            422, "invalid_parameter", f"缺少{what}参数（archive_id）。"
        )
    candidate = str(raw).strip()
    if not candidate:
        raise HandoverPublishError(
            422, "invalid_parameter", f"{what}不能为空。"
        )
    if candidate in {".", ".."} or _ID_FORBIDDEN_RE.search(candidate):
        raise HandoverPublishError(
            422,
            "invalid_parameter",
            f"{what} {candidate!r} 含非法字符：不允许路径分隔符或控制字符。",
            archive_id=candidate,
        )
    if len(candidate) > MAX_ID_LENGTH:
        raise HandoverPublishError(
            422,
            "invalid_parameter",
            f"{what}长度不能超过 {MAX_ID_LENGTH} 字符。",
            archive_id=candidate,
        )
    return candidate


def sha256_file(path: Path, block_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(block_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def handover_path_for(handover_dir: Path, archive_id: str) -> Path:
    return Path(handover_dir) / f"{archive_id}.json"


@dataclass(frozen=True)
class HandoverSegment:
    source_id: str
    offset: int
    length: int

    @property
    def end(self) -> int:
        return self.offset + self.length


@dataclass(frozen=True)
class SourceSnapshot:
    """Publish-time fingerprint of one referenced ordinary cold archive."""

    archive_id: str
    manifest_sha256: str
    original_length: int
    slice_length: int
    stripe_count: int


@dataclass(frozen=True)
class Handover:
    archive_id: str
    segments: tuple[HandoverSegment, ...]
    sources: dict[str, SourceSnapshot]
    created_at: str | None = None
    path: Path | None = None
    kind: str = HANDOVER_KIND
    version: int = 1

    @property
    def total_length(self) -> int:
        return sum(seg.length for seg in self.segments)

    def bounds(self) -> tuple[tuple[int, int, int], ...]:
        """Return ``(segment_index, comp_start, comp_end)`` in handover space."""
        out: list[tuple[int, int, int]] = []
        start = 0
        for index, seg in enumerate(self.segments):
            out.append((index, start, start + seg.length))
            start += seg.length
        return tuple(out)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "version": self.version,
            "archive_id": self.archive_id,
            "created_at": self.created_at,
            "original_length": self.total_length,
            "segment_count": len(self.segments),
            "segments": [
                {
                    "source_id": seg.source_id,
                    "offset": seg.offset,
                    "length": seg.length,
                }
                for seg in self.segments
            ],
            "sources": [
                {
                    "archive_id": snap.archive_id,
                    "manifest_sha256": snap.manifest_sha256,
                    "original_length": snap.original_length,
                    "slice_length": snap.slice_length,
                    "stripe_count": snap.stripe_count,
                }
                for snap in self.sources.values()
            ],
        }

    def summary(self) -> dict[str, Any]:
        return {
            "archive_id": self.archive_id,
            "kind": self.kind,
            "layout": self.kind,
            "original_length": self.total_length,
            "segment_count": len(self.segments),
            "slice_length": None,
            "stripe_count": None,
            "slice_count": 0,
            "sources": list(self.sources),
            "created_at": self.created_at,
        }

    def detail(self) -> dict[str, Any]:
        doc = self.to_dict()
        doc["segment_bounds"] = [
            {
                "segment_index": index,
                "offset": start,
                "length": end - start,
                "end": end,
            }
            for index, start, end in self.bounds()
        ]
        return doc


def _as_strict_int(value: Any, *, field: str, index: int) -> int:
    # bool is a subclass of int but is not a valid byte coordinate.
    if isinstance(value, bool) or not isinstance(value, int):
        raise HandoverPublishError(
            422,
            "invalid_parameter",
            f"第 {index + 1} 段的 {field} 必须是整数。",
            segment_index=index,
            field=field,
        )
    return value


def parse_handover(doc: dict[str, Any], path: Path | None = None) -> Handover:
    """Parse and structurally validate a persisted handover document."""
    if not isinstance(doc, dict):
        raise HandoverError(f"handover {path}: document is not a JSON object")
    kind = str(doc.get("kind") or doc.get("layout") or "")
    if kind != HANDOVER_KIND:
        raise HandoverError(
            f"handover {path}: unsupported kind/layout {kind!r}"
        )

    try:
        archive_id = str(doc["archive_id"])
    except KeyError as exc:
        raise HandoverError(f"handover {path}: missing archive_id") from exc
    if not archive_id or _ID_FORBIDDEN_RE.search(archive_id) or archive_id in {".", ".."}:
        raise HandoverError(f"handover {path}: unsafe archive_id {archive_id!r}")

    raw_segments = doc.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        raise HandoverError(f"handover {archive_id}: 'segments' must be a non-empty list")

    segments: list[HandoverSegment] = []
    for index, item in enumerate(raw_segments):
        if not isinstance(item, dict):
            raise HandoverError(f"handover {archive_id}: segment {index} is not an object")
        source_id = item.get("source_id") or item.get("source_archive_id") or item.get("archive_id")
        if not isinstance(source_id, str) or not source_id.strip():
            raise HandoverError(f"handover {archive_id}: segment {index} missing source_id")
        source_id = source_id.strip()
        if _ID_FORBIDDEN_RE.search(source_id) or source_id in {".", ".."}:
            raise HandoverError(f"handover {archive_id}: unsafe source_id {source_id!r}")
        offset = item.get("offset", item.get("start"))
        length = item.get("length", item.get("len", item.get("size")))
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise HandoverError(f"handover {archive_id}: segment {index} bad offset {offset!r}")
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            raise HandoverError(f"handover {archive_id}: segment {index} bad length {length!r}")
        segments.append(HandoverSegment(source_id=source_id, offset=offset, length=length))

    snapshots: dict[str, SourceSnapshot] = {}
    raw_sources = doc.get("sources")
    if isinstance(raw_sources, list):
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("archive_id") or "").strip()
            digest = str(item.get("manifest_sha256") or "")
            if not sid or not digest:
                continue
            snapshots[sid] = SourceSnapshot(
                archive_id=sid,
                manifest_sha256=digest.lower(),
                original_length=int(item.get("original_length", 0)),
                slice_length=int(item.get("slice_length", 0)),
                stripe_count=int(item.get("stripe_count", 0)),
            )

    # Every referenced source needs a fingerprint for drift detection.
    missing_snaps = sorted({s.source_id for s in segments} - set(snapshots))
    if missing_snaps:
        raise HandoverError(
            f"handover {archive_id}: missing source snapshots for {missing_snaps}"
        )

    return Handover(
        archive_id=archive_id,
        segments=tuple(segments),
        sources=snapshots,
        created_at=doc.get("created_at") if isinstance(doc.get("created_at"), str) else None,
        path=path,
        kind=HANDOVER_KIND,
        version=int(doc.get("version", 1)),
    )


class HandoverStore:
    """In-memory catalogue of published handover documents."""

    def __init__(self, handover_dir: Path | str):
        self.dir = Path(handover_dir)
        self._items: dict[str, Handover] = {}
        self.reload()

    def reload(self) -> dict[str, Handover]:
        self._items.clear()
        if self.dir.is_dir():
            for path in sorted(self.dir.glob("*.json")):
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                    handover = parse_handover(doc, path=path)
                except (OSError, json.JSONDecodeError, HandoverError, ValueError):
                    # A broken handover document must not hide healthy ones;
                    # the affected id simply is not servable.
                    continue
                self._items[handover.archive_id] = handover
        return dict(self._items)

    def get(self, archive_id: str) -> Handover | None:
        return self._items.get(archive_id)

    def put(self, handover: Handover) -> None:
        self._items[handover.archive_id] = handover

    def ids(self) -> list[str]:
        return sorted(self._items)

    def all(self) -> list[Handover]:
        return [self._items[i] for i in self.ids()]


# ---------------------------------------------------------------------------
# Publication
# ---------------------------------------------------------------------------

_PUBLISH_LOCKS_GUARD = threading.Lock()
_PUBLISH_LOCKS: dict[str, threading.Lock] = {}


def _publish_lock(archive_id: str) -> threading.Lock:
    with _PUBLISH_LOCKS_GUARD:
        return _PUBLISH_LOCKS.setdefault(archive_id, threading.Lock())


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        # Published handover docs are catalogue metadata, not secrets: make
        # them world-readable like the shipped manifests (the process may run
        # as a different uid inside Docker than the host user).
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def normalize_segments(raw: Any) -> list[dict[str, int | str]]:
    """Normalize the request's segment list into canonical dicts.

    Accepts the canonical ``segments`` field (already selected by the API
    layer) and tolerates the common source/offset/length aliases.
    """
    if not isinstance(raw, list) or not raw:
        raise HandoverPublishError(
            422,
            "invalid_parameter",
            "segments 必须是非空数组，每项按交接顺序包含 source_id、offset、length。",
        )
    if len(raw) > MAX_SEGMENTS:
        raise HandoverPublishError(
            422,
            "invalid_parameter",
            f"单次发布最多 {MAX_SEGMENTS} 段，收到 {len(raw)} 段。",
        )

    normalized: list[dict[str, int | str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise HandoverPublishError(
                422, "invalid_parameter", f"第 {index + 1} 段必须是对象。", segment_index=index
            )
        source_id = (
            item.get("source_id")
            or item.get("source_archive_id")
            or item.get("archive_id")
            or item.get("source")
        )
        if not isinstance(source_id, str) or not source_id.strip():
            raise HandoverPublishError(
                422,
                "invalid_parameter",
                f"第 {index + 1} 段缺少源档号 source_id（或 source_archive_id）。",
                segment_index=index,
            )
        offset = item.get("offset")
        if offset is None:
            offset = item.get("start", item.get("start_byte"))
        length = item.get("length")
        if length is None:
            length = item.get("len", item.get("size"))
        offset_i = _as_strict_int(offset, field="offset", index=index)
        length_i = _as_strict_int(length, field="length", index=index)
        if offset_i < 0:
            raise HandoverPublishError(
                422,
                "invalid_parameter",
                f"第 {index + 1} 段 offset 必须 >= 0。",
                segment_index=index,
            )
        if length_i <= 0:
            raise HandoverPublishError(
                422,
                "invalid_parameter",
                f"第 {index + 1} 段 length 必须 > 0。",
                segment_index=index,
            )
        normalized.append(
            {"source_id": source_id.strip(), "offset": offset_i, "length": length_i}
        )
    return normalized


def publish_handover(
    *,
    data_dir: Path | str,
    handover_dir: Path | str,
    new_id: Any,
    segments: list[dict[str, Any]],
    created_at: str | None = None,
) -> Handover:
    """Validate and atomically publish one handover.

    Raises :class:`HandoverPublishError` with the HTTP status/code to return.
    On any validation failure nothing is written.
    """
    data_dir = Path(data_dir)
    handover_dir = Path(handover_dir)

    archive_id = validate_id(new_id, what="新档号")
    prepared = normalize_segments(segments)

    # Serialize concurrent publishes of the same id inside this process.
    with _publish_lock(archive_id):
        final_path = handover_path_for(handover_dir, archive_id)
        if final_path.is_file():
            raise HandoverPublishError(
                409,
                "archive_id_taken",
                f"档号 {archive_id!r} 已被发布交接档占用，整份发布未执行。",
                archive_id=archive_id,
                occupied_by="handover",
                path=str(final_path),
            )

        ordinary_manifest = manifest_path_for(data_dir, archive_id)
        if ordinary_manifest.is_file():
            raise HandoverPublishError(
                409,
                "archive_id_taken",
                f"档号 {archive_id!r} 已是普通冷档，档号已占用，整份发布未执行。",
                archive_id=archive_id,
                occupied_by="cold_archive",
                path=str(ordinary_manifest),
            )

        try:
            available = Registry(data_dir).ids()
        except Exception:  # pragma: no cover - registry scan is best effort
            available = []

        segments_model: list[HandoverSegment] = []
        snapshots: dict[str, SourceSnapshot] = {}

        for index, seg in enumerate(prepared):
            source_id = validate_id(seg["source_id"], what=f"第 {index + 1} 段源档号")
            offset = int(seg["offset"])
            length = int(seg["length"])

            manifest_file = manifest_path_for(data_dir, source_id)
            if not manifest_file.is_file():
                raise HandoverPublishError(
                    404,
                    "source_archive_not_found",
                    f"第 {index + 1} 段引用的源档 {source_id!r} 不存在，整份发布未执行。",
                    archive_id=archive_id,
                    segment_index=index,
                    source_id=source_id,
                    available=available,
                )

            try:
                manifest = load_manifest(data_dir, source_id)
            except ManifestError as exc:
                raise HandoverPublishError(
                    404,
                    "source_archive_not_found",
                    f"第 {index + 1} 段源档 {source_id!r} 的清单缺失或损坏，"
                    f"不能作为普通冷档引用：{exc}；整份发布未执行。",
                    archive_id=archive_id,
                    segment_index=index,
                    source_id=source_id,
                    available=available,
                ) from exc
            except OSError as exc:
                raise HandoverPublishError(
                    500,
                    "storage_error",
                    f"读取源档 {source_id!r} 清单失败: {exc}",
                    archive_id=archive_id,
                    segment_index=index,
                    source_id=source_id,
                ) from exc

            try:
                validate_range(offset, length, manifest.original_length)
            except RangeError as exc:
                raise HandoverPublishError(
                    400,
                    "segment_range_out_of_bounds",
                    f"第 {index + 1} 段（源档 {source_id!r}）区间 "
                    f"[{offset}, {offset + length}) 超出源档原长 "
                    f"{manifest.original_length}，整份发布未执行。",
                    archive_id=archive_id,
                    segment_index=index,
                    source_id=source_id,
                    offset=offset,
                    length=length,
                    original_length=manifest.original_length,
                    requested_end=exc.requested_end,
                ) from exc

            manifest_digest = sha256_file(manifest_file)
            if source_id not in snapshots:
                snapshots[source_id] = SourceSnapshot(
                    archive_id=source_id,
                    manifest_sha256=manifest_digest,
                    original_length=manifest.original_length,
                    slice_length=manifest.slice_length,
                    stripe_count=manifest.stripe_count,
                )
            segments_model.append(
                HandoverSegment(source_id=source_id, offset=offset, length=length)
            )

        handover = Handover(
            archive_id=archive_id,
            segments=tuple(segments_model),
            sources=snapshots,
            created_at=created_at or datetime.now(timezone.utc).isoformat(),
            path=final_path,
        )
        # Single atomic create: all validation above succeeded.
        _atomic_write_json(final_path, handover.to_dict())
        return handover


# ---------------------------------------------------------------------------
# Cross-segment read assembly
# ---------------------------------------------------------------------------

def _load_source_manifest(data_dir: Path, source_id: str) -> Manifest:
    return load_manifest(data_dir, source_id)


def assemble_handover_read(
    *,
    data_dir: Path | str,
    handover: Handover,
    offset: int,
    length: int,
    spool_path: Path | str,
    block_size: int,
    manifest_loader: Callable[[Path, str], Manifest] = _load_source_manifest,
) -> AssemblyResult:
    """Assemble ``[offset, offset+length)`` of a handover into the spool.

    Steps are emitted strictly in handover coordinate order; each hit source
    is gated against its publish-time manifest snapshot before its windows
    run.  All verification/recovery is the same bounded streaming path used
    for ordinary archives.
    """
    data_dir = Path(data_dir)
    total = handover.total_length
    validate_range(offset, length, total)  # raises RangeError -> HTTP 400
    end = offset + length

    steps: list[Any] = []
    gated_sources: set[str] = set()
    source_refs: list[str] = []
    segment_indexes: list[int] = []
    stripe_refs: list[str] = []
    seen_stripe_refs: set[str] = set()

    comp_start = 0
    for segment_index, segment in enumerate(handover.segments):
        comp_end = comp_start + segment.length
        req_lo = max(offset, comp_start)
        req_hi = min(end, comp_end)
        if req_lo < req_hi:
            comp_lo, comp_hi = req_lo, req_hi
            range_length = comp_hi - comp_lo
            local_lo = comp_lo - comp_start
            source_offset = segment.offset + local_lo

            snapshot = handover.sources[segment.source_id]

            if segment.source_id not in gated_sources:
                # The gate sits at the first handover byte this source is
                # asked for, so a drift failure reports the true first
                # unavailable offset in publication order.
                steps.append(
                    ManifestGate(
                        archive_id=handover.archive_id,
                        source_id=segment.source_id,
                        report_offset=comp_lo,
                        data_dir=data_dir,
                        expected_manifest_sha256=snapshot.manifest_sha256,
                    )
                )
                gated_sources.add(segment.source_id)
                source_refs.append(segment.source_id)

            segment_indexes.append(segment_index)

            # Plan against the publish-time geometry (stored in the
            # snapshot): it is the coordinate contract the publication was
            # validated against, and it keeps planning independent of a
            # possibly drifted live manifest (the gate above decides).
            plan = plan_read(
                source_offset,
                range_length,
                snapshot.original_length,
                snapshot.slice_length,
            )

            def _loader(
                _data_dir: Path = data_dir, _sid: str = segment.source_id
            ) -> Manifest:
                return manifest_loader(_data_dir, _sid)

            for window in plan.windows:
                # Map the source-coordinate window start back to handover
                # coordinates for error reporting.
                comp_window_start = comp_lo + (
                    window.logical_start - source_offset
                )
                steps.append(
                    WindowTask(
                        window=window,
                        archive_id=handover.archive_id,
                        manifest=None,
                        manifest_loader=_loader,
                        report_offset=comp_window_start,
                        source_id=segment.source_id,
                    )
                )
                stripe_ref = f"{segment.source_id}#{window.stripe}"
                if stripe_ref not in seen_stripe_refs:
                    seen_stripe_refs.add(stripe_ref)
                    stripe_refs.append(stripe_ref)

        comp_start = comp_end

    events, payload_sha256, _spool_size = run_assembly_steps(
        data_dir=data_dir,
        served_archive_id=handover.archive_id,
        request_offset=offset,
        expected_length=length,
        spool_path=spool_path,
        block_size=block_size,
        steps=steps,
    )

    return AssemblyResult(
        spool_path=Path(spool_path),
        offset=offset,
        length=length,
        payload_sha256=payload_sha256,
        stripes_read=(),
        events=events,
        kind=HANDOVER_KIND,
        stripe_refs=tuple(stripe_refs),
        source_refs=tuple(source_refs),
        segment_indexes=tuple(segment_indexes),
    )
