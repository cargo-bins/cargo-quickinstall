#!/bin/bash
set -euxo pipefail

GLIBC_VERSION="${GLIBC_VERSION:-2.17}"

cd "$(dirname "$0")"

CRATE=${1?"USAGE: $0 CRATE"}
date

# FIXME: make a signal handler that cleans this up if we exit early.
if [ ! -d "${TEMPDIR:-}" ]; then
    TEMPDIR="$(mktemp -d)"
fi

# see crawler policy: https://crates.io/policies
curl_slowly() {
    sleep 1 && curl --user-agent "cargo-quickinstall build pipeline (alsuren@gmail.com)" "$@"
}

REPO="$(./get-repo.sh)"

if [ "${ALWAYS_BUILD:-}" != 1 ] && curl_slowly --fail -IL --output /dev/null "${REPO}/releases/download/${CRATE}-${VERSION}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"; then
    echo "${CRATE}/${VERSION}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz already uploaded. Skipping."
    exit 0
fi

if [[ "$TARGET_ARCH" == *"-linux-gnu"* ]]; then
    CARGO_TARGET_ARCH="${TARGET_ARCH}.${GLIBC_VERSION}"
fi

export CRATE VERSION TARGET_ARCH CARGO_TARGET_ARCH

# Runs build-crate.sh in a container (sandbox/Dockerfile).
#
# On GitHub's runners, the runner user has passwordless sudo. With root, a
# build script or proc macro could read the job's runtime token out of the
# runner's memory, and with that token write caches that other workflows on
# the same branch restore, or replace artifacts of this run. Inside the
# container it sees only the scripts and the output directory, and the token
# is never there.
#
# It runs twice: build-crate.sh's fetch phase downloads the crate and its
# dependencies, and runs no crate code, and then its build phase, which does,
# runs without network, from what the first left in the shared CARGO_HOME.
#
# In the build phase, every rustc and build script gets a sandbox of its own,
# in which it can only write its own output, see sandbox/unitd/lib.rs. A
# daemon in a second container creates those, so that cargo's container needs
# no more permissions for it. The daemon's has no capabilities either, but may
# create user namespaces.
#
# Do not use a job-level `container:` instead: the runner mounts the docker
# socket and its working directories into it, and runs actions with the
# runtime token inside it.
build_in_container() {
    local ids image toolchain tag out work run tarball
    tarball="${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"
    out="$(mktemp -d)"
    work="$(mktemp -d)"
    run="$(mktemp -d)"
    mkdir "$work/home" "$work/tmp"

    # Use the image that .github/workflows/sandbox-image.yml published for
    # these inputs and the current stable Rust. Only that workflow can push
    # to it: the build jobs have no token that could.
    ids="$(sandbox/image-tag.sh)"
    read -r toolchain tag <<<"$ids"
    image="${SANDBOX_IMAGE:-ghcr.io/cargo-bins/cargo-quickinstall-sandbox}:$tag"
    if ! docker pull --quiet "$image"; then
        # Not published yet: the inputs changed on this branch, or a new
        # Rust was released within the hour. Build it here, before any crate
        # code runs, so nothing untrusted can have touched it.
        echo "::notice::$image is not published, building it here"
        image=quickinstall-sandbox
        docker build --pull --build-arg RUST_TOOLCHAIN="$toolchain" \
            --tag "$image" --file sandbox/Dockerfile .
    fi

    local flags=(
        --init
        --user "$(id -u):$(id -g)"
        --cap-drop=ALL
        --security-opt=no-new-privileges
        --volume "$PWD:/quickinstall:ro"
    )
    run_in_container() {
        docker run --rm "${flags[@]}" \
            --volume "$work:/work" \
            --volume "$out:/out" \
            --env HOME=/work/home \
            --env CARGO_HOME=/work/cargo-home \
            --env TMPDIR=/work/tmp \
            --env CRATE \
            --env VERSION \
            --env TARGET_ARCH \
            --env CARGO_TARGET_ARCH \
            --env FEATURES \
            --env NO_DEFAULT_FEATURES \
            --env OUT_DIR=/out \
            "$@" \
            "$image" /quickinstall/build-crate.sh
    }
    run_in_container --env PHASE=fetch

    # On GitHub's runners, AppArmor blocks what the daemon needs in two ways: the
    # first setting takes all permissions away in a new user namespace, and the
    # second, a profile for bubblewrap, does so for the programs it runs.
    if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
        sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0
    fi
    if [ -e /etc/apparmor.d/bwrap-userns-restrict ]; then
        sudo apparmor_parser --remove /etc/apparmor.d/bwrap-userns-restrict
    fi
    # Docker's defaults block it too. Its AppArmor profile forbids mounts, its
    # seccomp profile forbids those and new namespaces, and it hides parts of
    # /proc, which the kernel then does not let anyone mount again. Our seccomp
    # profile allows all but some risky calls that neither bubblewrap nor gVisor
    # makes. Crate code does not reach the kernel, only gVisor does.
    daemon="$(docker run "${flags[@]}" --detach --network=none \
        --security-opt=apparmor=unconfined \
        --security-opt=seccomp=sandbox/unitd/seccomp.json \
        --security-opt=systempaths=unconfined \
        --volume "$work:/work:ro" \
        --volume "$work/tmp:/work/tmp" \
        --volume "$run:/run/unitd" \
        "$image" unitd --serve)"
    # Not local, as the trap runs after this function.
    trap 'docker logs "$daemon" || true; docker rm --force "$daemon"' EXIT
    until [ -S "$run/socket" ]; do
        sleep 0.5
        [ "$(docker inspect --format '{{.State.Running}}' "$daemon")" = true ]
    done
    run_in_container --env PHASE=build --network=none \
        --volume "$run:/run/unitd" --env RUSTC_WRAPPER=/usr/local/bin/unitd

    # Copy out only the tarball, and only if it is a regular file, so that a
    # symlink cannot make the upload pick up the runner's files.
    if [ -L "$out/$tarball" ] || [ ! -f "$out/$tarball" ]; then
        echo "$tarball is missing or not a regular file"
        exit 1
    fi
    cp "$out/$tarball" "${TEMPDIR}/$tarball"
    rm -rf "$out" "$work" "$run"
    echo "${TEMPDIR}/$tarball"
}

if [ -n "${SANDBOX:-}" ] && [ "${RUNNER_OS?}" = Linux ]; then
    build_in_container
    exit
fi

# Install llvm, protoc for crates that compile protobuf definitions in their
# build scripts, and libdeflate-gzip for build-crate.sh. The sandbox image has
# them.
if [ "${RUNNER_OS?}" == "Linux" ]; then
    sudo apt-get update
    sudo apt-get install -y clang libdeflate-tools llvm lld protobuf-compiler
elif [ "${RUNNER_OS?}" == "macOS" ]; then
    # No llvm: Homebrew's is keg-only, so nothing has found it since #671
    # stopped putting it on PATH and in LLVM_CONFIG_PATH, and bindgen uses
    # the libclang that comes with Xcode.
    brew install libdeflate protobuf
else
    echo "Unsupported ${RUNNER_OS?}"
    exit 1
fi

if [ -n "${SANDBOX:-}" ] && [ "${RUNNER_OS?}" = macOS ]; then
    # As a separate user under sandbox-exec, see macos-sandbox/build.sh.
    export TEMPDIR
    exec macos-sandbox/build.sh
fi

OUT_DIR="$TEMPDIR" ./build-crate.sh
