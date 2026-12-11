"""Tests for release configuration in pyproject.toml."""

from __future__ import annotations

import re
import runpy
import tomllib
from pathlib import Path

import pytest

_PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


@pytest.mark.parametrize(
    ("tag", "is_release"),
    [
        ("v0.2.0", True),
        ("v10.20.300", True),
        ("0.2.0", False),
        ("v0.2", False),
        ("v0.2.0rc1", False),
        ("v0.2.0-dev", False),
        ("bk/v0.2.0", False),
    ],
)
def test_changelog_counts_only_release_tags(tag, is_release):
    pattern = tomllib.loads(_PYPROJECT.read_text())["tool"]["git-cliff"]["git"]["tag_pattern"]
    assert bool(re.search(pattern, tag)) is is_release


def _changelog_update():
    return runpy.run_path(str(_PYPROJECT.parent / "scripts" / "changelog_update.py"))


def test_changelog_update_keeps_earlier_releases():
    old = "# Changelog\n\nIntro.\n\n## [0.1.0] - 2026-04-16\n\n### Added\n\n- First\n"
    new = _changelog_update()["insert_section"](
        old, "## [0.2.0] - 2026-12-11\n\n### Added\n\n- Second\n"
    )
    assert new == (
        "# Changelog\n\nIntro.\n\n## [0.2.0] - 2026-12-11\n\n### Added\n\n- Second\n\n"
        "## [0.1.0] - 2026-04-16\n\n### Added\n\n- First\n"
    )


def test_changelog_update_moves_the_compare_link_to_the_end():
    old = "# Changelog\n\n## [0.1.0] - 2026-04-16\n\n- First\n"
    section = "## [0.2.0] - 2026-12-11\n\n- Second\n\n[0.2.0]: https://github.com/o/r/compare/v0.1.0...v0.2.0\n"
    new = _changelog_update()["insert_section"](old, section)
    assert new == (
        "# Changelog\n\n## [0.2.0] - 2026-12-11\n\n- Second\n\n## [0.1.0] - 2026-04-16\n\n- First\n"
        "\n[0.2.0]: https://github.com/o/r/compare/v0.1.0...v0.2.0\n"
    )


def test_changelog_links_resolve_without_github_actions():
    remote = tomllib.loads(_PYPROJECT.read_text())["tool"]["git-cliff"]["remote"]["github"]
    assert (remote["owner"], remote["repo"]) == ("cheginit", "tiny-osm")
