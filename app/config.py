"""Runtime configuration.

Paths and the fixed streaming block size can be overridden with environment
variables so the same image runs under Docker Compose (``/data`` +
``/tmp/spool``) and in local tests (temporary directories).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

#: Fixed I/O block size. RAM usage per request is O(BLOCK), never O(length).
DEFAULT_BLOCK_SIZE = 128 * 1024  # 128 KiB


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    spool_dir: Path
    block_size: int = DEFAULT_BLOCK_SIZE
    host: str = "0.0.0.0"
    port: int = 8000
    #: When true, missing data directories are seeded with the demo dataset.
    auto_seed: bool = False
    #: Directory holding published handover (compilation) documents.  Each
    #: document is a small JSON reference list; no recording bytes are copied.
    #: Defaults to ``<data_dir>/compilations`` and can be overridden with
    #: ``HANDOVER_DIR`` (used by Docker Compose for a writable nested mount).
    handover_dir: Path | None = None

    @property
    def resolved_handover_dir(self) -> Path:
        return (
            Path(self.handover_dir)
            if self.handover_dir is not None
            else self.data_dir / "compilations"
        )

    @staticmethod
    def from_env() -> "Settings":
        root = _project_root()
        data_dir = Path(os.environ.get("ARCHIVE_DATA_DIR", str(root / "data")))
        spool_dir = Path(
            os.environ.get("SPOOL_DIR", str(data_dir / ".spool"))
        )
        handover_dir_env = os.environ.get("HANDOVER_DIR")
        handover_dir = Path(handover_dir_env) if handover_dir_env else None
        block_size = int(os.environ.get("ARCHIVE_BLOCK_SIZE", str(DEFAULT_BLOCK_SIZE)))
        return Settings(
            data_dir=data_dir,
            spool_dir=spool_dir,
            block_size=block_size,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            auto_seed=os.environ.get("ARCHIVE_AUTOSEED", "").lower() in {"1", "true", "yes", "on"},
            handover_dir=handover_dir,
        )
