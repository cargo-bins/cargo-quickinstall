import unittest
from unittest import mock

import requests

from cronjob_scripts import trigger_package_build
from cronjob_scripts.trigger_package_build import (
    QueueInfo,
    get_builds_in_flight,
    is_valid_crate_name,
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


class TestTriggerForTarget(unittest.TestCase):
    def setUp(self):
        patches = {
            "get_current_version_if_unbuilt": mock.Mock(
                return_value={"name": "ripgrep", "vers": "15.1.0", "features": {}}
            ),
            "get_repo_url": mock.Mock(return_value="https://github.com/o/r"),
            "get_branch": mock.Mock(return_value="main"),
            "subprocess": mock.Mock(),
        }
        for name, value in patches.items():
            patcher = mock.patch.object(trigger_package_build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_mock = patches["subprocess"].run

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

    def test_stops_after_max_skipped(self):
        def trigger(queue, index, triggered, in_flight):
            raise requests.HTTPError("503 Server Error")

        queues = [QueueInfo(type="failed", target="a", queue=[])]
        with mock.patch.object(trigger_package_build, "trigger_for_target", trigger):
            triggered, skipped = trigger_builds(queues, 100, 3, set())
        self.assertEqual(triggered, set())
        self.assertEqual(skipped, trigger_package_build.MAX_SKIPPED)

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
