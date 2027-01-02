#!/bin/bash
# Builds $CRATE@$VERSION for $TARGET_ARCH and packages its binaries into
# $OUT_DIR/$CRATE-$VERSION-$TARGET_ARCH.tar.gz.
#
# This runs the crate's build scripts and proc macros, so treat everything it
# touches as untrusted. When SANDBOX is set, build-version.sh runs it in a
# container on Linux, for every target, and as a separate user under
# sandbox-exec on macOS, for what does not build on Linux. It needs no
# privileges of its own.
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
# cargo sets OUT_DIR for crates that have a build script, and only those should
# see one, so keep ours from it.
export -n OUT_DIR

features="${FEATURES:-}"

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
    export XWIN_CACHE_DIR="${CARGO_HOME:-$HOME/.cargo}/xwin"
    export XWIN_ARCH="${TARGET_ARCH%%-*}"
    local xwin_env target="${TARGET_ARCH//-/_}"
    # It logs to stdout too, such as when it retries a download.
    xwin_env="$(cargo-xwin xwin env --target "$TARGET_ARCH" | grep -E '^(export|unset) ')"
    # /imsvc is clang-cl's name for these flags, but plain clang, which ring
    # and the CC below compile with for aarch64, takes only these.
    eval "${xwin_env//\/imsvc /-Xclang -internal-isystem -Xclang }"
    # cargo-xwin sets CC and CXX to clang-cl, which build scripts pass flags
    # such as /EHsc. But psm's aarch64 assembly needs the C preprocessor, and
    # psm only turns that on when CC is not clang-cl. So use clang for crates
    # that have psm in their lockfile, which fetch_crate has downloaded.
    if [ "$XWIN_ARCH" = aarch64 ] &&
        compgen -G "${CARGO_HOME:-$HOME/.cargo}/registry/cache/*/psm-[0-9]*.crate" >/dev/null; then
        export "CC_$target=clang"
    fi
    # clang-cl links the static C runtime unless told otherwise, and compiles
    # what CMake builds, with these flags. Calling an undeclared C function is
    # only a warning in Microsoft's compiler, and mozjpeg-sys does it.
    export "CFLAGS_$target=$(printenv "CFLAGS_$target") -fms-runtime-lib=dll -Wno-error=implicit-function-declaration"
    # cc before 1.1.0 runs the archiver with lib.exe's flags, which llvm-ar,
    # cargo-xwin's choice, does not know.
    export "AR_$target=llvm-lib"
    # These are for the target, and cargo-xwin also sets them in its CMake
    # toolchain file, or as CC_$target and so on. As plain variables they break
    # what some build scripts, such as aws-lc-sys's, build for the host.
    unset CMAKE_SYSTEM_NAME TARGET_CC TARGET_CXX TARGET_AR TARGET_RANLIB
    export PKG_CONFIG="$PWD/pkg-config-cross.sh"
}

