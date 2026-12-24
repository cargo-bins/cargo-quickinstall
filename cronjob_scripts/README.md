# Cronjob scripts

Python that decides which crates to build next, and starts their builds. The
[cronjob](../.github/workflows/cronjob.yml) runs it through `make trigger-all`.
[.github/workflows/README.md](../.github/workflows/README.md) describes the
workflows around it.

This code has some quite heavy Python dependencies and strong assumptions
about running on unix, so it never runs on the runners that build packages.

## How a run picks crates

For every target, the script builds three queues of crates, and walks them
one crate at a time until it has started `MAX_TRIGGERS` builds (the free
build slots, from the cronjob).

```mermaid
flowchart TB
    subgraph sources["Inputs"]
        stats[("stats server data<br/>installs in the last day")]
        dump[("crates.io db dump<br/>binary crates with 200,000+ downloads")]
        trig[("trigger/&lt;target&gt; branch<br/>failures + unbuildable")]
    end

    stats -->|status built-from-source or not-found| failed["failed queue<br/>(shuffled)"]
    stats -->|any status| requested["requested queue<br/>(shuffled)"]
    dump --> popular["popular queue<br/>(shuffled)"]
    trig -->|"crates with 2 failures in the last 7 day files"| drop(["left out of every queue"])

    failed --> order["failed queues first,<br/>the rest in random order"]
    requested --> order
    popular --> order
    order --> walk["round-robin: one crate from each queue"]
```

For each crate it takes off a queue:

```mermaid
flowchart TB
    crate["next crate"] --> valid{"valid crate name?"}
    valid -->|no| skip(["skip"])
    valid -->|yes| latest["latest stable version from the crates.io index<br/>(or the version someone asked for)"]
    latest --> unb{"unbuildable, or failed twice<br/>in the last 30 day files?"}
    unb -->|yes| skip
    unb -->|no| built{"tarball already in the release?"}
    built -->|yes| skip
    built -->|no| flight{"started already, by this run<br/>or a build in flight?"}
    flight -->|yes| skip
    flight -->|no| go["gh workflow run build-package.yml"]
    go --> enough{"MAX_TRIGGERS reached?"}
    enough -->|yes| stop(["done"])
    enough -->|no| crate
```

Shuffling means that every target makes some progress even when something
goes wrong or we hit rate limits, and that no state is needed to avoid
[head-of-line blocking](https://en.wikipedia.org/wiki/Head-of-line_blocking).
A crate that hits an error (say, a 503 from the index) is skipped, not fatal.
A run that skipped crates and started nothing fails, so that the older
builds of the batch know it won't count them.

Features: builds turn on every feature of the crate whose name contains
`vendored` or `bundled`, so that C dependencies are built in. A couple of
crates get special features, see `trigger_for_target()`.

## Files

| File                                                       | What it does                                                                                                   |
| ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| [trigger_package_build.py](trigger_package_build.py)       | the entry point (`trigger-package-build`): queues, checks, dispatches                                          |
| [architectures.py](architectures.py)                       | which runner OS builds each target; `TARGET_ARCH=all` means every target                                       |
| [stats.py](stats.py)                                       | queries the install reports that the stats server stores in InfluxDB                                           |
| [crates_io_popular_crates.py](crates_io_popular_crates.py) | the popular binary crates, from the crates.io database dump                                                    |
| [get_latest_version.py](get_latest_version.py)             | the latest non-yanked stable version and its features, from the crates.io index                                |
| [checkout_worktree.py](checkout_worktree.py)               | checks out `trigger/<target>` in a worktree, to read the exclude files                                         |
| [root_crate_error.py](root_crate_error.py)                 | used by the failure job: did the build fail on a compile error in the crate's own source, or find no binaries? |
| [find-common-failures.py](find-common-failures.py)         | a tool for maintainers: groups the errors of recent failed builds                                              |
| [tests/](tests/)                                           | unit tests                                                                                                     |

`architectures.py` repeats the target list in
[supported-targets](../supported-targets), and a test keeps the two in sync.

## Running it

```bash
make check-cronjob-scripts   # ruff, the unit tests and smoke runs
make help                    # the other targets, e.g. `make linux`
```

The `make` targets set up a virtualenv in `.venv` from
[requirements.txt](../requirements.txt). Triggering builds needs `gh` logged
in with access to this repository, and the stats queries need
`INFLUXDB_TOKEN`.
