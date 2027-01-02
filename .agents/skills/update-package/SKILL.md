---
name: update-package
description: Update this package's locked dependencies, pre-commit hooks, and GitHub Actions versions, then land the change. `pixi update` refreshes pixi.lock, `pixi r pcupdate` moves the hook revisions, outdated action pins in the workflows get bumped, the full gate from AGENTS.md runs with the dependency audit and the network tests, findings the newer tools raise get fixed at their cause, and the change goes in through a PR merged once CI passes. Use when asked to update dependencies, refresh or bump the lock file, update the pre-commit hooks, bump the CI actions, or run /update-package.
---

# Update dependencies, hooks, and CI actions

Asking for this skill is the go-ahead to push the branch, open the PR, and merge it once
CI passes, for a contributor allowed to merge; anyone else stops at the open PR and asks
a maintainer. It covers nothing else: no tag, no release, no force-push, no change to
repository settings, and no merge while a required check is red or pending.

`$SCRATCH` below is a scratch directory outside the repository.

## 1. Preflight

Stop at the first failure and report it. The tree must be clean and match `origin/main`,
since the PR has to hold the update and nothing else:

```bash
git fetch -q origin
DEF=$(git symbolic-ref --short refs/remotes/origin/HEAD | sed 's#^origin/##')
test "$(git branch --show-current)" = "$DEF" &&
  test -z "$(git status --porcelain)" &&
  test "$(git rev-parse HEAD)" = "$(git rev-parse "origin/$DEF")"
```

Then branch, following the `<type>/<short-description>` rule in AGENTS.md:
`B=chore/update-deps-$(date +%F); git switch -c "$B"`, adding `-2` for a second run the
same day.

## 2. Update

```bash
pixi update --json >| "$SCRATCH/pixi-update.json"
pixi r pcupdate >| "$SCRATCH/pcupdate.log" 2>&1
pixi r -e dev python .agents/skills/update-package/summarize.py "$SCRATCH/pixi-update.json"
```

The script prints one Markdown row per change (package, before, after, environments) and
the change count on stderr; a report with no changes prints `0 package changes`. A row
with the same version on both sides is a build-string change. The hook log names each
hook that moved (`updating v0.16.10 -> v0.17.1`). Mark the changes to the runtime
dependencies, `[project] dependencies` in `pyproject.toml` (`httpx2`), since reviewers
read those first.

Then compare every action pin under `.github` with its latest release:

```bash
grep -rhoE 'uses: +[^ @]+/[^ @]+@[^ ]+( +# *[^ ]+)?' .github | sed -E 's/uses: +//; s/ +# */ /' |
  sort -u | while read -r pin have; do
    repo=$(cut -d@ -f1 <<< "$pin" | cut -d/ -f1,2)
    tag=$(gh release view -R "$repo" --json tagName --jq .tagName) || { echo "NO RELEASE $pin"; continue; }
    read -r type new <<< "$(gh api "repos/$repo/git/ref/tags/$tag" --jq '.object | "\(.type) \(.sha)"')"
    [ "$type" = tag ] && new=$(gh api "repos/$repo/git/tags/$new" --jq .object.sha)
    [[ $new =~ ^[0-9a-f]{40}$ ]] || { echo "UNRESOLVED $pin $tag"; continue; }
    [ "${pin#*@}" = "$new" ] && state=current || state=BUMP
    echo "$state $repo $have -> $tag $new"
  done
```

It prints one line per distinct pin, with the tag's commit SHA. Look up a `NO RELEASE`
or `UNRESOLVED` pin by hand.

- Bump each `BUMP` line in every workflow that uses it, the SHA and the version comment
    together. Skip a line whose latest release is older than the pin, such as a patch to
    an earlier major. Bump `upload-artifact` and `download-artifact` together.
- Read the release notes first (`gh release view <tag> -R <repo>`). A renamed or removed
    input that a workflow sets changes in the same commit.
- Move `pixi-version` in every workflow to at least the pixi that wrote the lock
    (`pixi --version`), since Dependabot does not bump it.
- Name what the PR's own checks leave unrun: `release.yml` runs on version tags,
    `network.yml` weekly or by hand, and the docs `deploy` job on `main`. The
    `no changelog` label also skips the `News fragment` job, the one place a PR runs
    `setup-uv`.
