#!/bin/bash
# Moves gVisor, osxcross and the macOS SDK in sandbox/Dockerfile to their newest
# versions, which Dependabot can't. .github/workflows/upgrade-transitive-deps.yml
# runs it.
set -euo pipefail

get() {
    curl --proto '=https' --tlsv1.2 --retry 5 -sSfL "$1"
}

# Sets the ARG $1 to $2.
pin() {
    grep -q "^ARG $1=" sandbox/Dockerfile
    sed -i "s/^ARG $1=.*/ARG $1=$2/" sandbox/Dockerfile
}

# The newest that is a week old, like Dependabot's cooldown, as gVisor has a
# release almost every day.
version="$(git ls-remote --tags https://github.com/google/gvisor 'release-*' |
    grep -oE '[0-9]{8}\.[0-9]+$' |
    awk -F . -v max="$(date -d '7 days ago' +%Y%m%d)" '$1 <= max' |
    sort -V | tail -n 1)"
pin GVISOR_VERSION "$version"
for arch in x86_64 aarch64; do
    sum="$(get "https://storage.googleapis.com/gvisor/releases/release/$version/$arch/gvisor.tar.bz2.sha512" |
        grep -oE '^[0-9a-f]{128}')"
    pin "GVISOR_SHA512_$arch" "$sum"
done

commit="$(git ls-remote https://github.com/tpoechtrager/osxcross HEAD | grep -oE '^[0-9a-f]{40}')"
sum="$(get "https://github.com/tpoechtrager/osxcross/archive/$commit.tar.gz" | sha256sum | cut -d ' ' -f 1)"
pin OSXCROSS_COMMIT "$commit"
pin OSXCROSS_SHA256 "$sum"

# A release has an SDK for several versions of macOS, and lists them as
# `<sum>  MacOSX<version>-open-sdk-<release>.tar.xz`.
sdk="$(get https://github.com/tpoechtrager/osxcross-open-sdk/releases/latest/download/SHA256SUMS |
    sed -nE 's/^([0-9a-f]{64})  MacOSX([0-9.]+)-open-sdk-([0-9a-f]+)\.tar\.xz$/\2 \3 \1/p' |
    sort -V | tail -n 1 | grep .)"
read -r version release sum <<<"$sdk"
pin MACOS_SDK_VERSION "$version"
pin MACOS_SDK_RELEASE "$release"
pin MACOS_SDK_SHA256 "$sum"
