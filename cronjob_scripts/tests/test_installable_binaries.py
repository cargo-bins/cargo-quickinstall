import io
import tarfile
import unittest
from unittest import mock

from cronjob_scripts import installable_binaries
from cronjob_scripts.installable_binaries import (
    get_binaries,
    get_enabled_features,
    has_installable_binary,
)


def crate_file(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, content in files.items():
            info = tarfile.TarInfo(f"a-1.0.0/{path}")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content.encode()))
    return buffer.getvalue()


class TestHasInstallableBinary(unittest.TestCase):
    def check(self, binaries, features=None) -> bool:
        version = {"name": "a", "vers": "1.0.0", "features": features or {}}
        with mock.patch.object(
            installable_binaries, "get_binaries", return_value=binaries
        ):
            return has_installable_binary(version, ["default"])

    def test_no_binary(self):
        self.assertFalse(self.check([]))

    def test_feature_off_by_default(self):
        self.assertFalse(self.check([("tool", ["cli"])], {"cli": []}))

    def test_feature_on_by_default(self):
        features = {"default": ["std"], "std": ["cli"], "cli": []}
        self.assertTrue(self.check([("tool", ["cli"])], features))

    def test_one_binary_is_enough(self):
        self.assertTrue(self.check([("dev", ["dev"]), ("tool", [])]))

    def test_binary_named_after_the_crate(self):
        self.assertTrue(self.check([("a", ["cli"])], {"cli": []}))

    def test_in_doubt(self):
        self.assertTrue(self.check(None))
        self.assertTrue(self.check([("tool", ["tokio/rt"])]))


class TestGetBinaries(unittest.TestCase):
    def get(self, files):
        get_binaries.cache_clear()
        self.addCleanup(get_binaries.cache_clear)
        response = mock.Mock(content=crate_file(files))
        with mock.patch.object(
            installable_binaries.session, "get", return_value=response
        ):
            return get_binaries("a", "1.0.0")

    def test_reads_manifest(self):
        manifest = """
            package = { name = "a", autobins = false }
            bin = [{ name = "b" }, { name = "c", required-features = ["cli"] }]
        """
        files = {"Cargo.toml": manifest, "src/main.rs": ""}
        self.assertEqual(self.get(files), [("b", []), ("c", ["cli"])])

    def test_library(self):
        manifest = 'package = { name = "a", autobins = false }'
        self.assertEqual(self.get({"Cargo.toml": manifest}), [])

    def test_binaries_not_in_the_manifest(self):
        files = {"Cargo.toml": '[package]\nname = "a"', "src/main.rs": ""}
        self.assertIsNone(self.get(files))

    def test_broken_manifest(self):
        for files in [
            {},
            {"Cargo.toml": "["},
            {"Cargo.toml": ""},
            {"Cargo.toml": "package = 1"},
        ]:
            self.assertIsNone(self.get(files), files)


class TestGetEnabledFeatures(unittest.TestCase):
    def test_follows_features(self):
        features = {"default": ["a"], "a": ["default", "b/c", "d?/e", "dep:f"]}
        enabled = get_enabled_features(features, ["default"])
        self.assertLessEqual({"default", "a", "b"}, enabled)
        self.assertTrue(enabled.isdisjoint({"d", "f"}))
