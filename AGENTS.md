# Contributing

Conventions for human contributors and AI coding agents working in this repository. The
docs site renders this file as its contributing guide. Everyone taking part in the
project follows the
[code of conduct](https://github.com/cheginit/tiny-osm/blob/main/CODE_OF_CONDUCT.md).

## Project

`tiny-osm` fetches OpenStreetMap features for a bounding box from the Overpass API and
returns a GeoJSON `FeatureCollection` dict; with `source="overturemaps"` it reads the
presets from Overture Maps' GeoParquet release. Its main function is `fetch()`, with
presets in `OSMFilters`, and `configure_logger()` sets its logging; `README.md` shows
the usage.

The Overpass servers are shared community services that ban IPs and user agents that
overload them. Before any request to a live server, read
`.agents/skills/live-api/SKILL.md`.

## Design record

`docs/design.md` holds every design decision (`D-`), the lessons from past mistakes
(`L-`), and the open questions (`Q-`), each with its rationale and rejected
alternatives.

- Before designing a component or proposing an alternative to a rule below, search it.
    Do not reopen an accepted decision without evidence it does not already account for.
- When a change makes or reverses a decision, answers a question, or exposes a mistake
    worth not repeating, update `docs/design.md` in the same change, following the rules
    at its top.

## Design rules

One-line summaries of the decisions any code change can break. The IDs point into
`docs/design.md`.

- `httpx2` is the one runtime dependency; `msgspec` decodes responses when installed,
    the standard library's `json` otherwise (D-01). The `overturemaps` extra adds
    pyarrow and shapely, which only `src/tiny_osm/_overture.py` imports (D-18).
- `src/tiny_osm/_transport.py` is the only module that imports `httpx2` (D-11).
- `fetch()` rounds the bounding box to 6 decimals, and the edges between tiles are
    rounded too (D-04, D-12).
- An invalid bounding box, `servers` list, or `date` raises `ValidationError`, a
    `ValueError`, before any request (D-12, D-15).
- The API is blocking, and requests go out one at a time (D-02).
- `fetch()` returns a GeoJSON `FeatureCollection` dict, with no geometry library on the
    default import path; shapely decodes `source="overturemaps"` features only (D-03,
    D-10, D-18).
- `source="overturemaps"` takes only the three presets and raises `ValidationError` for
    an Overpass-only argument; a failed STAC catalog or file index falls back to
    Overture's S3 bucket. A failed index does so only for a release under 60 days old,
    which the catalog must list after an index answer of 404 or 410, and an unpinned
    call whose catalog and index both fail raises (D-18).
- A bounding box over 2,500 km² splits into tiles, and features merge and deduplicate by
    `(type, id)` (D-04).
- The mirror list comes from `servers=`, then `TINY_OSM_SERVERS`, then the defaults
    (D-05).
- A 3xx, 403, 406, 429, or 5xx, a transport, decoding, or redirect-loop error, a 200
    that is not JSON, or JSON that reports a runtime error or a ban moves to the next
    mirror; a round where every mirror fails waits 55 s, for at most three rounds (D-06,
    D-13).
- A server that answered 429, from `/interpreter` or `/status`, gets no query for 30 s
    (D-07).
- Every request carries the `tiny-osm` User-Agent and Referer (D-08).
- The `tiny_osm` logger does not propagate to the root logger (D-09).
- Python packages come from PyPI. `[tool.pixi.dependencies]` holds only system
    libraries, and `pixi.lock` pins no sdist outside `scripts/lock_sdists.py`'s
    `ALLOWED` (D-10).

## Commands

Install [pixi](https://pixi.sh) and run everything through it; each environment is
created on first use. Never call bare `pytest`, `python`, or `pyright`. The environments
install on Linux with glibc 2.28 or newer (pixi's default), on macOS 14 or newer with
Apple Silicon, and on 64-bit Windows.

| Task                       | Command                                     |
| -------------------------- | ------------------------------------------- |
| Lint (pre-commit)          | `pixi r lint`                               |
| Dependency audit           | `pixi r audit`                              |
| Type check                 | `pixi r typecheck`                          |
| Test, offline (3.12)       | `pixi r -e test312 test`                    |
| Test, offline (3.15)       | `pixi r -e test315 test`                    |
| Test, network-marked only  | `pixi r -e test315 test-network`            |
| Test, everything           | `pixi r -e test315 test-all`                |
| Coverage report / HTML     | `pixi r -e test315 report` / `html`         |
| Run Python                 | `pixi r -e dev python ...`                  |
| Spell check (writes fixes) | `pixi r spell`                              |
| Changelog, preview         | `pixi r -e dev changelog`                   |
| Changelog, build a release | `pixi r -e dev changelog-update v<version>` |
| Docs, strict build         | `pixi r docs`                               |
| Docs, live preview         | `pixi r docs-serve`                         |
| Notebooks, sync and run    | `pixi r nb-run`                             |
| Notebooks, pair a new one  | `pixi r nb-pair`                            |
| Overpass replay server     | `pixi r -e test315 overpass-replay`         |
| Same, recording misses     | `pixi r -e test315 overpass-record`         |
| Re-record test answers     | `pixi r -e test315 record-fixtures`         |

Environments: `dev`, `test312`, `test315`, `typecheck`, `lint`, `docs`.

A change is done when lint, typecheck, and the offline tests on test312 and test315, the
lowest and highest supported Pythons, pass, plus `pixi r docs` when it touches `docs/`,
`README.md`, or `zensical.toml`. `.github/workflows/ci.yml` runs the first three, and
`.github/workflows/docs.yml` builds the site on every PR and deploys `main` to GitHub
Pages.

### Working without Overpass

Each Overpass query costs its server a slot and took 32 to 39 s on 2026-12-14, so
iterate against recorded answers. `pixi r -e test315 overpass-replay` serves the answers
in `.overpass-store/` (git-ignored) at `http://127.0.0.1:8765/api/interpreter`; point
`fetch()` at it with `servers=[...]` or `TINY_OSM_SERVERS`. A query it has no answer for
gets a 400. `overpass-record` serves the same store but sends each missing query to
overpass-api.de, then VK Maps, one at a time, stores the answer, and stops recording
after a 429. Pass another store directory, `--port`, or `--latency SECONDS` after the
task name. A change to the query text needs new answers, since they are keyed by its
SHA-256.

`tests/test_replay.py` runs `fetch()` over HTTP on localhost against the real answers in
`tests/data/overpass/`, offline and in CI. After a change to the query text it fails
with that 400; `pixi r -e test315 record-fixtures` records new answers (two small
queries), and the old files can then be deleted. pre-commit leaves that directory as
recorded.

## Code style

- Python >= 3.12, with `from __future__ import annotations` in every file.
- ruff with 100-character lines and `select = ["ALL"]`; pyright in strict mode. Both are
    configured in `pyproject.toml`.
- NumPy-convention docstrings.
- Source in `src/tiny_osm/`, tests in `tests/`.
- Offline tests mock HTTP with `httpx2.MockTransport`. Tests that reach a real server
    carry `@pytest.mark.network`, and CI never requires them. pytest's `addopts`
    deselects them, so every pytest call runs offline unless it passes `-m network`
    (`test-network`) or `-m ''` (`test-all`). `.github/workflows/network.yml` runs them
    weekly.
- `addopts` runs the offline tests on every core (`-n auto`) and leaves out the run time
    checks, marked `timing`; the `test` task then runs those alone with `-n 0`, since
    other workers on the same cores skew them. `test-network` and `test-all` pass
    `-n 0`, so a live server never sees two queries from the suite at once.

## Gotchas

- `addopts` sets `--cov-append` and coverage runs in parallel mode, so coverage
    accumulates across runs. Delete `.coverage` and any `.coverage.*` files before
    trusting a number.
- `report` and `html` depend on `test-all`, so they also run the network-marked tests.
- pyright checks `src/` and the `docs/examples/*.py` scripts, so a green `typecheck`
    says nothing about `tests/` or the paired `.ipynb` files.
- `pixi r lint` runs vulture at 80% confidence, which catches only unused imports,
    unused function arguments, and unreachable code.
- mdformat rewraps markdown to 88 columns during `pixi r lint`. pre-commit's
    `--all-files` sees only git-tracked files, so `pixi r lint` runs
    `scripts/lint_untracked.py` after it to lint untracked, non-ignored files by name.
- `pixi r lint` also runs `scripts/lock_sdists.py`, which fails when `pixi.lock` pins a
    PyPI sdist outside its `ALLOWED` set. A new sdist gets a platform floor in
    `[tool.pixi.workspace] platforms` or an `ALLOWED` entry with its reason.
- `docs/index.md` only includes `README.md`, and `docs/contributing.md` only includes
    this file. Edit the source files. Links in both must be absolute URLs: a relative
    link resolves against the site, where its target does not exist, and the strict
    build does not catch it.
- Each example in `docs/examples/` is a notebook paired with a jupytext `py:percent`
    script; edit either and commit both, the notebook with its outputs. `pixi r nb-run`
    syncs and executes them in the `dev` environment, which calls the live servers, so
    follow the live-api skill.
- `pixi r docs` converts each notebook into a Markdown page beside it without running
    it, so docs builds never call the live servers. The generated `.md` files and
    `*_files/` folders are git-ignored, apart from `index.md`.
- Skills live in `.agents/skills/`. `.claude/skills` is a symlink to it for Claude Code,
    which does not read `.agents/`.

## Git

- Conventional Commits: `<type>[optional scope]: <description>`, with type one of
    `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`.
    A breaking change takes `!` after the type or a `BREAKING CHANGE:` footer.
- Subject under 72 characters, imperative mood.
- Every change reaches `main` through a PR from its own branch, named
    `<type>/<short-description>` (`fix/overpass-mirrors`).
- PRs fill in `.github/pull_request_template.md`. A PR names the issue it finishes with
    `Closes #N` in its description.
- towncrier builds `CHANGELOG.md` from news fragments. A PR that changes what users see
    adds `changes/<PR number>.<kind>.md` with one entry: what changed, in the user's
    terms, ending with a period. The kinds are `feature`, `breaking`, `deprecation`,
    `bugfix`, `performance`, `doc`, and `internal`. towncrier adds the PR link from the
    file name, and the same text in fragments of several PRs becomes one entry with all
    their links. An entry with no PR is `+<name>.<kind>.md`. A PR that changes nothing
    users see carries the `no changelog` label; the Changelog workflow fails a PR with
    neither. `pixi r -e dev changelog` previews the next section. The release PR adds
    the release summary as `+release.summary.md` and runs
    `pixi r -e dev changelog-update v<version>`, which writes the section dated today
    and deletes the fragments. The release workflow publishes that section as the GitHub
    release notes (`scripts/release_notes.py`).
- `pixi r release v<version> [notes-file]` tags a commit already on `origin/main` and
    pushes that tag, which publishes to PyPI. A pre-release tag (`v1.2.0rc1`) has no
    changelog section, so its GitHub release notes are the tag message, which the notes
    file sets. Run it only when a maintainer asks.

## Writing style

These rules cover code comments, docstrings, commit messages, PR descriptions, issues,
and docs.

- American spelling. Fix British spellings on sight.
- Active voice, present tense, concise.
- Use an em or en dash only when no comma, colon, semicolon, parentheses, or new
    sentence works.
- Be concrete. A number, name, or mechanism beats an abstraction: "handles errors
    robustly" becomes "tries the next mirror on a 429 or 5xx, then waits 55 s".
- No contrastive framing. Say what a thing is and stop, without a negated counterpart
    added for rhythm or emphasis: "the launch is checked rather than trusted" reads "the
    launch is checked". The ban covers "rather than", "not X but Y", "instead of", and
    "X, not Y" in any position. A real either/or, where both options are live and the
    reader needs to know which was picked, stays.
- Keep terms consistent. Once something has a name, reuse it, because a reader takes a
    new word for a new thing.
- Cut filler ("it's worth noting", "in order to", "when it comes to"), puffery ("plays a
    vital role", "stands as a testament"), and closing summaries that restate what came
    before.
- Banned words: delve, foster, empower, streamline, facilitate, cutting-edge, seamless,
    multifaceted, nuanced, intricate, meticulous, paramount, transformative, elevate,
    embark, supercharge.

Comments and commits:

- Comment only what the code does not say: a decision a reader would not guess, or
    behavior a reader would not see from reading it.
- Keep a comment or commit body to a line or two. Cut the rationale to the sentence that
    stops the next reader from undoing the change.
- Comments describe the code as it stands. History ("used to", "the old code", the bug
    that prompted the change) goes in the commit message.

Reviews and reports:

- A code review follows `REVIEW.md`: what failure looks like here, what to skip, how to
    report, and how deep to go.
- Say which claims you checked against the source and which you infer.
- Reserve prose for what changes the conclusion. Minor issues go in a numbered list at
    the end.
