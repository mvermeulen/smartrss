---
name: create-release
description: Use when the SmartRSS project owner asks Claude Code to cut a release (feature vMAJOR.MINOR or fix vMAJOR.MINOR.PATCH). Gates on approved reviews, bumps the backend and frontend versions, turns CHANGELOG "Unreleased" into the release section with upgrade steps, opens and merges a release/vX.Y.Z PR with a merge commit, tags the merge, and publishes the GitHub release.
---

# Create Release (release manager: Claude Code)

**Claude Code** cuts releases, at the **project owner's** request. The owner chooses the version number and approves the release before it is tagged. **Antigravity** does not create releases. It keeps the `CHANGELOG.md` `## Unreleased` section current as part of each change ([development-process.md §4.2](../../../docs/development-process.md#42-docs-in-the-same-change-rule)).

Earlier releases to copy: `v1.0.1` (`569d4a5`), `v1.0.2` (`671e66f`), `v1.0.3` (`c4f7a94`), and the GitHub release notes for `v1.0.3` (`gh release view v1.0.3`).

## Steps

1. **Gate: everything unreleased must be approved.**
   - List the work since the last tag: `git describe --tags --abbrev=0`, then `git log --oneline <last-tag>..origin/main`.
   - Every milestone or bug-report fix in that range must have its review `Verified`, and its design must be `Implementation Approved` or its fixes `Approved` by the owner. Check this in `docs/README.md`.
   - If an item is still under review, stop and tell the owner which one.
   - Start from an up-to-date `main` with a clean tree (`git fetch`, `git status`). If the tree has someone else's uncommitted changes, for example Antigravity's `CHANGELOG.md` edits, ask the owner before you fold them into the release.
2. **Version.**
   - A fix release (`vX.Y.Z+1`) is the default when the changes are fixes, plus small additions that need no migration and no change to the client API.
   - If `## Unreleased` has a `### Requires minor release` section, a fix release is ruled out ([development-process.md §4.4](../../../docs/development-process.md#44-versioning--clientserver-compatibility): any client `X.Y.*` must work with any server `X.Y.*`). Also scan the commits for unflagged contract changes (API routes/schemas, `sync/`, `frontend/src/api`, Dexie schema, migrations) and raise them with the owner.
   - A feature release (`vX.Y+1`) is for a new milestone or capability, a migration, or a breaking change in configuration.
   - Recommend a version, but the **owner decides**.
3. **Branch.** Create `release/vX.Y.Z` from `main`.
4. **Bump the version** in every place it appears. The backend's `smartrss.__version__` (reported by `/api/v1/health`) and the frontend package must carry the same `MAJOR.MINOR.PATCH`:
   - `backend/pyproject.toml`;
   - `backend/src/smartrss/__init__.py`;
   - `backend/uv.lock` (the `smartrss` package entry);
   - `frontend/package.json`;
   - `frontend/package-lock.json` (two entries).

   Afterwards, `grep` for the old version string to catch anything missed.
5. **Update `CHANGELOG.md`.**
   - Rename `## Unreleased` to `## X.Y.Z — YYYY-MM-DD` and add a fresh, empty `## Unreleased` above it.
   - Add a one-line summary that says whether the release needs a migration, needs a configuration change, or changes the client.
   - Check each entry against the merged code and cite its review IDs. Don't invent entries.
   - Add `### Upgrading from <previous>`:
     1. `make backup`;
     2. `git pull` (or check out the tag), then `make up`, and the expected `/api/v1/health` version;
     3. `make doctor`;
     4. the client step (`make install-client API_ORIGIN=…`, then **Reload** on the banner) whenever the frontend changed. Say if it is optional.
     5. the check in the UI: open **System Health**. Its header should read `Client vX.Y.Z (<build-hash>) · Server vX.Y.Z` with no amber **Version mismatch** badge. If System Health was already open during the upgrade, click **Refresh** or switch away and back to the tab. A `(checked …)` / `(last seen …)` suffix means the shown server version is not fresh. On the server host, `docker compose exec api smartrss --version` prints the same version ([client-server-version-display.md](../../../docs/design/client-server-version-display.md)).
6. **Update the release-status lines:**
   - the `Current Phase` line in `AGENTS.md` (the latest release);
   - the status line at the top of the root `README.md`;
   - the Changelog row in `docs/README.md` (the version list and dates).
7. **Verify.**
   - Run `make check` and record its exit status, test counts, coverage and gates.
   - Run `make test-e2e`. If a failure is flaky, record its isolated-run rate rather than ignoring it.
   - Never run tests concurrently with `make check`: the test database is shared.
8. **Commit** as `Release vX.Y.Z: <summary>`. The body lists what moved, the files that were bumped, and the verification numbers.
9. **Get the owner's go-ahead.**
   - Show the owner the version, the changelog section and the verification results.
   - Push and open the PR (`release/vX.Y.Z` → `main`).
   - Merge with a **merge commit** (never squash or rebase) and delete the branch.
10. **Tag and publish.**
    - On the merge commit on `main`, create an annotated tag: `git tag -a vX.Y.Z -m "SmartRSS vX.Y.Z — <summary>"`, then `git push origin vX.Y.Z`.
    - Publish the GitHub release: `gh release create vX.Y.Z --title "SmartRSS vX.Y.Z — fix release" --notes-file <notes>`.
      - The notes are the changelog section with review links pinned to the tag (`blob/vX.Y.Z/...`).
      - End them with `**Full changelog:** https://github.com/mvermeulen/smartrss/compare/<prev>...vX.Y.Z`.
11. **Report to the owner:**
    - the tag, the release URL and the merge commit;
    - the upgrade steps for the deployments (`loveland` runs from this checkout; it keeps running the old build until `make up`).
    - if the owner asks you to upgrade a deployment, confirm the result with the System Health version line (the UI check in the upgrade steps above) and `smartrss --version`, not just `/api/v1/health`.
    - Don't upgrade a deployment unless the owner asks.
