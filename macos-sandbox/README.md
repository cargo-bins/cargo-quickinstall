# macOS sandbox

Packages for macOS targets are built on GitHub's macOS runners, as a separate
user under a Seatbelt (`sandbox-exec`) profile. [build-version.sh](../build-version.sh) runs
[build.sh](build.sh) when `SANDBOX` is set, as the build job does. There is
no Docker on macOS runners, so this is the macOS take on the
[Linux sandbox](../sandbox/README.md). Why the build needs a sandbox at all
is in [SECURITY.md](../SECURITY.md).

## What it keeps out

The runner user has passwordless sudo, and the runner's credentials (a token
that can write Actions caches and artifacts of the run) sit in its home. The
build:

- runs as a new user, made for this build only, with no sudo;
- can't read or write the runner's home, both because of the profile and
  because of the home's permissions;
- can only write to its own home and the temporary directories;
- can't run setuid or setgid programs, `sudo`, `su`, `login` or `osascript`;
- gets none of the runner's environment (`env -i`);
- has no network in its build phase.

## How a build runs

```mermaid
sequenceDiagram
    participant R as build.sh<br/>(runner user)
    participant U as build user<br/>build.sb
    participant O as build user<br/>build.sb + offline.sb

    R->>R: create user qibuildXXXXXXXX,<br/>chmod 700 the runner's home
    R->>R: copy the scripts to a root-owned<br/>directory in /private/tmp
    R->>U: sudo -u user env -i sandbox-exec
    Note over U: install Rust with rustup,<br/>build-crate.sh PHASE=fetch
    R->>R: kill every process of the build user
    R->>O: sudo -u user env -i sandbox-exec
    Note over O: build-crate.sh PHASE=build:<br/>build scripts and proc macros run, no network
    R->>R: kill every process of the build user
    O-->>R: tarball, copied out only if it is a regular file
```

Killing the build user's processes between the two runs matters: anything
left over from the fetch phase still has network.

## Files

| File                     | What it does                                                                                                     |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| [build.sh](build.sh)     | creates the user, runs both phases, copies the tarball out                                                       |
| [build.sb](build.sb)     | the profile for both phases: allow by default, deny the runner's home, writes elsewhere and privilege escalation |
| [offline.sb](offline.sb) | appended to `build.sb` for the build phase: deny all network                                                     |

The profile starts from "allow everything" and denies what the build must not
reach, so that Xcode's toolchain (`xcrun`, `clang`, the SDKs) keeps working.
