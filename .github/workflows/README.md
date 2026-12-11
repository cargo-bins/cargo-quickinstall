# Workflows

Everything that builds and publishes packages runs on GitHub Actions. This
page covers the workflows here and the rest of `.github/`. For why the build
is split up the way it is, read [SECURITY.md](../../SECURITY.md) first.

| Workflow                                                   | When                                   | What it does                                                                                    |
| ---------------------------------------------------------- | -------------------------------------- | ----------------------------------------------------------------------------------------------- |
| [cronjob.yml](cronjob.yml)                                 | hourly, and after each batch of builds | picks the crates to build next and starts their builds                                          |
| [build-package.yml](build-package.yml)                     | started by the cronjob                 | builds one crate version for one target, signs it and uploads it                                |
| [sandbox-image.yml](sandbox-image.yml)                     | hourly, and when its inputs change     | publishes the Docker image that Linux targets build in                                          |
| [selfbuild.yml](selfbuild.yml)                             | pull requests, merge queue, main       | installs the client with itself, and test-builds packages in the sandboxes                      |
| [test.yml](test.yml)                                       | pull requests, merge queue, main       | lints (Rust, Python, shell) and runs the tests                                                  |
| [zizmor.yml](zizmor.yml)                                   | changes to `.github/`, merge queue     | audits the workflows with [zizmor](https://docs.zizmor.sh)                                      |
| [release-plz.yml](release-plz.yml)                         | pushes to main                         | releases the client to crates.io, then builds its packages                                      |
| [deploy-stats-server.yml](deploy-stats-server.yml)         | changes to `stats-server/` on main     | deploys the [stats server](../../stats-server/README.md) to fly.io                              |
| [upgrade-transitive-deps.yml](upgrade-transitive-deps.yml) | weekly                                 | runs `cargo update` and opens a PR                                                              |
| [repack-v7.yml](repack-v7.yml)                             | hourly, while `REPACK_V7` is `on`      | one-off: deletes unused old packages, rewrites the other V7 tarballs as ustar and re-signs them |

## The build pipeline

```mermaid
flowchart TB
    stats[("stats server<br/>what people installed")]
    cratesio[("crates.io<br/>popular crates, latest versions")]
    cron["cronjob.yml on main"]
    wrapper["build-package.yml on builds<br/>(a wrapper)"]
    real["build-package.yml on main<br/>(the real workflow)"]
    releases[("GitHub Releases")]
    trig[("trigger/&lt;target&gt; branches<br/>failed crates, unbuildable versions")]

    stats --> cron
    cratesio --> cron
    cron -->|gh workflow run| wrapper
    wrapper -->|calls| real
    real -->|tarball + .sig| releases
    real -->|failures| trig
    real -.->|"next-build: start the next batch"| cron
    releases -.->|already built| cron
    trig -.->|what to skip| cron
```

### Picking crates: `cronjob.yml`

The cronjob runs on main, one run at a time. It has three jobs:

1. **Count free build slots** looks at the builds in flight. When none newer
   than the build that started this run is still going, it frees up a batch
   of 3. If little of the hourly `GITHUB_TOKEN` rate limit is left, it waits
   for the reset.
2. **Get popular crates** downloads the crates.io database dump and keeps
   the binary crates with over 200,000 downloads. It is the only job here that
   restores a cache, and it holds no write token.
3. **Build** runs `make trigger-all`, which runs
   [trigger_package_build.py](../../cronjob_scripts/README.md) and starts up
   to that many builds.

### The chain of batches

GitHub fires the hourly schedule only a few times a day. What keeps the
builds going is a chain: the newest build of a batch starts the cronjob when
it ends, and that run starts the next batch.

```mermaid
sequenceDiagram
    participant Cron as cronjob.yml
    participant B1 as build A
    participant B2 as build B
    participant B3 as build C (newest)

    Cron->>B1: start
    Cron->>B2: start
    Cron->>B3: start
    B1-->>B1: ends, a newer build is in flight: does nothing
    B2-->>B2: ends, a newer build is in flight: does nothing
    B3->>Cron: ends, newest: dispatch with done_run=C
    Note over Cron: counts only builds newer than C,<br/>finds none, starts the next batch
```

The run name of the cronjob holds `done_run` ("Cronjob after 123"), so that
a build can see which runs will count it and which won't. Two rules keep the
chain to exactly one:

- A build only starts the cronjob when no newer build, and no cronjob run
  that would not count it, is in flight.
- A run without `done_run` (from the schedule, or started by hand) always
  starts a batch. That restarts the chain behind a build that hangs, and the
  older builds then see the newer batch and stay quiet.

To stop the builds, disable `cronjob.yml`.

### Building: `build-package.yml`

The cronjob dispatches this workflow on the `builds` branch. That branch
holds only [a wrapper](../builds-branch/build-package.yml) that calls the real
workflow on main, so that any Actions cache the build could write is scoped
to `builds`, and nothing restores those. The wrapper is copied to `builds` by
hand, and `test.yml` checks that the copy hasn't drifted.

```mermaid
flowchart LR
    build["build-popular-package<br/>permissions: {}<br/>runs crate code in a sandbox"]
    sign["Sign<br/>signing environment<br/>check-tarball.py + minisign"]
    upload["Upload<br/>tag, release, assets"]
    fail["build-popular-package-failure<br/>records the failure"]
    next["next-build<br/>starts the cronjob"]

    build -->|tarball| sign
    sign -->|signature| upload
    build -.->|on failure| fail
    sign -.->|tarball rejected| fail
    build & sign & upload & fail --> next
```

- **build-popular-package** runs [build-version.sh](../../build-version.sh)
  in the sandbox for the runner's OS, with a 90-minute timeout. If the
  release already has this tarball, it builds nothing, and the Upload job
  cancels the run.
- **Sign** checks the tarball with
  [check-tarball.py](../scripts/check-tarball.py), taken from main, and signs
  it with minisign. It is the only job of a build that gets the key.
- **Upload** creates the `$CRATE-$VERSION` tag and release, if no other
  target's build did, and uploads the tarball and its `.sig`.
- **build-popular-package-failure** runs
  [add-exclude.sh](../../add-exclude.sh) on the `trigger/<target>` branch. It
  appends the crate to that day's file, and, when the build failed on a
  compile error in the crate's own source or the Sign job rejected the
  tarball, adds the version to `unbuildable`.
- **next-build** continues the chain, see above. It is a job of its own, so
  that crate code never sees a token that can start workflows.

### What the cronjob reads from `trigger/<target>`

Each target has an orphan branch `trigger/<target>` that only holds state:

```mermaid
flowchart LR
    fail["failed build"] -->|add-exclude.sh| day["YY-MM-DD<br/>one crate per line"]
    fail -->|"compile error in its own source,<br/>or tarball rejected"| unb["unbuildable<br/>crate version"]
    day -->|"2 failures in the last 7 files:<br/>skip the crate"| cron["trigger_package_build.py"]
    unb -->|"skip that version for good"| cron
```

## Testing changes

- `selfbuild.yml` builds a crate with C code through `build-version.sh` for
  every target, in the sandboxes, and runs `check-tarball.py` on the result.
  It also runs `build-package.yml` from the pull request for
  cargo-quickinstall on x86_64 Linux, with the upload skipped, and signing
  skipped outside main.
- A maintainer can run the cronjob on a branch with
  `gh workflow run cronjob.yml --ref <branch>`. It dispatches its builds on
  that branch, and doesn't count builds in flight.
- `test.yml` runs `make check-cronjob-scripts` for the Python code.

## The rest of `.github/`

| Path                                                                     | What it is                                                                                  |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------- |
| [builds-branch/](../builds-branch/build-package.yml)                     | the wrapper that is the whole `builds` branch, kept here so that changes to it get reviewed |
| [scripts/check-tarball.py](../scripts/check-tarball.py)                  | the Sign job's check: plain files with plain names, one ustar header each                   |
| [scripts/repack-v7.py](../scripts/repack-v7.py)                          | used by `repack-v7.yml` only, and deleted with it                                           |
| [actions/cronjob-setup](../actions/cronjob-setup/action.yml)             | sets up Python and restores the cached crates.io popular crates list                        |
| [actions/cache-cargo-install](../actions/cache-cargo-install/action.yml) | caches the target directory for `selfbuild.yml`                                             |
| [dependabot.yml](../dependabot.yml)                                      | keeps actions, Rust and Python dependencies and the sandbox base image up to date           |
| [zizmor.yml](../zizmor.yml)                                              | zizmor's configuration                                                                      |

Every action from outside this repository is pinned by commit SHA, and every
job gets only the `permissions:` it needs.
