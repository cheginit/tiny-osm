"""On-disk cache of Overpass answers, one JSON file per query."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from tiny_osm._logging import logger
from tiny_osm._transport import json_error, server_identity
from tiny_osm.exceptions import ValidationError

_CACHE_ENV = "TINY_OSM_CACHE_DIR"


def resolve_cache_dir(cache_dir: str | os.PathLike[str] | None) -> Path | None:
    """Return the cache directory from *cache_dir*, then ``TINY_OSM_CACHE_DIR``, else ``None``."""
    if cache_dir is None:
        cache_dir = os.environ.get(_CACHE_ENV, "").strip() or None
        return None if cache_dir is None else Path(cache_dir).expanduser()
    if not os.fspath(cache_dir).strip():
        msg = "cache_dir must name a directory"
        raise ValidationError(msg)
    return Path(cache_dir).expanduser()


def key(servers: list[str], query: str) -> str:
    """Return the text that names the answer to *query* from *servers*.

    A regional mirror answers outside its extract with a valid empty answer, so the
    servers asked are part of what the answer is; their order and spelling are not.
    """
    return "\n".join([*sorted({server_identity(s) for s in servers}), "", query])


def _path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{hashlib.sha256(key.encode()).hexdigest()}.json"


def load(cache_dir: Path, key: str) -> dict[str, Any] | None:
    """Return the cached answer named by *key*, or ``None`` when there is no usable one."""
    path = _path(cache_dir, key)
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning(f"ignoring unreadable cache file {path}: {exc}")
        return None
    if (error := json_error(data)) is None:
        return data
    logger.warning(f"ignoring cache file {path}: {error}")
    return None


def save(cache_dir: Path, key: str, data: dict[str, Any]) -> None:
    """Write *data* as the answer named by *key*; a reader never sees a partial file."""
    fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(data, ensure_ascii=False).encode())
        Path(tmp).replace(_path(cache_dir, key))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
