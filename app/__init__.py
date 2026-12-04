"""Cold-archive byte-range reader with 2+1 XOR stripe recovery.

Package layout:
    config     - runtime settings (paths, bounded block size)
    codec      - stripe geometry, request planning, bounded XOR
    manifest   - manifest model and on-disk registry
    reader     - all-or-nothing verified assembly with bounded RAM
    handover   - published ordered cross-source handover archives (publish API)
    seed       - deterministic demo archive generation / fault injection
    main       - FastAPI application and HTTP routes
"""

__version__ = "1.0.0"