use_osxcross() {
    # Clang, lld and stand-ins for Apple's tools, with a macOS SDK that is made
    # from open source only, see sandbox/Dockerfile. Apple's own SDK may only be
    # used on a Mac. This one has nothing for some of Apple's closed source
    # frameworks, such as Cocoa. Crates that need those fail here, and
    # build-package.yml builds them on a Mac.
    local conf host cargo_target target="${TARGET_ARCH//-/_}"
    conf="$(/opt/osxcross/bin/osxcross-conf)"
    eval "$conf"
    host="${TARGET_ARCH%%-*}-apple-$OSXCROSS_TARGET"
    cargo_target="$(tr 'a-z-' 'A-Z_' <<<"$TARGET_ARCH")"
    export PATH="$OSXCROSS_TARGET_DIR/bin:$PATH" SDKROOT="$OSXCROSS_SDK"
    export "CC_$target=$host-clang" "CXX_$target=$host-clang++"
    export "AR_$target=$host-ar" "RANLIB_$target=$host-ranlib"
    export "CARGO_TARGET_${cargo_target}_LINKER=$host-clang"
    # The oldest macOS that Rust supports, also for C code.
    MACOSX_DEPLOYMENT_TARGET="$(rustc --print deployment-target --target "$TARGET_ARCH" | cut -d= -f2)"
    export MACOSX_DEPLOYMENT_TARGET
    # For its CMake toolchain file. Macs call the processor arm64.
    export OSXCROSS_HOST="${host/aarch64/arm64}"
    export OSXCROSS_C_COMPILER=clang OSXCROSS_CXX_COMPILER=clang++
    export "CMAKE_TOOLCHAIN_FILE_$target=$OSXCROSS_TARGET_DIR/toolchain.cmake"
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
elif [[ "$TARGET_ARCH" == *"-apple-"* && "$(uname)" = Linux ]]; then
    use_osxcross
elif [[ "$TARGET_ARCH" == *"-windows-"* ]]; then
    use_cargo_xwin
elif [[ "$TARGET_ARCH" == *"-apple-"* ]]; then
    # Only let pkg-config find the libraries that come with macOS, which
    # Homebrew describes in this directory. A program linked to one of
    # Homebrew's own has its path, such as /opt/homebrew/opt/xz/lib, built in,
    # and does not start on a Mac without it. Most crates build the library and
    # link it statically when pkg-config doesn't find it.
    PKG_CONFIG_LIBDIR="$(pkg-config --variable=pc_path pkg-config | tr : '\n' | grep /os/mac/pkgconfig)"
    export PKG_CONFIG_LIBDIR
fi

# Where fetch_crate records the version of openssl-sys in the crate's
# lockfile, for build_and_install to pick the sandbox's OpenSSL by.
openssl_sys_state="${CARGO_HOME:-$HOME/.cargo}/quickinstall-openssl-sys"

# Prints the version of openssl-sys in the lockfile $1, if it has one. There
# is at most one, as it sets `links`.
openssl_sys_version() {
    sed -n '/^name = "openssl-sys"$/{n;s/^version = "\(.*\)"$/\1/p;}' "$1" | head -n 1
}

# openssl-sys can use AWS-LC through the aws-lc-sys crate instead of an OpenSSL
# installation, with its aws-lc feature, since 0.9.107. Where the target has
# no OpenSSL, neither the sandbox's nor Homebrew's, which openssl-sys only
# looks for when not cross-compiling, fetch_crate puts a copy of the crate's
# openssl-sys with that feature on by default in $aws_lc_dir, and a config
# that patches it in at $aws_lc_config, and build falls back to that when
# the build fails.
aws_lc_dir="${CARGO_HOME:-$HOME/.cargo}/quickinstall-aws-lc"
aws_lc_config="$aws_lc_dir.toml"

# Prepares $aws_lc_dir and $aws_lc_config if the openssl-sys that fetch_crate
# found has the aws-lc feature, and downloads what the crate in $1 then needs.
prepare_aws_lc() {
    local version crate_file
    rm -rf "$aws_lc_dir" "$aws_lc_config"
    version="$(cat "$openssl_sys_state")"
    if ! [[ "$version" =~ ^0\.9\.([0-9]+)$ ]] || ((BASH_REMATCH[1] < 107)); then
        return
    fi
    crate_file="$(find "${CARGO_HOME:-$HOME/.cargo}/registry/cache" -name "openssl-sys-$version.crate" | head -n 1)"
    if [ -z "$crate_file" ]; then
        return
    fi
    mkdir -p "$aws_lc_dir"
    tar -xzf "$crate_file" -C "$aws_lc_dir"
    awk '{ print } $0 == "[features]" { print "default = [\"aws-lc\"]" }' \
        "$aws_lc_dir/openssl-sys-$version/Cargo.toml" >"$aws_lc_dir/Cargo.toml"
    mv "$aws_lc_dir/Cargo.toml" "$aws_lc_dir/openssl-sys-$version/Cargo.toml"
    printf "[patch.crates-io]\nopenssl-sys = { path = '%s' }\n" \
        "$aws_lc_dir/openssl-sys-$version" >"$aws_lc_config"
    (cd / && cargo fetch --manifest-path "$1/Cargo.toml" --config "$aws_lc_config") || true
}

# Downloads $CRATE@$VERSION and every package that `cargo install` can need
# for it, with any features, into CARGO_HOME.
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

    # What `cargo install` builds with: the lockfile in the crate, updated if
    # it is out of date, or a fresh one if it has none. With the crate as the
    # root, that covers all its features.
    # If that fails, the build still has what the package above resolved.
    crate_file="$(find "${CARGO_HOME:-$HOME/.cargo}/registry/cache" -name "$CRATE-$VERSION.crate" | head -n 1)"
    mkdir -p "$work/crate"
    tar -xzf "$crate_file" -C "$work/crate"
    src="$work/crate/$CRATE-$VERSION"
    (cd / && cargo fetch --manifest-path "$src/Cargo.toml") || true
    openssl_sys_version "$src/Cargo.lock" >"$openssl_sys_state" || true

    if [ ! -d "/opt/openssl/3/$TARGET_ARCH" ] &&
        [ "$TARGET_ARCH" != "$(rustc --print host-tuple)" ]; then
        prepare_aws_lc "$src"
    fi

    rm -rf "$work"
}