- List the open Dependabot PRs the bump replaces (`gh pr list --author app/dependabot`);
    Dependabot closes them after the merge.

When `pixi.lock`, `.pre-commit-config.yaml`, and the workflows are all unchanged, report
that, delete the branch, and stop.

## 3. Gate

Delete `.coverage` and any `.coverage.*` files first, since coverage accumulates across
runs (AGENTS.md, Gotchas). Then run, each to a clean exit:

```bash
pixi r lint && pixi r typecheck && pixi r -e test312 test && pixi r -e test315 test &&
  pixi r docs && pixi r audit
```

- Lint runs the new hook versions over every file. When a formatter rewrites files, run
    lint once more and keep the rewrite for its own commit.
- The docs build and the audit belong here even with no change under `docs/`: a new
    zensical or mkdocstrings can break the build, and a new resolution can pull in an
    advisory.
- When a runtime dependency moved, also run `pixi r -e test315 test-network`, following
    the `live-api` skill. The offline tests mock the wire that `httpx2` drives, so they
    cannot see a change in it.

## 4. Fix what the new versions raise

Fix each finding at its cause. Never silence one to pass: no new ignore, no lowered
strictness in `pyproject.toml`, no skipped or loosened test, and no package pinned back
without the maintainer's yes. A finding that needs a design call, or a package whose new
version breaks something with no small fix, goes to the maintainer with the failing
output and the options: fix it, pin an upper bound, or hold the package out by updating
the others by name (`pixi update <pkg> ...`). A fix that makes or reverses a design
decision updates `docs/design.md` in the same change.

## 5. Commit

One commit per concern, staged by path, each chained to the gate with nothing between
the gate and `&&`:

1. `chore: update pixi.lock`, the body giving the change count and the runtime changes;
1. `chore: update pre-commit hooks`, the body naming each hook's new revision;
1. `ci: bump <actions>`, the body naming each action's and pixi's new version;
1. a formatter rewrite from the new hooks: `style: apply <tool> <version> formatting`;
1. each fix, as `fix:` or `refactor:`, naming what the new version changed.

Check each with `git show --stat HEAD` before making the next.

## 6. Pull request and merge

Push the branch and open the PR from `.github/pull_request_template.md`, with the
`no changelog` label: the runtime changes, the hook revisions, the action versions, the
full table in a collapsed `<details>` block, and the gate results, network tests and
audit included. With no issue to close, say so on the body's first line in place of
`Closes #`.

Wait for CI without a polling loop where your agent's environment forbids one; in a
plain terminal, `gh pr checks <n> --watch --fail-fast` blocks until the checks finish.
The ruleset on `main` requires the Linux and Windows `Test (<environment>, <runner>)`
and `Install dev (<runner>)` jobs, `typecheck`, `lint`, and `build`.
`Test (test315, macos-latest)` runs but is not required, since macOS arm64 runners are
often unavailable; read its result before merging. When GitHub cancels it because no
runner was free, as its annotation says, the PR stays UNSTABLE: tell the maintainer, and
merge without it only on their yes. A red check is fixed on the branch and pushed, back
through steps 3 to 5.

Merge only when every required check passes and the PR reads CLEAN, or the maintainer
agreed to go without the macOS job, with a rebase merge: `gh pr merge <n> --rebase`.
Record the branch tip first (`TIP=$(git rev-parse "$B")`), then:

```bash
git fetch -q origin
test "$(git rev-parse "origin/$DEF^{tree}")" = "$(git rev-parse "$TIP^{tree}")" &&
  git switch -q "$DEF" && git merge -q --ff-only "origin/$DEF" && git branch -D "$B"
```

A tree mismatch means `main` moved during the merge: report it and keep the local
branch. Report the PR, the merged commit, and the notable changes in a few lines.

## Pre-flight before the merge

Answer in writing: the branch holds only the update and its fixes; every action pin
printed `current` on the final tree or has a stated reason; every gate step passed on
the final tree, the docs build and the audit included; the network tests ran if a
runtime dependency moved; no finding was silenced; the runtime changes are named in the
PR; every required check passed, and the PR is CLEAN or the maintainer agreed to go
without the macOS job.
