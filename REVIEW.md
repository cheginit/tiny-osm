# Reviewing tiny-osm

For every reviewer of a change here, a person or an agent. Read `AGENTS.md` first, and
the `docs/design.md` entries the change touches.

## What failure looks like here

1. **A user gets banned.** A path sends a query to a mirror within 30 s of its 429,
    sends queries in parallel, retries without the round backoff, or drops the
    `tiny-osm` User-Agent, and the Overpass operators ban the caller's IP or the agent
    (D-02, D-06, D-07, D-08, L-02).
1. **The data lies.** A mirror's error page, ban notice, or truncated answer, or an
    Overture release folder that is partly uploaded or partly deleted, reaches the
    caller as a valid empty or partial `FeatureCollection`, or the tile merge drops or
    duplicates a feature (D-04, D-06, D-13, D-18, L-01, L-03).
1. **A boundary breaks.** `httpx2` imported outside `_transport.py`, pyarrow or shapely
    outside `_overture.py` or on the default import path, or a request at import time
    (D-03, D-11, D-18).
1. **The public surface moves silently.** A public name removed or renamed without a
    release that first raises a `DeprecationWarning`.
1. **A claim outruns its test.** A docstring or design-record sentence states behavior
    that no test pins.

## Out of scope

- `pixi.lock`, notebook outputs in `docs/examples/*.ipynb`, and generated docs pages.
- Anything the gate already enforces: ruff with `select = ["ALL"]`, pyright strict on
    `src/` and `docs/examples/`, mdformat, codespell, vulture.
- Accepted entries in `docs/design.md`. Challenge one only with evidence or a
    consequence the entry does not account for.

## How to report

- Each finding names the file and line, the input or state that triggers it, and what
    goes wrong. A guess from a name is no finding.
- Mark each finding verified (you read the code or ran a probe) or inferred.
- Tag each one important, nit, or pre-existing (present before this change). Report at
    most three nits.
- Report the class of a bug: when one site has it, list every site that does, so one fix
    round covers them.
- Open with the count, "N findings (I important, P pre-existing)", and say "No findings"
    when there are none.
- Close with what the review did not check: files skipped, tests not run, paths not
    executed.
- On a re-review, give a fixed or still-open verdict on each earlier finding first,
    review only the new diff, and repeat no finding already answered.

## Depth

Match the depth to what a missed bug would cost:

| Change touches                                                      | Review                                      |
| ------------------------------------------------------------------- | ------------------------------------------- |
| Only docs, `pixi.lock`, pre-commit revisions, or tests              | CI only                                     |
| Other code in `src/` or `scripts/`                                  | A review of the diff                        |
| `_transport.py`, the exports in `__init__.py`, `.github/workflows/` | A review of the whole project at the change |

After three review rounds on one change, stop and reconsider the approach before a
fourth.
