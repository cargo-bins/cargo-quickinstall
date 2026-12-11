# The `cargo-quickinstall` client

This is the crate that `cargo install cargo-quickinstall` installs. How to
use it is in the [main README](../README.md), which is also the crate's
README on crates.io. This page is about how it works.

It is a small program on purpose: `cargo install cargo-quickinstall` should
be quick, so it has very few dependencies, and shells out to `curl`, `tar`
and `cargo-binstall` to do the actual work.

## What `cargo quickinstall ripgrep` does

By default it hands over to [cargo-binstall](https://github.com/cargo-bins/cargo-binstall),
installing that first if needed. With `--no-binstall` it downloads the
package itself with `curl | tar`.

```mermaid
flowchart TB
    start["cargo quickinstall CRATE"] --> mode{"--no-binstall?"}

    mode -->|no| has{"cargo-binstall 0.17+<br/>installed?"}
    has -->|yes| run["cargo binstall --no-confirm --no-symlinks CRATE"]
    has -->|no| dl["download cargo-binstall from its own<br/>GitHub releases (or quickinstall's, on 404)"]
    dl --> boot["cargo binstall --force cargo-binstall<br/>(so that cargo uninstall knows about it)"]
    boot --> run

    mode -->|yes| ver["latest version from crates.io<br/>(unless CRATE@VERSION)"]
    ver --> curl["curl | tar the package from this repo's<br/>GitHub releases into ~/.cargo/bin"]
    curl -->|found| ok(["installed-from-tarball"])
    curl -->|404| fb{"--no-fallback?"}
    fb -->|no| ci["cargo install CRATE"]
    fb -->|yes| err(["error"])
    ok & ci & err --> report["report the result to the stats server,<br/>in the background"]
```

In the cargo-binstall mode, cargo-binstall looks for the package in this
repository's releases, checks its signature, and reports the install to the
stats server itself (unless its telemetry is turned off). Unless `--try-upstream` is given, it skips the crate's
own release binaries, and with `--no-fallback` it doesn't fall back to
`cargo install`. The one exception is the first run, which installs
cargo-binstall itself: that one always allows upstream releases, never falls
back to `cargo install`, and passes `--force`.

`--dry-run` prints the commands instead of running them, which is handy for
pasting a `curl | tar` line into a CI pipeline. That line does no
signature check.

## Where packages are

```
https://github.com/cargo-bins/cargo-quickinstall/releases/download/CRATE-VERSION/CRATE-VERSION-TARGET.tar.gz
```

Each tarball holds the crate's binaries, with no directories, ready to be
untarred into `~/.cargo/bin`. The client also tries an older layout, with
one release per target, which only very old packages use.

## The stats report

After a `curl | tar` install, the client starts a `curl` that posts the
crate, version, target, its own version and the outcome to the
[stats server](../stats-server/README.md), and doesn't wait for it. A
`built-from-source` report is what gets a missing package built soon, see
[cronjob_scripts](../cronjob_scripts/README.md).

## Files

| File                                                                                   | What it does                                                         |
| -------------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| [src/main.rs](src/main.rs)                                                             | the two modes above                                                  |
| [src/args.rs](src/args.rs)                                                             | command line parsing and `--help`                                    |
| [src/lib.rs](src/lib.rs)                                                               | downloads, `curl`/`tar` commands, target detection, the stats report |
| [src/install_error.rs](src/install_error.rs)                                           | errors, and the status each one reports                              |
| [src/command_ext.rs](src/command_ext.rs)                                               | running commands, checking their exit status, printing them          |
| [src/json_value_ext.rs](src/json_value_ext.rs)                                         | reading values out of crates.io's JSON                               |
| [src/utils.rs](src/utils.rs)                                                           | small helpers, such as finding `~/.cargo/bin`                        |
| [tests/](tests/integration_tests.rs)                                                   | integration tests, which install real packages                       |
| [build.rs](build.rs), [manifest.rc](manifest.rc), [windows.manifest](windows.manifest) | embed a Windows manifest in the executable                           |

Releases are made by [release-plz](../.github/workflows/release-plz.yml),
which then starts builds of the new version's packages.
