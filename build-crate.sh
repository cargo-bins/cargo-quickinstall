#!/bin/bash
# Builds $CRATE@$VERSION for $TARGET_ARCH and packages its binaries into
# $OUT_DIR/$CRATE-$VERSION-$TARGET_ARCH.tar.gz.
#
# This runs the crate's build scripts and proc macros, so treat everything it
# touches as untrusted. When SANDBOX is set, build-version.sh runs it in a
# container on Linux, for Linux targets and aarch64 Windows, and as a separate
# user under sandbox-exec on macOS. On Windows it runs
# windows-sandbox/build-crate.ps1 instead, which does the same and must be kept
# in step with this. It needs no privileges of its own.
#
# PHASE splits it in two, so that the sandboxes can run the part that runs
# crate code without network:
#
#   fetch  downloads the crate and everything it can depend on into
#          CARGO_HOME, and the target if it is missing. It runs no crate code.
#   build  builds offline from what fetch left in CARGO_HOME, and packages.
#
# Without PHASE it does both.
set -euxo pipefail

cd "$(dirname "$0")"

: "${CRATE?}" "${VERSION?}" "${TARGET_ARCH?}" "${OUT_DIR?}"

features="${FEATURES:-}"
if [ -z "$features" ]; then
    feature_flag=""
else
    feature_flag="--features"
fi

no_default_features=""
if [ "${NO_DEFAULT_FEATURES:-}" = "true" ]; then
    no_default_features='--no-default-features'
fi

export CARGO=cargo

install_zig_cc_and_config_to_use_it() {
    # Install cargo-zigbuild
    #
    # We use cargo-zigbuild instead of zig-cc for cargo-zigbuild has
    # built-in for certain quirks when used with cargo-build.
    # The container image already has it.
    if ! command -v cargo-zigbuild >/dev/null; then
        pip3 install -r zigbuild-requirements.txt
    fi

    export CARGO=cargo-zigbuild
    # Use our own pkg-config that fails for any input, since we cannot use
    # locally installed lib in cross-compilation.
    export PKG_CONFIG="$PWD/pkg-config-cross.sh"
}

use_cargo_xwin() {
    # clang and lld, with Microsoft's C runtime and Windows SDK. cargo-xwin
    # downloads those into CARGO_HOME when they are missing, so in the fetch
    # phase. They can't be in the container image: it is public, and their
    # license does not allow passing them on.
    # The container image already has cargo-xwin.
    if ! command -v cargo-xwin >/dev/null; then
        pip3 install -r zigbuild-requirements.txt
    fi
    export XWIN_CACHE_DIR="${CARGO_HOME:-$HOME/.cargo}/xwin"
    export XWIN_ARCH="${TARGET_ARCH%%-*}"
    local xwin_env target="${TARGET_ARCH//-/_}"
    # It logs to stdout too, such as when it retries a download.
    xwin_env="$(cargo-xwin xwin env --target "$TARGET_ARCH" | grep -E '^(export|unset) ')"
    # /imsvc is clang-cl's name for these flags, but plain clang, which ring
    # and the CC below compile with, takes only these.
    eval "${xwin_env//\/imsvc /-Xclang -internal-isystem -Xclang }"
    # psm has the assembler run the C preprocessor on its aarch64 source, but
    # not when the compiler is clang-cl. C++ stays on clang-cl, as build
    # scripts pass it flags such as /EHsc.
    export "CC_$target=clang"
    # clang-cl links the static C runtime unless told otherwise, and compiles
    # what CMake builds, with these flags.
    export "CFLAGS_$target=$(printenv "CFLAGS_$target") -fms-runtime-lib=dll"
    # cc before 1.1.0 runs the archiver with lib.exe's flags, which llvm-ar,
    # cargo-xwin's choice, does not know.
    export "AR_$target=llvm-lib"
    # cargo-xwin's CMake toolchain file sets this for the target. As a variable
    # it also makes CMake cross-compile what build scripts build for the host.
    unset CMAKE_SYSTEM_NAME
    export PKG_CONFIG="$PWD/pkg-config-cross.sh"
}

phase="${PHASE:-all}"
case "$phase" in
fetch | build | all) ;;
*)
    echo "Unknown PHASE $phase"
    exit 1
    ;;
esac

if [[ "$TARGET_ARCH" == *"-linux-"* ]]; then
    install_zig_cc_and_config_to_use_it
elif [[ "$TARGET_ARCH" == *"-windows-"* && "$(uname -s)" = Linux ]]; then
    use_cargo_xwin
fi

# Where fetch_crate records the version of openssl-sys in the crate's lockfile
# and in a fresh one, for build_and_install to pick the sandbox's OpenSSL by.
openssl_sys_state="${CARGO_HOME:-$HOME/.cargo}/quickinstall-openssl-sys"

