import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from cronjob_scripts import trigger_package_build
from cronjob_scripts.trigger_package_build import (
    QueueInfo,
    get_builds_in_flight,
    get_current_version_if_unbuilt,
    get_excluded,
    get_unbuildable,
    is_valid_crate_name,
    is_vendored_feature,
    ordered_queues,
    trigger_builds,
    trigger_for_target,
)
from cronjob_scripts.types import CrateAndMaybeVersion


class TestIsValidCrateName(unittest.TestCase):
    def test_valid(self):
        for name in ["ripgrep", "cargo-quickinstall", "serde_json", "a", "x" * 64]:
            self.assertTrue(is_valid_crate_name(name), name)

    def test_invalid(self):
        for name in [
            "",
            "-rf",
            "../ripgrep",
            "ab/cd",
            "foo bar",
            'foo"bar',
            "foo\nbar",
            "foo$(id)",
            "x" * 65,
            "café",
        ]:
            self.assertFalse(is_valid_crate_name(name), repr(name))


class TestIsVendoredFeature(unittest.TestCase):
    def test_vendored(self):
        for name in [
            "vendored",
            "vendored-openssl",
            "sqlite-bundled",
            "bundled_sqlite",
            "bundled-sqlcipher-vendored-openssl",
        ]:
            self.assertTrue(is_vendored_feature(name), name)

    def test_not_vendored(self):
        for name in ["default", "sqlite-unbundled", "__vendored_zlib_ng"]:
            self.assertFalse(is_vendored_feature(name), name)


