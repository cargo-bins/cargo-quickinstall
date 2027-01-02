# Image that build-crate.sh runs in for every target that is built on Linux,
# see build-version.sh.
#
# .github/workflows/sandbox-image.yml builds it on main and publishes it to
# GHCR, tagged by sandbox/image-tag.sh. build-version.sh pulls that image, or
# builds this file itself, before any crate code runs, when it is not
# published yet. Never build it in a job that has run crate code, and never
# keep it in the Actions cache: crate code running on the macOS runners can
# write to that cache, so it could poison the image there.
#
# The base is an Ubuntu LTS. .github/dependabot.yml ignores the interim
# releases, so Dependabot moves it from one LTS to the next. Without that it
# would propose releases such as 25.10, and its cooldown even favours the
# end-of-life ones, since those tags are no longer rebuilt.
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

LABEL org.opencontainers.image.source=https://github.com/cargo-bins/cargo-quickinstall
LABEL org.opencontainers.image.description="Sandbox that cargo-quickinstall builds crates in"

ARG DEBIAN_FRONTEND=noninteractive
# Read-only at run time. The build gets its own CARGO_HOME.
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo
ENV PATH=/opt/zigbuild/bin:/opt/cargo/bin:$PATH
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
# The first field of sandbox/image-tag.sh's output.
ARG RUST_TOOLCHAIN=stable
# Nothing updates these. The sums are in gvisor.tar.bz2.sha512 beside each file.
ARG GVISOR_VERSION=20261221.0
ARG GVISOR_SHA512_x86_64=65c0f20ad32e048f78b9cd93f9802a2fb6d6ba22cc1e2cd9036efd5b091c2605775bcb8d666ec7157335969bd829e7e4b8509f51ab0cb53ef2265becf8f92f2c
ARG GVISOR_SHA512_aarch64=f8c2cb8dfd305162577ea301d88d0b3d8f393eb19ea9e6f849b4bf6a43fd9c101e2ea6e47f5cbb857c9f6550c905fe5c11d815cd14ce7ce88a59327e2e8ea9a6
# osxcross has no releases, so this is a commit.
ARG OSXCROSS_COMMIT=76d9dc15fec98fb87ec3dab9701251a8a37f3bd7
ARG OSXCROSS_SHA256=d13da0bb3f32f30c4540f1129b9fb57a3fa26f972d827c1de92d04a5e2588c57
ARG MACOS_SDK_VERSION=26.5
ARG MACOS_SDK_RELEASE=bd79919
ARG MACOS_SDK_SHA256=205951ac305a7f01bcc91f00850a4cc251f0cf540683558ef3b0fb40a8d41292
# The build tools, Rust with every target that is built on Linux,
# cargo-zigbuild and cargo-xwin, and a static OpenSSL 3 and 4 for every Linux
# target, in /opt/openssl/{3,4}/<target>, that build-crate.sh points
# openssl-sys at. Builds run with PKG_CONFIG set to a script that always
# fails, so without it every crate that has openssl-sys among its
# dependencies, but no `vendored` feature of its own, fails to build.
# sandbox/openssl/build.rs builds it with openssl-src, the way the `vendored`
# feature does, for all the targets at once.
#
# Likewise a static libseccomp and libcap-ng for every Linux target, in
# /opt/libseccomp/<target> and /opt/libcap-ng/<target>, which
# sandbox/syslibs.sh builds and virtiofsd links.
#
# For Windows, cc before 1.7.0 only looks for ml64.exe to assemble x86_64 code,
# such as blake3's, and some build scripts, such as turso_sdk_kit's, for rc.exe
# to compile resources. LLVM's own take the same arguments. cargo-xwin is not
# installed from PyPI, as the musl build there takes minutes, not one, to unpack
# the Windows SDK.
#
# For macOS, osxcross, with the SDK that its author makes from open source only.
# Apple's license forbids passing its own SDK on, and using it on Linux.
#
# sandbox/unitd runs every rustc and build script in a sandbox of its own, with
# bubblewrap and gVisor. It has to be linked statically, see its lib.rs, so it
# is built for musl.
#
# libprotobuf-dev has the google/protobuf/*.proto files that protoc imports.
#
# One step, with the inputs bind-mounted rather than copied, so that the
# image is a single layer on top of the base, and neither the inputs nor
# anything the step deletes again end up in it.
RUN --mount=type=bind,source=supported-targets,target=/tmp/supported-targets \
    --mount=type=bind,source=zigbuild-requirements.txt,target=/tmp/zigbuild-requirements.txt \
    --mount=type=bind,source=sandbox/openssl,target=/tmp/openssl \
    --mount=type=bind,source=sandbox/syslibs.sh,target=/tmp/syslibs.sh \
    --mount=type=bind,source=sandbox/unitd,target=/tmp/unitd \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        autoconf automake bubblewrap build-essential ca-certificates clang cmake \
        curl file git gperf jq libdeflate-tools libprotobuf-dev libtool lld llvm nasm \
        ninja-build perl pkg-config protobuf-compiler python3 python3-venv \
        unzip xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s llvm-ml64 /usr/bin/ml64.exe \
    && ln -s llvm-rc /usr/bin/rc.exe \
    && targets="$(tr -s ' ' '\n' < /tmp/supported-targets | grep -- '-linux-')" \
    && url="https://static.rust-lang.org/rustup/dist/$(uname -m)-unknown-linux-gnu/rustup-init" \
    && curl --proto '=https' --tlsv1.2 -sSf -o /tmp/rustup-init "$url" \
    && echo "$(curl --proto '=https' --tlsv1.2 -sSf "$url.sha256" | cut -d' ' -f1)  /tmp/rustup-init" | sha256sum -c - \
    && chmod +x /tmp/rustup-init \
    && /tmp/rustup-init -y --profile minimal --default-toolchain "$RUST_TOOLCHAIN" --no-modify-path \
    && rm /tmp/rustup-init \
    && rustup target add $(cat /tmp/supported-targets) \
    && url="https://github.com/tpoechtrager/osxcross/archive/$OSXCROSS_COMMIT.tar.gz" \
    && curl --proto '=https' --tlsv1.2 -sSfL -o /tmp/osxcross.tar.gz "$url" \
    && echo "$OSXCROSS_SHA256  /tmp/osxcross.tar.gz" | sha256sum -c - \
    && mkdir /tmp/osxcross \
    && tar -xzf /tmp/osxcross.tar.gz -C /tmp/osxcross --strip-components=1 \
    && sdk="/tmp/osxcross/tarballs/MacOSX$MACOS_SDK_VERSION-open-sdk-$MACOS_SDK_RELEASE.tar.xz" \
    && url="https://github.com/tpoechtrager/osxcross-open-sdk/releases/download/$MACOS_SDK_RELEASE/${sdk##*/}" \
    && curl --proto '=https' --tlsv1.2 -sSfL -o "$sdk" "$url" \
    && echo "$MACOS_SDK_SHA256  $sdk" | sha256sum -c - \
    && UNATTENDED=1 BUILD_FLAVOR=llvm ENABLE_REPLACEMENT_LIPO=0 ENABLE_ARCHS="arm64 x86_64" \
        TARGET_DIR=/opt/osxcross /tmp/osxcross/build.sh \
    && rm -r /tmp/osxcross /tmp/osxcross.tar.gz \
    && python3 -m venv /opt/zigbuild \
    && /opt/zigbuild/bin/pip install --no-cache-dir -r /tmp/zigbuild-requirements.txt \
    && cargo install --locked cargo-xwin \
    && TARGETS="$targets" /tmp/syslibs.sh \
    && export CARGO_TARGET_DIR=/tmp/openssl-target \
    && OPENSSL_TARGETS="$targets" OPENSSL_PREFIX=/opt/openssl \
        cargo build --locked --release --manifest-path /tmp/openssl/Cargo.toml \
    && cargo install --locked --path /tmp/unitd --root /usr/local \
        --target "$(uname -m)-unknown-linux-musl" \
    && url="https://storage.googleapis.com/gvisor/releases/release/$GVISOR_VERSION/$(uname -m)/gvisor.tar.bz2" \
    && curl --proto '=https' --tlsv1.2 -sSf -o /tmp/gvisor.tar.bz2 "$url" \
    && sha512="GVISOR_SHA512_$(uname -m)" \
    && echo "${!sha512}  /tmp/gvisor.tar.bz2" | sha512sum -c - \
    && mkdir /opt/gvisor \
    && tar -xjf /tmp/gvisor.tar.bz2 -C /opt/gvisor --no-same-owner runsc \
        gvisor-bin/{gvisor_sentry,gvisor-sentry-prewarmer,gvisor-proc-umounter,runsc-fd-parking} \
    && rm /tmp/gvisor.tar.bz2 \
    && llvm-strip --strip-debug /opt/openssl/*/*/lib/*.a /opt/{libseccomp,libcap-ng}/*/lib/*.a \
    && chmod -R a+rX /opt/openssl /opt/libseccomp /opt/libcap-ng \
    && chmod -R a+rwX /opt/zigbuild \
    && rm -rf "$CARGO_TARGET_DIR" "$CARGO_HOME/registry" "$HOME/.cache" \
    && chmod -R a+rX "$RUSTUP_HOME" "$CARGO_HOME"

# cargo-zigbuild patches zig's libc headers for some targets (such as
# arm-features.h for armv7 glibc), so the build user must be able to write
# there. That is fine: those writes go to the container's own layer, which
# `docker run --rm` throws away after each crate, and never reach the image.