# Prints the version of openssl-sys in the lockfile $1, if it has one. There
# is at most one, as it sets `links`.
openssl_sys_version() {
    sed -n '/^name = "openssl-sys"$/{n;s/^version = "\(.*\)"$/\1/p;}' "$1" | head -n 1
}

# openssl-sys can use AWS-LC through the aws-lc-sys crate instead of an OpenSSL
# installation, with its aws-lc feature, since 0.9.107. Where the target has
# no OpenSSL, neither the sandbox's nor Homebrew's, which openssl-sys only
# looks for when not cross-compiling, fetch_crate puts copies of the crate's
# openssl-sys with that feature on by default in $aws_lc_dir, and a config
# that patches them in at $aws_lc_config, and build falls back to that when
# the build fails.
aws_lc_dir="${CARGO_HOME:-$HOME/.cargo}/quickinstall-aws-lc"
aws_lc_config="$aws_lc_dir.toml"

# Prepares $aws_lc_dir and $aws_lc_config for each version of openssl-sys
# that fetch_crate found which has the aws-lc feature, and downloads what the
# crate in $1 then needs with the fresh lockfile there and with the crate's
# own, saved at $2, if it has one.
prepare_aws_lc() {
    local version crate_file patch=""
    rm -rf "$aws_lc_dir" "$aws_lc_config"
    while read -r version; do
        if ! [[ "$version" =~ ^0\.9\.([0-9]+)$ ]] || ((BASH_REMATCH[1] < 107)); then
            continue
        fi
        crate_file="$(find "${CARGO_HOME:-$HOME/.cargo}/registry/cache" -name "openssl-sys-$version.crate" | head -n 1)"
        # The fetch with the crate's lockfile fails when it is out of date,
        # and then `--locked` fails too.
        if [ -z "$crate_file" ]; then
            continue
        fi
        mkdir -p "$aws_lc_dir"
        tar -xzf "$crate_file" -C "$aws_lc_dir"
        awk '{ print } $0 == "[features]" { print "default = [\"aws-lc\"]" }' \
            "$aws_lc_dir/openssl-sys-$version/Cargo.toml" >"$aws_lc_dir/Cargo.toml"
        mv "$aws_lc_dir/Cargo.toml" "$aws_lc_dir/openssl-sys-$version/Cargo.toml"
        # Cargo patches several versions of a package under different names.
        patch+="'openssl-sys-$version' = { package = 'openssl-sys', path = '$aws_lc_dir/openssl-sys-$version' }"$'\n'
    done < <(sort -u "$openssl_sys_state".* 2>/dev/null)
    if [ -z "$patch" ]; then
        return
    fi
    printf '[patch.crates-io]\n%s' "$patch" >"$aws_lc_config"
    (cd / && cargo fetch --manifest-path "$1/Cargo.toml" --config "$aws_lc_config") || true
    if [ -f "$2" ]; then
        cp "$2" "$1/Cargo.lock"
        (cd / && cargo fetch --manifest-path "$1/Cargo.toml" --config "$aws_lc_config") || true
    fi
}

# Downloads $CRATE@$VERSION and every package that `cargo install` can need
# for it, with or without --locked and with any features, into CARGO_HOME.
#
# Everything here runs from / and names manifests with --manifest-path, as
# cargo reads .cargo/config.toml from the current directory up: a config in
# the crate could otherwise set a rustc wrapper and run code here.
fetch_crate() {
    local work crate_file src
    work="$(mktemp -d 2>/dev/null || mktemp -d -t 'cargo-fetch')"

    # The crate itself, and its index entry, through a package that depends
    # on it. That works for crates without a library too: cargo warns, but
    # resolves and downloads them anyway.
    mkdir -p "$work/root/src"
    : >"$work/root/src/lib.rs"
    cat >"$work/root/Cargo.toml" <<EOF
[package]
name = "quickinstall-fetch"
version = "0.0.0"
edition = "2021"
publish = false

[dependencies]
$CRATE = "=$VERSION"
EOF
    (cd / && cargo fetch --manifest-path "$work/root/Cargo.toml")

    # What `cargo install --locked` builds with: the lockfile in the crate.
    crate_file="$(find "${CARGO_HOME:-$HOME/.cargo}/registry/cache" -name "$CRATE-$VERSION.crate" | head -n 1)"
    mkdir -p "$work/crate"
    tar -xzf "$crate_file" -C "$work/crate"
    src="$work/crate/$CRATE-$VERSION"
    rm -f "$openssl_sys_state".*
    if [ -f "$src/Cargo.lock" ]; then
        openssl_sys_version "$src/Cargo.lock" >"$openssl_sys_state.locked"
        (cd / && cargo fetch --locked --manifest-path "$src/Cargo.toml") || true
        cp "$src/Cargo.lock" "$work/Cargo.lock"
    fi

    # And what it builds with without --locked: a fresh resolution, which,
    # with the crate as the root, covers all its features.
    # If that fails, the build still has what the package above resolved.
    rm -f "$src/Cargo.lock"
    (
        cd /
        cargo generate-lockfile --manifest-path "$src/Cargo.toml"
        openssl_sys_version "$src/Cargo.lock" >"$openssl_sys_state.unlocked"
        cargo fetch --locked --manifest-path "$src/Cargo.toml"
    ) || true

    if [ ! -d "/opt/openssl/3/$TARGET_ARCH" ] &&
        [ "$TARGET_ARCH" != "$(rustc --print host-tuple)" ]; then
        prepare_aws_lc "$src" "$work/Cargo.lock"
    fi

    rm -rf "$work"
}