class TestFailures(unittest.TestCase):
    def worktree(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, text in files.items():
            (Path(tmp.name) / name).write_text(text)
        return tmp.name

    def with_quiet_days(self, files):
        """Adds 9 later days, on which a did not fail."""
        return {f"26-12-0{day}": "other 1.0.0\n" for day in range(1, 10)} | files

    def test_crate_excluded_whatever_the_version(self):
        # The first line is from before versions were recorded.
        path = self.worktree({"26-12-01": "a\nb 1.0.0\n", "26-12-02": "a 1.0.1\n"})
        self.assertEqual(get_excluded(path), {"a"})

    def test_crate_excluded_for_7_days(self):
        files = {f"26-12-0{day}": "" for day in range(2, 8)}
        path = self.worktree({"26-12-01": "a 1.0.0\na 1.0.0\n"} | files)
        self.assertEqual(get_excluded(path), {"a"})
        path = self.worktree({"26-11-30": "a 1.0.0\na 1.0.0\n", "26-12-01": ""} | files)
        self.assertEqual(get_excluded(path), set())

    def test_version_stays_unbuildable_after_the_crate_is_not_excluded(self):
        path = self.worktree(self.with_quiet_days({"26-11-30": "a 1.0.0\n"}))
        self.assertNotIn("a", get_excluded(path))
        unbuildable = get_unbuildable(path)
        self.assertIn(("a", "1.0.0"), unbuildable)
        self.assertNotIn(("a", "1.0.1"), unbuildable)

    def test_old_failures_do_not_count(self):
        days = {f"26-11-{day:02}": "" for day in range(1, 31)}
        path = self.worktree({"26-10-31": "a 1.0.0\n"} | days)
        self.assertEqual(get_unbuildable(path), frozenset())

    def test_unbuildable_file(self):
        path = self.worktree({"unbuildable": "a 1.0.0\n", "26-12-01": "a\na\n"})
        self.assertEqual(get_unbuildable(path), {("a", "1.0.0")})


class TestGetCurrentVersionIfUnbuilt(unittest.TestCase):
    def test_only_uploaded_tarballs_count(self):
        version = {"name": "a", "vers": "1.0.0", "features": {}}
        for state, expected in [("uploaded", None), ("starter", version)]:
            assets = [{"name": "a-1.0.0-t.tar.gz", "state": state}]
            with (
                mock.patch.object(
                    trigger_package_build, "get_latest_version", return_value=version
                ),
                mock.patch.object(
                    trigger_package_build, "get_assets_for_tag", return_value=assets
                ),
            ):
                actual = get_current_version_if_unbuilt(
                    "https://github.com/o/r", "a", "t"
                )
            self.assertEqual(actual, expected, state)


class TestTriggerForTarget(unittest.TestCase):
    def setUp(self):
        patches = {
            "get_current_version_if_unbuilt": mock.Mock(
                return_value={"name": "ripgrep", "vers": "15.1.0", "features": {}}
            ),
            "get_repo_url": mock.Mock(return_value="https://github.com/o/r"),
            "get_branch": mock.Mock(return_value="main"),
            "has_installable_binary": mock.Mock(return_value=True),
            "subprocess": mock.Mock(),
        }
        for name, value in patches.items():
            patcher = mock.patch.object(trigger_package_build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_mock = patches["subprocess"].run
        self.get_version = patches["get_current_version_if_unbuilt"]
        self.has_installable_binary = patches["has_installable_binary"]

    def queue(self, type, target="x86_64-unknown-linux-gnu"):
        return QueueInfo(
            type=type,
            target=target,
            queue=[CrateAndMaybeVersion(crate="ripgrep", version=None)],
        )

    def test_triggers_once_per_run(self):
        # "requested" has everything in "failed", so a run sees a crate twice.
        triggered = set()
        trigger_for_target(self.queue("failed"), 0, triggered, set())
        trigger_for_target(self.queue("requested"), 0, triggered, set())
        self.assertEqual(self.run_mock.call_count, 1)
        self.assertEqual(triggered, {("ripgrep", "15.1.0", "x86_64-unknown-linux-gnu")})

    def test_triggers_each_target(self):
        triggered = set()
        for target in ["x86_64-unknown-linux-gnu", "aarch64-apple-darwin"]:
            trigger_for_target(self.queue("failed", target), 0, triggered, set())
        self.assertEqual(self.run_mock.call_count, 2)
        self.assertEqual(
            triggered,
            {
                ("ripgrep", "15.1.0", "x86_64-unknown-linux-gnu"),
                ("ripgrep", "15.1.0", "aarch64-apple-darwin"),
            },
        )

    def test_skips_builds_in_flight(self):
        triggered = set()
        trigger_for_target(self.queue("failed"), 0, triggered, {("ripgrep", "15.1.0")})
        self.run_mock.assert_not_called()
        self.assertEqual(triggered, set())

    def test_skips_crates_without_installable_binary(self):
        self.has_installable_binary.return_value = False
        triggered = set()
        trigger_for_target(self.queue("failed"), 0, triggered, set())
        self.run_mock.assert_not_called()
        self.assertEqual(triggered, set())

    def test_features_of_the_build(self):
        for crate, expected in [
            ("ripgrep", {"vendored", "default"}),
            ("gitoxide", {"max-pure"}),
        ]:
            version = {"name": crate, "vers": "1.0.0", "features": {"vendored": []}}
            self.get_version.return_value = version
            queue = self.queue("failed")
            queue.queue[0]["crate"] = crate
            trigger_for_target(queue, 0, set(), set())
            _, features = self.has_installable_binary.call_args.args
            self.assertEqual(set(features), expected, crate)


class TestTriggerBuilds(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(trigger_package_build.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_skips_crates_that_error(self):
        # A 503 from the index for the first queue must not end the run.
        def trigger(queue, index, triggered, in_flight):
            if queue.target == "a":
                raise requests.HTTPError("503 Server Error")
            triggered.add(("ripgrep", "15.1.0", queue.target))

        queues = [
            QueueInfo(type="failed", target=target, queue=[])
            for target in ["a", "b", "c"]
        ]
        with mock.patch.object(trigger_package_build, "trigger_for_target", trigger):
            triggered, skipped = trigger_builds(queues, 0, 3, set())
        self.assertEqual(
            triggered, {("ripgrep", "15.1.0", "b"), ("ripgrep", "15.1.0", "c")}
        )
        self.assertEqual(skipped, 1)

    def test_stops_at_max_triggers(self):
        def trigger(queue, index, triggered, in_flight):
            triggered.add(("ripgrep", str(index), queue.target))

        queues = [QueueInfo(type="failed", target="a", queue=[])]
        with mock.patch.object(trigger_package_build, "trigger_for_target", trigger):
            triggered, skipped = trigger_builds(queues, 10, 3, set())
        self.assertEqual(len(triggered), 3)
        self.assertEqual(skipped, 0)


class TestOrderedQueues(unittest.TestCase):
    def test_failed_first(self):
        targets = [
            "x86_64-unknown-linux-gnu",
            "aarch64-apple-darwin",
            "x86_64-pc-windows-msvc",
        ]
        queues = [
            QueueInfo(type=type, target=target, queue=[])
            for target in targets
            for type in ["failed", "requested", "popular"]
        ]
        for _ in range(20):
            ordered = ordered_queues(queues)
            self.assertEqual([queue.type for queue in ordered[:3]], ["failed"] * 3)
            self.assertCountEqual(ordered, queues)

    def test_shuffles_targets(self):
        queues = [
            QueueInfo(type="failed", target=str(target), queue=[])
            for target in range(10)
        ]
        orders = {
            tuple(queue.target for queue in ordered_queues(queues)) for _ in range(20)
        }
        self.assertGreater(len(orders), 1)


class TestGetBuildsInFlight(unittest.TestCase):
    def test_parses_titles(self):
        titles = '["Build Package ripgrep 15.1.0 (ubuntu-latest)", "Build package"]'
        with mock.patch.dict("os.environ", {"BUILDS_IN_FLIGHT": titles}):
            self.assertEqual(get_builds_in_flight(), {("ripgrep", "15.1.0")})

    def test_unset(self):
        with mock.patch.dict("os.environ", {"BUILDS_IN_FLIGHT": ""}):
            self.assertEqual(get_builds_in_flight(), set())
