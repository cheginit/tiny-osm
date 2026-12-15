"""Print the ``CHANGELOG.md`` section of a release, without its heading.

The release workflow runs ``python3 scripts/release_notes.py v0.3.0`` for the body of the
GitHub release, so the notes are the changelog entries as written.
"""

from __future__ import annotations

import sys
from pathlib import Path


def release_notes(changelog: str, version: str) -> str:
    """Return the body of *version*'s section of *changelog*."""
    _, sep, rest = changelog.partition(f"\n## {version} (")
    if not sep:
        msg = f"CHANGELOG.md has no {version} section"
        raise ValueError(msg)
    body = rest.partition("\n")[2].partition("\n## ")[0].strip()
    if not body:
        msg = f"the {version} section of CHANGELOG.md is empty"
        raise ValueError(msg)
    return body + "\n"


if __name__ == "__main__":
    try:
        sys.stdout.write(
            release_notes(Path("CHANGELOG.md").read_text(encoding="utf-8"), sys.argv[1])
        )
    except ValueError as exc:
        sys.exit(str(exc))