# Has zig build its C library and the like for the target, by building a program
# that does nothing. In the build phase every unit has a sandbox of its own,
# which starts with the cache that this leaves in HOME. Without it, each of them
# that links would build those again.
fill_zig_cache() {
    local work
    work="$(mktemp -d)"
    cargo new --quiet --vcs none "$work/empty"
    (cd / && $CARGO zigbuild --quiet --release --target "${CARGO_TARGET_ARCH:-$TARGET_ARCH}" \
        --manifest-path "$work/empty/Cargo.toml")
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
    if [ "$CARGO" = cargo-zigbuild ]; then
        fill_zig_cache
    fi
    exit
fi

# From here on nothing needs the network, and the sandboxes run it without.
export CARGO_NET_OFFLINE=true

# Start building!
CARGO_ROOT=$(mktemp -d 2>/dev/null || mktemp -d -t 'cargo-root')
# Keep what a build compiled for the next one below. Not CARGO_TARGET_DIR: a
# cargo that a build script runs would inherit that, and wait for the lock on
# the directory forever.
# On macOS, the sandboxes run as other users, who can't reach the directory that
# mktemp takes there by default.
target_dir=$(mktemp -d "${TMPDIR:-/tmp}/tmp.XXXXXXXXXX")
chmod 755 "$target_dir"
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

# The features can come from the crate's manifest, see below. Quoted, they can't
# add other options, with which a crate could run code outside the sandboxes.
build_and_install() {
    if [ -n "${openssl_dir_var:-}" ]; then
        local major
        major="$(openssl_major "$(cat "$openssl_sys_state" 2>/dev/null)")"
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
        --target-dir "$target_dir" \
        --locked \
        "$@" \
        $no_default_features \
        ${features:+--features "$features"}
}

# If the build fails and fetch_crate prepared it, build again with openssl-sys
# on AWS-LC. There is no point in trying without `--locked`: cargo install uses
# the lockfile in the crate either way.
build() {
    build_and_install || {
        [ -f "$aws_lc_config" ] &&
            echo "Building again with openssl-sys on AWS-LC" &&
            build_and_install --config "$aws_lc_config"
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
        ' "$CRATES2_JSON_PATH"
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
# cronjob_scripts/installable_binaries.py has the same rule.
if [ -z "$BINARIES" ]; then
    required_features="$(bin_required_features)"
    if [ -n "$required_features" ]; then
        echo "Building again with the features that bin \"$CRATE\" needs: $required_features"
        features="${features:+$features,}$required_features"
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
    if file -- "$file" | grep ': data$'; then
        echo "something wrong with $file. Should be recognised as executable."
        exit 1
    fi
    # Some build scripts find other libraries without pkg-config.
    if [[ "$TARGET_ARCH" == *"-apple-"* ]] &&
        otool -L "$file" | tail -n +2 | grep -vE '^[[:space:]]+(/usr/lib/|/System/|@rpath/libswift)'; then
        echo "$file needs a library that does not come with macOS."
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
# BINARIES is a space-separated list of files, so it can't be quoted. The crate
# chooses the names, and one like `-Ish` would be an option without the `--`.
# shellcheck disable=SC2086
tar --format=ustar --numeric-owner -c -- $BINARIES | libdeflate-gzip -12 -c >"${OUT_DIR}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"

echo "${OUT_DIR}/${CRATE}-${VERSION}-${TARGET_ARCH}.tar.gz"
