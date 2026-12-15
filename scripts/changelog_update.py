"""Turn the Unreleased section of ``CHANGELOG.md`` into the given release, dated today.

Run as ``pixi r changelog-update v0.3.0`` in the pull request that prepares a release.
A new, empty Unreleased section takes the old one's place for the next changes.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

UNRELEASED = "## Unreleased"


def release_section(changelog: str, version: str, date: dt.date) -> str:
    """Return *changelog* with its Unreleased section headed as *version* of *date*."""
    head, sep, rest = changelog.partition(f"\n{UNRELEASED}\n")
    if not sep:
        msg = f"CHANGELOG.md has no {UNRELEASED!r} section"
        raise ValueError(msg)
    entries = rest.partition("\n## ")[0]
    if not re.search(r"^- ", entries, flags=re.MULTILINE):
        msg = f"the {UNRELEASED!r} section lists no changes"
        raise ValueError(msg)
    return f"{head}\n{UNRELEASED}\n\n## {version} ({date:%Y-%m-%d})\n{rest}"


if __name__ == "__main__":
    version = sys.argv[1]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        sys.exit(f"{version!r} is not a release tag such as v0.2.0")
    path = Path("CHANGELOG.md")
    text = path.read_text(encoding="utf-8")
    if f"\n## {version} (" in text:
        sys.exit(f"CHANGELOG.md already has a {version} section")
    try:
        text = release_section(text, version, dt.datetime.now(dt.UTC).date())
    except ValueError as exc:
        sys.exit(str(exc))
    path.write_text(text, encoding="utf-8")
