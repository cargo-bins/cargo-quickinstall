from __future__ import annotations

import subprocess
import time
from functools import lru_cache


@lru_cache
def fetch_trigger_branches() -> None:
    """
    Fetch the tip of every trigger/* branch at once.

    The cronjob only reads the files at the tip, so it needs none of the history, which is tens
    of thousands of commits per branch. Fetching the branches one by one with their history took
    about half of the cronjob's time.
    """
    fetch = [
        "git",
        "fetch",
        "--depth=1",
        "origin",
        "+refs/heads/trigger/*:refs/remotes/origin/trigger/*",
    ]
    # A run that fails ends the chain of builds until the schedule fires, see trigger_builds().
    for delay in [5, 30]:
        if subprocess.run(fetch, check=False).returncode == 0:
            return
        # With --depth, a glob that matches no branch exits 1, e.g. in a fork without trigger/*
        # branches yet. ls-remote exits 2 then, and 128 if it can't reach the remote.
        list_branches = [
            "git",
            "ls-remote",
            "--exit-code",
            "origin",
            "refs/heads/trigger/*",
        ]
        if (
            subprocess.run(
                list_branches, check=False, stdout=subprocess.DEVNULL
            ).returncode
            == 2
        ):
            return
        time.sleep(delay)
    subprocess.run(fetch, check=True)


@lru_cache
def checkout_worktree_for_target(target_arch: str):
    """
    Checkout a git worktree for the given target_arch, in /tmp.

    This is required for reading the exclude files.

    This is lifted directly from the old trigger-package-build.sh script, and is only expected to
    work on linux/macos with dash/bash.
    """
    fetch_trigger_branches()
    worktree_path = f"/tmp/cargo-quickinstall-{target_arch}"
    bash_script = f"""
        set -eux

        rm -rf {worktree_path}
        git worktree remove -f {worktree_path} || true
        git branch -D "trigger/{target_arch}" || true

        git worktree add --force --force {worktree_path}
        cd {worktree_path}

        if git rev-parse --verify --quiet "refs/remotes/origin/trigger/{target_arch}" >/dev/null; then
            git checkout "origin/trigger/{target_arch}" -B "trigger/{target_arch}"
        elif ! git checkout "trigger/{target_arch}"; then
            # New branch with no history. Credit: https://stackoverflow.com/a/13969482
            git checkout --orphan "trigger/{target_arch}"
            git rm --cached -r . || true
            git commit -m "Initial Commit" --allow-empty
            git push origin "trigger/{target_arch}"
        fi
    """
    subprocess.run(bash_script, shell=True, check=True, text=True)
    return worktree_path


def main():
    import sys

    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <target_arch>")
        sys.exit(1)

    worktree_path = checkout_worktree_for_target(sys.argv[1])
    print(f"checked out to {worktree_path}")


if __name__ == "__main__":
    main()
