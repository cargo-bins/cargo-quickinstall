# cargo-quickinstall security

This is how `cargo-quickinstall` builds the packages it publishes, what you
have to trust when you install one, and what a malicious crate can and cannot
do to the build. It started out as the "Security and Trust" part of
[a blog post](https://alsuren.github.io/2022/07/10/cargo-quickinstall.html)
about how the project came to be.

## Reporting a vulnerability

Please report security problems privately, through
[GitHub's private vulnerability reporting](https://github.com/cargo-bins/cargo-quickinstall/security/advisories/new),
rather than in a public issue. If you think a published package was tampered
with, say which release and target.

## Trust model

The trust model is:

1. You trust the author of the crate that you asked for, and its dependencies.
2. You trust the cargo-quickinstall maintainers to be acting in good faith,
   and to have configured GitHub Actions and GitHub Releases correctly, and
   our sandboxing to be adequate.
3. You trust GitHub not to replace everyone's released binaries with
   cryptomalware, and crates.io to serve the crates that their authors
   published.

This means that (assuming that you trust `cargo-quickinstall`, and that our
sandboxing is solid) by running `cargo quickinstall $CRATE`, you're not forced
to trust anyone that you're not already trusting by running
`cargo install $CRATE`.

`cargo-quickinstall` does not trust the author of **any** package on
crates.io. As soon as we have run the crate's `build.rs` or any proc macros,
we must treat the build box as compromised. There is some gymnastics involved
in achieving this, so bear with me.

```mermaid
flowchart LR
    author["Crate author"] -->|publishes| cratesio["crates.io"]
    cratesio -->|source| build["Build job<br/>(untrusted from here on)"]
    build -->|tarball| sign["Sign job<br/>(holds the signing key)"]
    sign -->|tarball + .sig| releases["GitHub Releases"]
    releases --> binstall["cargo-binstall<br/>(checks the signature)"]
    releases --> client["cargo-quickinstall client<br/>(curl | tar, no check)"]
```

## GitHub Actions gymnastics

The [cronjob](.github/workflows/cronjob.yml) works out which crates need to be
built next for each target, and which runner OS each one needs to be built
on. It starts the build workflow,
[`build-package.yml`](.github/workflows/build-package.yml), once for each of
them, with `$CRATE`, `$VERSION`, `$TARGET_ARCH` and `$BUILD_OS` as inputs.
[.github/workflows/README.md](.github/workflows/README.md) describes how the
cronjob and the builds keep each other going.

Every build runs as one workflow run with several jobs, and only the build
job runs crate code. Each of the other jobs gets only the permissions it
needs, and none of them trusts what the build job made any more than it has
to:

```mermaid
sequenceDiagram
    participant Cron as Cronjob (main)
    participant Build as Build job<br/>permissions: {}
    participant Sign as Sign job<br/>signing key
    participant Upload as Upload job<br/>contents: write
    participant Fail as Failure job<br/>contents: write
    participant Next as next-build job<br/>actions: write

    Cron->>Build: dispatch build-package.yml on the builds branch
    Note over Build: fetch phase: download the crate and its<br/>dependencies, run no crate code
    Note over Build: build phase: cargo install in a sandbox<br/>without network
    Build->>Sign: tarball, as a run artifact
    Build->>Upload: tarball, as a run artifact
    Note over Sign: check-tarball.py from main,<br/>then minisign
    Sign->>Upload: signature, as a run artifact
    Upload->>Upload: tag + GitHub release,<br/>upload tarball and .sig
    Build--)Fail: build failed
    Sign--)Fail: tarball rejected
    Fail->>Fail: record it on the trigger/<target> branch
    Next->>Cron: start the next batch
```

### The build job

The build job gets [`permissions: {}`](https://github.com/cargo-bins/cargo-quickinstall/pull/86),
so its `GITHUB_TOKEN` can't do anything, and it checks out the repository
without keeping any credentials. It runs [build-version.sh](build-version.sh),
which essentially runs `cargo install $CRATE` and tars up the resulting
binaries, and then uses `actions/upload-artifact` to upload the tarball with a
known filename, so that it is available to the other jobs in the same run.

That is not the end of it. The runner itself still holds a token that can
write Actions caches and artifacts of the run, and the runner user can become
root (or is an administrator, on Windows). So the crate is built in a
sandbox, as a user that can't reach the runner's credentials:

| Runner  | Sandbox                                                          | Docs                                          |
| ------- | ---------------------------------------------------------------- | --------------------------------------------- |
| Linux   | a Docker container, as an unprivileged user with no capabilities | [sandbox/](sandbox/README.md)                 |
| macOS   | a new user for every build, under a `sandbox-exec` profile       | [macos-sandbox/](macos-sandbox/README.md)     |
| Windows | a new local user, inside an AppContainer                         | [windows-sandbox/](windows-sandbox/README.md) |

Each sandbox runs [build-crate.sh](build-crate.sh) twice (on Windows, its
counterpart `build-crate.ps1`). The fetch phase downloads the crate and
everything it can depend on, and runs no crate code. The build phase, which
runs the crate's build scripts and proc macros, gets no network at all. Only
the tarball comes back out of the sandbox, and only if it is a regular file,
so that a symlink can't make the upload pick up anything else.

### The `builds` branch

Any job can write Actions caches in the scope of the branch its run is on,
and a later job that restores one of those caches runs whatever is in it. So
the cronjob dispatches the builds on the `builds` branch, which only holds a
[small wrapper](.github/builds-branch/build-package.yml) that calls the real
workflow on main. If crate code ever got hold of the runner's token, the only
caches it could write would be scoped to `builds`, and nothing restores
those.

Some crates still build on main, on every push there, in
[selfbuild.yml](.github/workflows/selfbuild.yml): b3sum, ripgrep and
cargo-quickinstall in the sandboxes, to test them, and cargo-quickinstall
(or, failing that, sensei) installed with `cargo quickinstall` itself, which
can fall back to building from source outside a sandbox. So on main, the
jobs that can write to the repository, start workflows or sign restore no
caches at all.

### Signing

Once the builder is finished, we throw it in the bin, and the Sign job picks
up the tarball on a fresh `ubuntu-latest` runner. It is the only job of a
build that gets the minisign key, and the only code from the repository that
it runs is [check-tarball.py](.github/scripts/check-tarball.py), taken from
main, never from the branch being built. That script only lets through plain
files with plain names that aren't one of rustup's proxies (`cargo`, `rustc`,
...), because clients untar the package straight into `~/.cargo/bin`. Then the
job signs the tarball with `minisign -S`, which puts the file name in the
signed trusted comment.

The one-off [repack-v7.yml](.github/workflows/repack-v7.yml), which rewrites
old packages, has a Sign job of its own that works the same way.

The Upload job then creates the `$CRATE-$VERSION` tag and release, and uploads
the tarball and its `.sig`. It runs no crate code, and it treats the tarball
as an opaque file.

[cargo-binstall](https://github.com/cargo-bins/cargo-binstall) checks the
signature against its built-in copy of the key in [minisign.pub](minisign.pub).
Since 1.28.0 it also checks that the file name in the trusted comment is the
one it asked for, so a signature for a different crate, version or target
doesn't pass. Packages built before
September 2023 have no signature, and by default cargo-binstall installs an
unsigned package without checking it: pass `--only-signed` to refuse those.
The `cargo-quickinstall` client itself does not check signatures.

### What a malicious crate can do

By doing this whole dance, we ensure that a malicious crate author can only
poison the tarball of their own crate, or of any crates that depend on their
crate. If you run `cargo install $CRATE` then you already trust every crate
in `$CRATE`'s dependency tree, and you already trust GitHub for the crates.io
index. So you're not forced to trust anyone that you're not already trusting
by running `cargo install $CRATE`.

A crate can also make its own build fail. The failure job records that on
the `trigger/<target>` branch, which only ever names the crate that was being
built. It also reads the build log, which is the crate's own output, so it
only looks for a compile error in that crate's own source in there, and only
ever marks that one version as unbuildable.

There are probably holes in this logic. `cargo-quickinstall` has never had a
formal audit. If you find one, please report it as described
[above](#reporting-a-vulnerability).

## History

The first builders ran with the default `GITHUB_TOKEN`, which could write to
the repository. When pair-reviewing the original blog post in July 2022,
[@alecmocatta](https://github.com/alecmocatta) pointed alsuren to a
[GitHub security article](https://securitylab.github.com/research/github-actions-preventing-pwn-requests/)
on the matter: it is sensible to assume that the runner for the build is a
VM that contains both the untrusted code and an orchestration process that
has access to the `GITHUB_TOKEN` for the whole build, and not to trust any
isolation boundary that's less strong than full-on VM isolation. That led to
[an excessively complicated scheme](https://github.com/cargo-bins/cargo-quickinstall/issues/49),
and then to
[a single line](https://github.com/cargo-bins/cargo-quickinstall/pull/86/files)
that took all permissions away from the build job's token. alsuren found no
way for a malicious crate to extract the token and use it to do anything, and
had no reason to believe that anyone else had, so the packages built before
that were kept.

Since then, the signing key moved into a job of its own, the builds moved to
the `builds` branch and into the sandboxes above, and the build phase lost its
network.
