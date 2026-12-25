import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cronjob_scripts import checkout_worktree
from cronjob_scripts.checkout_worktree import checkout_worktree_for_target


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class TestCheckoutWorktree(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        env = {
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

        # An origin with main and a trigger branch with some history.
        self.origin = tmp / "origin.git"
        git("init", "--bare", "--initial-branch=main", str(self.origin), cwd=tmp)
        seed = tmp / "seed"
        git("clone", self.origin.as_uri(), str(seed), cwd=tmp)
        git("commit", "--allow-empty", "-m", "main", cwd=seed)
        git("push", "origin", "main", cwd=seed)
        git("checkout", "--orphan", "trigger/test-old", cwd=seed)
        for day in ["26-11-28", "26-11-29"]:
            (seed / day).write_text("ripgrep\n")
            git("add", day, cwd=seed)
            git("commit", "-m", day, cwd=seed)
        git("push", "origin", "trigger/test-old", cwd=seed)

        # The cronjob's checkout: main only, shallow, as actions/checkout leaves it.
        self.clone = tmp / "clone"
        git("clone", "--depth=1", self.origin.as_uri(), str(self.clone), cwd=tmp)
        cwd = os.getcwd()
        os.chdir(self.clone)
        self.addCleanup(os.chdir, cwd)

        for cached in [
            checkout_worktree.fetch_trigger_branches,
            checkout_worktree.checkout_worktree_for_target,
        ]:
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        for target in ["test-old", "test-new"]:
            self.addCleanup(shutil.rmtree, f"/tmp/cargo-quickinstall-{target}", True)

    def test_existing_branch(self):
        path = Path(checkout_worktree_for_target("test-old"))
        self.assertEqual(
            sorted(p.name for p in path.iterdir() if p.name != ".git"),
            ["26-11-28", "26-11-29"],
        )
        # Only the tip, not the history.
        self.assertEqual(git("rev-list", "--count", "HEAD", cwd=path), "1")

    def test_new_branch(self):
        path = Path(checkout_worktree_for_target("test-new"))
        self.assertEqual([p.name for p in path.iterdir() if p.name != ".git"], [])
        git("rev-parse", "--verify", "refs/heads/trigger/test-new", cwd=self.origin)

    def test_no_trigger_branches(self):
        # A fork has none yet, and the glob in the shallow fetch then matches nothing.
        git("push", "origin", "--delete", "trigger/test-old", cwd=self.clone)
        path = Path(checkout_worktree_for_target("test-new"))
        self.assertEqual([p.name for p in path.iterdir() if p.name != ".git"], [])
        git("rev-parse", "--verify", "refs/heads/trigger/test-new", cwd=self.origin)

    def test_retries_a_failed_fetch(self):
        # The remote can't be reached the first time.
        git("remote", "set-url", "origin", "/nonexistent", cwd=self.clone)

        def restore(_):
            git("remote", "set-url", "origin", self.origin.as_uri(), cwd=self.clone)

        with mock.patch.object(checkout_worktree.time, "sleep", side_effect=restore):
            path = Path(checkout_worktree_for_target("test-old"))
        self.assertTrue((path / "26-11-29").exists())

    def test_gives_up_when_the_fetch_keeps_failing(self):
        git("remote", "set-url", "origin", "/nonexistent", cwd=self.clone)
        with (
            mock.patch.object(checkout_worktree.time, "sleep"),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            checkout_worktree_for_target("test-old")

    def test_fetches_once(self):
        with mock.patch.object(
            checkout_worktree.subprocess, "run", wraps=subprocess.run
        ) as run:
            checkout_worktree_for_target("test-old")
            checkout_worktree_for_target("test-new")
        fetches = [c for c in run.call_args_list if c.args[0][:2] == ["git", "fetch"]]
        self.assertEqual(len(fetches), 1)


if __name__ == "__main__":
    unittest.main()
