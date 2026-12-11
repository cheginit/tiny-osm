"""Tests for release configuration in pyproject.toml."""

from __future__ import annotations

import re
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