if [ "$phase" != build ]; then
    # The container image already has the target.
    if ! rustup target list --installed | grep -qx "$TARGET_ARCH"; then
        rustup target add "$TARGET_ARCH"
    fi
    fetch_crate
fi

if [ "$phase" = fetch ]; then
    exit
fi

# From here on nothing needs the network, and the sandboxes run it without.
export CARGO_NET_OFFLINE=true

# Start building!
CARGO_ROOT=$(mktemp -d 2>/dev/null || mktemp -d -t 'cargo-root')
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS="1"
export CARGO_PROFILE_RELEASE_LTO="fat"
# Some crates turn on debug info in their release profile, such as ripgrep's
# `debug = 1`, and the package then ships it: ripgrep's x86_64 Linux tarball
# is 6 MB instead of 1.8 MB. Turn it off, and strip the symbol table as well:
# zig's linker already leaves it out, but Apple's keeps it. This overrides a
# `strip` the crate sets itself.
export CARGO_PROFILE_RELEASE_DEBUG=false
export CARGO_PROFILE_RELEASE_STRIP=symbols
export OPENSSL_STATIC=1
# The sandbox image has a static OpenSSL 3 and 4 for each Linux target, see
# sandbox/Dockerfile. build_and_install points openssl-sys at one of them
# through <TARGET>_OPENSSL_DIR, and the one for the build machine through
# X86_64_UNKNOWN_LINUX_GNU_OPENSSL_DIR, rather than OPENSSL_DIR, which would
# give both the same one.
if [ -d "/opt/openssl/3/$TARGET_ARCH" ]; then
    openssl_dir_var="$(tr 'a-z-' 'A-Z_' <<<"$TARGET_ARCH")_OPENSSL_DIR"
fi

# Prints the major version of OpenSSL to build openssl-sys $1 with: 3 if it is
# older than 0.9.114, the first that accepts OpenSSL 4, whose build script
# aborts on it, or else 4.
openssl_major() {
    if [[ "$1" =~ ^0\.([0-9]+)\.([0-9]+) ]] &&
        ((BASH_REMATCH[1] < 9 || (BASH_REMATCH[1] == 9 && BASH_REMATCH[2] < 114))); then
        echo 3
    else
        echo 4
    fi
}
# Likewise a static libseccomp and libcap-ng, for libseccomp-sys and capng.
# Both link the system's shared library unless told otherwise.
if [ -d "/opt/libseccomp/$TARGET_ARCH" ]; then
    export LIBSECCOMP_LINK_TYPE=static
    export LIBSECCOMP_LIB_PATH="/opt/libseccomp/$TARGET_ARCH/lib"
fi
if [ -d "/opt/libcap-ng/$TARGET_ARCH" ]; then
    export LIBCAPNG_LINK_TYPE=static
    export LIBCAPNG_LIB_PATH="/opt/libcap-ng/$TARGET_ARCH/lib"
fi
export CARGO_REGISTRIES_CRATES_IO_PROTOCOL=sparse

# cargo-zigbuild's CMake toolchain file sets CMAKE_SYSTEM_NAME, so CMake
# cross-compiles even for x86_64 on x86_64. Some CMake projects can't be built
# that way, such as MySQL's client library, which diesel_cli's mysql-bundled
# feature builds: it runs try_run() checks and runs programs it has just
# built. So for the x86_64 targets, which the build machine can run, use a
# toolchain file that builds natively with the same compilers.
# For aarch64, use a toolchain file that cross-compiles like cargo-zigbuild's,
# but builds MySQL's build tools for the host.
if [[ "$TARGET_ARCH" = x86_64-unknown-linux-* ]]; then
    export "CMAKE_TOOLCHAIN_FILE_${TARGET_ARCH//-/_}=$PWD/cmake/linux-native-toolchain.cmake"
elif [[ "$TARGET_ARCH" = aarch64-unknown-linux-* ]]; then
    export "CMAKE_TOOLCHAIN_FILE_${TARGET_ARCH//-/_}=$PWD/cmake/linux-cross-toolchain.cmake"
fi

