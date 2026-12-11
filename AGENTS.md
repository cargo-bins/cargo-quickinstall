# cargo-quickinstall

Prebuilt binaries for popular crates, published as GitHub releases of this
repo (`<crate>-<version>/<crate>-<version>-<target>.tar.gz`, minisign-signed,
key in `minisign.pub`). cargo-binstall uses them as a fallback. The
`cargo-quickinstall` client crate is a small downloader. User docs: README.md.

## Layout

- `cargo-quickinstall/`: the client crate (Rust). `stats-server/`: download stats
  server (separate cargo workspace, deployed to fly.io).
- `cronjob_scripts/`: Python (3.13) that picks crates and dispatches builds;
  `trigger_package_build.py` is the entry point (`trigger-package-build`).
- `build-version.sh` -> `build-crate.sh` (fetch phase, then offline build phase)
  inside a sandbox: `sandbox/` (Linux container), `macos-sandbox/`
  (sandbox-exec), `windows-sandbox/` (AppContainer; keep `build-crate.ps1` in
  step with `build-crate.sh`).
- `supported-targets`: the target list (`TARGET_ARCH_TO_BUILD_OS` in
  `cronjob_scripts/architectures.py` repeats it, a test keeps them in sync).
  `add-exclude.sh`: records failures.

How the build pipeline works (cronjob chain, `builds` branch, `trigger/*`
branches, signing): [.claude/docs/pipeline.md](.claude/docs/pipeline.md).

## Commands

- Rust: `cargo fmt --check`, `cargo clippy --all-targets --all-features --no-deps -- -D warnings`
  (also in `stats-server/`), `cargo test`.
- Python: `make check-cronjob-scripts` (ruff format/check, `unittest`, smoke runs;
  the last downloads the crates.io db dump); `make fmt` formats Rust and Python.
- Shell: `shellcheck *.sh` and `shfmt --diff *.sh`.
- Workflows are audited by zizmor in CI: pin actions by SHA, least
  `permissions:`, `persist-credentials: false` unless the job pushes.

## Rules

- Simplicity wins: small diffs, as few places as possible, no speculative knobs.
- No new hardcoded target lists (beyond `supported-targets`, `architectures.py`
  and the `selfbuild.yml` matrix), no per-crate or per-target memory. Skipping
  a crate must be reason-based (e.g. the `unbuildable` list), never count-based
  across targets.
- Build jobs run untrusted crate code: never give them secrets or a writable
  token, keep the network off during the build phase, and don't trust their
  outputs in later jobs (signing re-checks the tarball).
- Every API call counts: builds and the cronjob share the `GITHUB_TOKEN` limit
  (1000 requests/hour). Runners (concurrent jobs, macOS especially) are shared
  across the cargo-bins org. No workarounds for GitHub runner shortages (keep `macos-latest`).
- Prefer a Rust crate over building C libraries; keep prebuilt dependencies.
- Never print or log tokens or the signing key.
- PR descriptions: `Closes #N` / `Fixes #N`, one keyword per issue.

Reviews (quality bar, tone, GitHub workflow): [.claude/docs/review.md](.claude/docs/review.md).
