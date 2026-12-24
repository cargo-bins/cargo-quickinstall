# Linux sandbox

Packages for Linux targets are built in a Docker container made from the
[Dockerfile](Dockerfile) here. [build-version.sh](../build-version.sh) starts
it when `SANDBOX` is set, as the build job does. Why the build needs a
sandbox at all is in [SECURITY.md](../SECURITY.md).

## What the container keeps out

GitHub's runner user has passwordless sudo, and the runner holds a token that
can write Actions caches and artifacts of the run. With root, a build script
or proc macro could read that token out of the runner's memory. In the
container, the build:

- runs as the runner's uid, but with `--cap-drop=ALL` and
  `--security-opt=no-new-privileges`, so it can't become root;
- sees only the repository's scripts (read-only), a work directory and an
  output directory, and none of the runner's files or environment;
- has no network once the crate and its dependencies are downloaded.

The build job doesn't use a job-level `container:` instead: the runner would
mount the Docker socket and its working directories into that, and run
actions with the token inside it.

## Two runs per build

```mermaid
sequenceDiagram
    participant BV as build-version.sh<br/>(runner)
    participant Fetch as container<br/>PHASE=fetch
    participant Build as container<br/>PHASE=build, --network=none
    participant Out as /out

    BV->>BV: pull the published image,<br/>or build it before any crate code runs
    BV->>Fetch: docker run build-crate.sh
    Note over Fetch: cargo fetch the crate and everything it can<br/>depend on into CARGO_HOME. No crate code runs.
    Fetch-->>BV: exits
    BV->>Build: docker run build-crate.sh (same CARGO_HOME)
    Note over Build: cargo install --offline: build scripts<br/>and proc macros run here
    Build->>Out: CRATE-VERSION-TARGET.tar.gz
    Out->>BV: copy the tarball out,<br/>only if it is a regular file
```

Both runs use `docker run --rm`, so anything the build wrote outside the
work and output directories is gone afterwards, and every crate starts from
the same image.

## The image

The image is Ubuntu LTS (by numbered tag and digest) with:

- the build tools: clang, lld, cmake, nasm, perl, protoc and friends;
- Rust stable, with every Linux target in [supported-targets](../supported-targets);
- [cargo-zigbuild](https://github.com/rust-cross/cargo-zigbuild), which
  builds the `-gnu` targets against glibc 2.17;
- a static OpenSSL 3 and OpenSSL 4 for every Linux target, in
  `/opt/openssl/{3,4}/<target>`, built by [openssl/](openssl/build.rs) with
  `openssl-src`. Builds can't use the system's libraries, so without these
  every crate that needs OpenSSL but has no `vendored` feature would fail.
  [build-crate.sh](../build-crate.sh) picks 3 or 4 by the version of
  `openssl-sys` in the crate's lockfile;
- a static libseccomp and libcap-ng for every Linux target, built by
  [syslibs.sh](syslibs.sh), which crates such as virtiofsd link.

```mermaid
flowchart LR
    tag["image-tag.sh<br/>rust-&lt;stable date&gt;-&lt;hash of the inputs&gt;"]
    wf["sandbox-image.yml<br/>(main only, hourly)"]
    ghcr[("ghcr.io/cargo-bins/<br/>cargo-quickinstall-sandbox")]
    bv["build-version.sh"]

    tag --> wf
    wf -->|"build + push, if the tag is new"| ghcr
    tag --> bv
    ghcr -->|docker pull| bv
    bv -.->|"tag not published yet:<br/>docker build locally"| bv
```

[image-tag.sh](image-tag.sh) names the image after the date of the current
stable Rust release and a hash of every file the image is built from. So a
new Rust release, or a change to this folder, `supported-targets` or
`zigbuild-requirements.txt`, makes a new tag.
[sandbox-image.yml](../.github/workflows/sandbox-image.yml) is the only
workflow that pushes the image, and it runs no crate code. If the tag isn't
published yet (a pull request that changes the image, or a Rust release that
the schedule hasn't picked up yet), `build-version.sh` builds the image
itself, before any crate code runs.

The image is never kept in the Actions cache: crate code on other runners
could write to that cache, and poison it.

## Files

| File                         | What it does                                                           |
| ---------------------------- | ---------------------------------------------------------------------- |
| [Dockerfile](Dockerfile)     | the image, in one layer                                                |
| [image-tag.sh](image-tag.sh) | prints the toolchain and the image tag                                 |
| [openssl/](openssl/build.rs) | a build script that builds the static OpenSSLs for all targets at once |
| [syslibs.sh](syslibs.sh)     | builds the static libseccomp and libcap-ng                             |

Dependabot moves the base image from one Ubuntu LTS to the next, and keeps
`openssl-src` on its major versions.