build_and_install() {
    if [ -n "${openssl_dir_var:-}" ]; then
        # Without --locked, cargo install still prefers the versions in the
        # crate's lockfile, such as librespot 0.8.0's openssl-sys 0.9.111,
        # so go by that lockfile whenever there is one.
        local lockfile=unlocked
        if [ -f "$openssl_sys_state.locked" ]; then
            lockfile=locked
        fi
        local major
        major="$(openssl_major "$(cat "$openssl_sys_state.$lockfile" 2>/dev/null)")"
        export "$openssl_dir_var=/opt/openssl/$major/$TARGET_ARCH"
        # And for the build machine, for openssl-sys in proc macros and build
        # scripts, such as sqlx-macros'. There is only one openssl-sys, as it
        # sets `links`, so it takes the same major version.
        export X86_64_UNKNOWN_LINUX_GNU_OPENSSL_DIR="/opt/openssl/$major/x86_64-unknown-linux-gnu"
        echo "Using OpenSSL $major"
    fi
    # shellcheck disable=SC2086
    $CARGO install "$CRATE" \
        --version "$VERSION" \
        --target "${CARGO_TARGET_ARCH:-$TARGET_ARCH}" \
        --root "$CARGO_ROOT" \
        ${1:-} \
        $no_default_features \
        $feature_flag $features
}

# Some crates are published without a lockfile, so fallback to no `--locked`
# just in case of spurious failure. Then, if fetch_crate prepared it, with
# openssl-sys on AWS-LC.
build() {
    build_and_install '--locked' || build_and_install || {
        [ -f "$aws_lc_config" ] &&
            echo "Building again with openssl-sys on AWS-LC" &&
            { build_and_install "--locked --config $aws_lc_config" ||
                build_and_install "--config $aws_lc_config"; }
    }
}
build

# Collect binaries
CARGO_BIN_DIR="${CARGO_ROOT}/bin"
CRATES2_JSON_PATH="${CARGO_ROOT}/.crates2.json"

collect_binaries() {
    if [ -f "$CRATES2_JSON_PATH" ]; then
        jq -r '
            (.installs // {}) | to_entries[] | select(.key|startswith("'"${CRATE}"' ")) | .value.bins | .[]
        ' "$CRATES2_JSON_PATH" | tr '\r' ' '
    fi
}

# Prints the features that the crate's binary named after the crate needs,
# separated by commas, read from the manifest that `cargo install` unpacked.
bin_required_features() {
    local src manifest
    src="${CARGO_HOME:-$HOME/.cargo}/registry/src"
    manifest="$(find "$src" -mindepth 2 -maxdepth 2 -type d -name "$CRATE-$VERSION" 2>/dev/null | head -n 1)/Cargo.toml"
    if [ -f "$manifest" ]; then
        cargo metadata --manifest-path "$manifest" --no-deps --offline --format-version 1 |
            jq -r --arg name "$CRATE" '
                .packages[0].targets[]
                | select(.kind == ["bin"] and .name == $name)
                | (."required-features" // []) | join(",")
            '
    fi
}

BINARIES=$(collect_binaries)

# Some crates put their binary behind a feature that is not on by default,
# and then `cargo install` succeeds without installing anything. Turn on what
# the binary named after the crate needs and build again. Other binaries are
# left off: those are usually examples or development tools.
if [ -z "$BINARIES" ]; then
    required_features="$(bin_required_features)"
    if [ -n "$required_features" ]; then
        echo "Building again with the features that bin \"$CRATE\" needs: $required_features"
        features="${features:+$features,}$required_features"
        feature_flag="--features"
        build
        BINARIES=$(collect_binaries)
    fi
fi

if [ -z "$BINARIES" ]; then
    echo "\`cargo-install\` does not install any binaries!"
    exit 1
fi

cd "$CARGO_BIN_DIR"
for file in $BINARIES; do
    if file "$file" | grep ': data$'; then
        echo "something wrong with $file. Should be recognised as executable."
        exit 1
    fi
done

# Package up the binaries so that they can be untarred in ~/.cargo/bin
#
# TODO: maybe we want to make a ~/.cargo-quickinstall/bin to untar into,
# and add symlinks into ~/.cargo/bin, to aid debugging?
#
# ustar, not tar's default: macOS's bsdtar writes sparse files with pax
# GNU.sparse headers, which some tar readers unpack under the wrong name
# (#87). ustar has no extension headers, so holes are written out as zeros.
# --numeric-owner leaves out the build user's name, as V7 tarballs did.
#
# libdeflate compresses better than gzip and zlib, into the same format.
#
# BINARIES is a space-separated list of files, so it can't be quoted
# shellcheck disable=SC2086
tar --format=ustar --numeric-owner -c $BINARIES | libdeflate-gzip -12 -c >"${OUT_DIR}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"

echo "${OUT_DIR}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"
