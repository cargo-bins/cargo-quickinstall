# Windows sandbox

Packages for Windows targets are built on GitHub's Windows runners, in an
[AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-isolation)
of a separate local user. [build-version.sh](../build-version.sh) runs
[build.ps1](build.ps1) when `SANDBOX` is set, as the build job does. Why the
build needs a sandbox at all is in [SECURITY.md](../SECURITY.md).

## What it keeps out

The runner user is an administrator, and the runner's credentials (a token
that can write Actions caches and artifacts of the run) sit in
`C:\actions-runner`, which every user can read and write by default. So:

- the build runs as a new local user, made for this build only, who is not an
  administrator;
- `C:\actions-runner` and the runner's work directory lose the access that
  every user inherits;
- the build runs in an AppContainer of that user. That runs at Low
  integrity, so it can't write to anything labelled Medium, and it can only
  open what grants access to the AppContainer: the system and Program Files
  for reading, the tools that builds need, and a work directory made for it;
- it gets the runner's environment without `GITHUB_*`, `ACTIONS_*`,
  `RUNNER_*`, `INPUT_*` and the runner's Rust settings;
- the AppContainer gets the `internetClient` capability in the fetch phase
  only, so the build phase has no network. That needs the Windows Firewall
  service, so the build refuses to run without it.

```mermaid
flowchart TB
    subgraph runner["runner user (administrator)"]
        build["build.ps1"]
        creds["C:\actions-runner<br/>credentials"]
    end
    subgraph user["build user qibuildXXXXXXXX"]
        run["run.ps1"]
        subgraph ac["AppContainer, Low integrity, job object"]
            bc["build-crate.ps1"]
        end
    end
    work[("C:\qibuildXXXXXXXX\work<br/>the only place it can write")]

    build -->|"start as the build user"| run
    run -->|"AppContainer.cs:<br/>CreateProcess in the container"| bc
    bc --> work
    bc -.-x|"no access"| creds
    build -->|"copy the tarball out"| work
```

## How a build runs

```mermaid
sequenceDiagram
    participant B as build.ps1<br/>(runner user)
    participant F as AppContainer<br/>fetch, internetClient
    participant C as AppContainer<br/>build, no network

    B->>B: close C:\actions-runner and the work dir,<br/>create the build user and its directories
    B->>F: run.ps1 -Phase fetch
    Note over F: install Rust, download the crate<br/>and everything it can depend on
    F-->>B: the job object kills what it started
    B->>C: run.ps1 -Phase build
    Note over C: cargo install offline:<br/>build scripts and proc macros run here
    C-->>B: the job object kills what it started
    B->>B: kill every process of the build user,<br/>copy the tarball, only if it is a regular file
```

## Files

| File                                 | What it does                                                                     |
| ------------------------------------ | -------------------------------------------------------------------------------- |
| [build.ps1](build.ps1)               | sets up the user, directories and access, runs both phases, copies the tarball out |
| [run.ps1](run.ps1)                   | runs one phase in the AppContainer, as the build user                            |
| [AppContainer.cs](AppContainer.cs)   | creates the AppContainer and starts a process in it, inside a job object         |
| [build-crate.ps1](build-crate.ps1)   | the Windows version of [build-crate.sh](../build-crate.sh)                        |

`build-crate.sh` can't run in the AppContainer: Git's bash fails at Low
integrity. So `build-crate.ps1` does the same in PowerShell, and the two must
be kept in step.
