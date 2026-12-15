"""Tests for the changelog and release scripts."""

from __future__ import annotations

import datetime as dt
import re
import runpy
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_OLD = "# What's New\n\nIntro.\n\n## v0.1.0 (2026-04-16)\n\n### New Features\n\n- First\n"


def _script(name: str) -> dict:
    return runpy.run_path(str(_ROOT / "scripts" / f"{name}.py"))


def test_changelog_update_heads_the_unreleased_section_as_the_release():
    old = _OLD.replace(
        "## v0.1.0", "## Unreleased\n\nSummary.\n\n### Bug Fixes\n\n- Second\n\n## v0.1.0"
    )
    new = _script("changelog_update")["release_section"](old, "v0.2.0", dt.date(2026, 12, 11))
    assert new == (
        "# What's New\n\nIntro.\n\n## Unreleased\n\n## v0.2.0 (2026-12-11)\n\nSummary.\n\n"
        "### Bug Fixes\n\n- Second\n\n## v0.1.0 (2026-04-16)\n\n### New Features\n\n- First\n"
    )


@pytest.mark.parametrize(
    ("changelog", "match"),
    [
        (_OLD, "no '## Unreleased' section"),
        (_OLD.replace("## v0.1.0", "## Unreleased\n\n## v0.1.0"), "lists no changes"),
    ],
)
def test_changelog_update_refuses_a_release_without_changes(changelog, match):
    with pytest.raises(ValueError, match=match):
        _script("changelog_update")["release_section"](changelog, "v0.2.0", dt.date(2026, 12, 11))


def test_release_notes_are_the_section_body():
    notes = _script("release_notes")["release_notes"]
    changelog = _OLD.replace(
        "## v0.1.0", "## v0.2.0 (2026-12-11)\n\nSummary.\n\n- Second\n\n## v0.1.0"
    )
    assert notes(changelog, "v0.2.0") == "Summary.\n\n- Second\n"
    assert notes(changelog, "v0.1.0") == "### New Features\n\n- First\n"
    with pytest.raises(ValueError, match=r"no v0\.3\.0 section"):
        notes(changelog, "v0.3.0")


def test_every_release_in_the_changelog_has_notes():
    text = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    versions = re.findall(r"^## (v\d+\.\d+\.\d+) \(\d{4}-\d{2}-\d{2}\)$", text, flags=re.MULTILINE)
    assert "v0.2.0" in versions
    assert all(_script("release_notes")["release_notes"](text, v).strip() for v in versions)
