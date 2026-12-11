# CMake toolchain files

Some crates build C or C++ code with CMake from their build scripts, through
the [cmake](https://crates.io/crates/cmake) crate. In the
[Linux sandbox](../sandbox/README.md), C compilers are zig, through
cargo-zigbuild, and cargo-zigbuild's own toolchain file always puts CMake in
cross-compiling mode, even for x86_64 on x86_64. Some projects can't build
that way, such as MySQL's client library (`mysqlclient-src`, which
`diesel_cli`'s `mysql-bundled` feature builds): it runs `try_run()` checks,
and runs programs it has just built.

So [build-crate.sh](../build-crate.sh) points CMake at one of these files,
through `CMAKE_TOOLCHAIN_FILE_<target>`:

```mermaid
flowchart LR
    t{"Linux target"} -->|"x86_64-unknown-linux-*<br/>(the build machine can run it)"| native["linux-native-toolchain.cmake<br/>zig compilers, native mode"]
    t -->|"aarch64-unknown-linux-*"| cross["linux-cross-toolchain.cmake<br/>like cargo-zigbuild's, plus answers<br/>to MySQL's try_run() checks<br/>and host builds of its tools"]
    t -->|"other targets"| zig["cargo-zigbuild's own file"]
```

| File                                                            | What it does                                                                                     |
| --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| [linux-native-toolchain.cmake](linux-native-toolchain.cmake)    | the zig compilers without `CMAKE_SYSTEM_NAME`, so that CMake builds natively                     |
| [linux-cross-toolchain.cmake](linux-cross-toolchain.cmake)      | cross-compiles like cargo-zigbuild's file, and lets MySQL's client library build too             |

Both read the compilers from the `CC_<target>` and `CXX_<target>` variables
that cargo-zigbuild sets.
