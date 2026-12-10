# Build pipeline

## Picking crates: `.github/workflows/cronjob.yml`

Runs on main, one at a time (shared concurrency group). Jobs:

1. `free-builds` counts builds of `build-package.yml` in flight and the free
   slots (`BATCH_SIZE`), and waits when little of the `GITHUB_TOKEN` rate
   limit is left.
2. `popular-crates` downloads the crates.io popular-crates list into a
   parquet artifact.
3. `build-popular-package` runs `make trigger-all`, i.e.
   `cronjob_scripts/trigger_package_build.py`. Per target in
   `TARGET_ARCH_TO_BUILD_OS` (kept equal to `supported-targets`) it builds
   queues: `failed` (stats-server reports of `built-from-source`/`not-found`),
   `requested` (requested in the last day), `popular`. It walks the shuffled
   queues, skips versions already released, excluded or `unbuildable`, and
   dispatches up to `MAX_TRIGGERS` builds.

## The chain

The hourly schedule rarely fires. What keeps builds going is a chain: the
newest build of a batch ends with `next-build` in `build-package.yml`, which
dispatches `cronjob.yml` with `done_run` set (the run name holds it, see
`run-name`). Changes here must not start two chains or end the chain: a
cronjob run that fails before dispatching anything stalls builds until the
next scheduled run.

## Building: `.github/workflows/build-package.yml`

Dispatched on the `builds` branch, which only holds a wrapper
(`.github/builds-branch/build-package.yml`) that calls the real workflow on
main. This keeps the Actions caches crate code can write scoped to `builds`.
When the workflow's inputs change, the wrapper on `builds` must be updated by
hand (instructions in that file; `test.yml`'s Linter job warns on PRs and fails on main when it drifts).

Jobs:

- `build-popular-package`: `build-version.sh` in the per-OS sandbox, network
  off after the fetch phase, 90-minute step timeout (a step timeout fails and
  gets recorded; a job timeout is `cancelled` and does not).
- `sign-popular-package`: `signing` environment; checks the tarball with
  `.github/scripts/check-tarball.py`, then signs with minisign. Uses scripts
  from main, never from the build.
- `upload-popular-package`: creates/updates the release.
- `build-popular-package-failure`: runs `add-exclude.sh` on the
  `trigger/<target>` branch: one dated file per day listing failed crates
  (crates with `MAX_FAILURES` in 7 days are skipped) and the `unbuildable`
  list of `crate version` pairs that can never build (root-crate compile
  error, or the tarball was rejected at signing).
- `next-build`: continues the chain, see above.

## Testing changes

- `make check-cronjob-scripts` runs the Python unit tests
  (`cronjob_scripts/tests/`) and a smoke run.
- A maintainer can run the cronjob on a branch:
  `gh workflow run cronjob.yml --ref <branch>` (see the comment in
  `cronjob.yml`). Runs off main don't count builds in flight.
- `build-package.yml` changes: `selfbuild.yml` builds cargo-quickinstall
  itself through it (`build-package-test`; upload skipped, signing skipped
  on PRs).
- Sandbox image (`sandbox/Dockerfile`): Ubuntu LTS by numbered tag plus
  digest; Dependabot moves LTS versions only.
