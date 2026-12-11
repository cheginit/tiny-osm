"""Add the next release's section to ``CHANGELOG.md`` above the latest release.

git-cliff writes only the unreleased commits, so earlier sections stay as written. The
0.1.0 section has no conventional commit behind it and would vanish in a full rewrite.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_LINK = re.compile(r"^\[[^\]]+\]: https?://\S+$")


def insert_section(changelog: str, section: str) -> str:
    """Return *changelog* with *section* placed before its first release heading.

    Link definitions at the end of *section*, such as the release's compare link, go to
    the end of *changelog* with the others.
    """
    lines = section.strip().splitlines()
    links: list[str] = []
    while lines and (_LINK.match(lines[-1]) or not lines[-1].strip()):
        if line := lines.pop().strip():
            links.insert(0, line)
    body = "\n".join(lines).strip()
    head, sep, rest = changelog.partition("\n## [")
    text = f"{head.rstrip()}\n\n{body}\n" + (f"\n## [{rest}" if sep else "")
    return text.rstrip() + "\n" + "".join(f"\n{link}" for link in links) + ("\n" if links else "")


if __name__ == "__main__":
    version = sys.argv[1]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version):
        sys.exit(f"{version!r} is not a release tag such as v0.2.0")
    path = Path("CHANGELOG.md")
    text = path.read_text(encoding="utf-8")
    if f"## [{version.removeprefix('v')}]" in text:
        sys.exit(f"CHANGELOG.md already has a {version} section")
    cliff = ["git", "cliff", "-c", "pyproject.toml", "--unreleased", "--tag", version]
    section = subprocess.run(  # noqa: S603 - argument list, no shell, tag checked above
        [*cliff, "--strip", "header"], check=True, capture_output=True, text=True
    ).stdout
    if not section.strip():
        sys.exit(f"git-cliff found no unreleased changes for {version}")
    path.write_text(insert_section(text, section), encoding="utf-8")
