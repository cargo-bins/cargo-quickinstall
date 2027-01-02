from __future__ import annotations

import io
import tarfile
import tomllib
from functools import lru_cache

from cronjob_scripts.get_latest_version import CrateVersionDict, session


def has_installable_binary(version: CrateVersionDict, features: list[str]) -> bool:
    """
    Whether build-crate.sh installs any binary when it builds this version with `features`, which
    include `default` unless the build turns that off. Many libraries only have binaries for
    their own development, behind a feature that is not on by default.

    When in doubt it returns True, and the build finds out.
    """
    binaries = get_binaries(version["name"], version["vers"])
    if binaries is None:
        return True
    enabled = get_enabled_features(version["features"], features)
    return any(
        # build-crate.sh turns on what the binary named after the crate needs.
        name == version["name"]
        # The dependency's own features decide about `dependency/feature`.
        or all("/" in feature or feature in enabled for feature in required_features)
        for name, required_features in binaries
    )


@lru_cache
def get_binaries(crate: str, version: str) -> list[tuple[str, list[str]]] | None:
    """
    Returns the name and the `required-features` of each binary in the manifest of the published
    crate, or None if the manifest doesn't tell. crates.io has the names, but not the features.
    """
    response = session.get(
        f"https://static.crates.io/crates/{crate}/{version}/download", timeout=30
    )
    response.raise_for_status()
    root = f"{crate}-{version}"
    try:
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as tar:
            manifest = tomllib.load(tar.extractfile(f"{root}/Cargo.toml"))
            # Cargo finds more binaries by their path. Since 1.80 it lists them in the
            # manifest when it publishes a crate, and sets `autobins = false`.
            if manifest["package"].get("autobins", True) and any(
                path.startswith((f"{root}/src/main.rs", f"{root}/src/bin/"))
                for path in tar.getnames()
            ):
                return None
        return [
            (binary["name"], binary.get("required-features", []))
            for binary in manifest.get("bin", [])
        ]
    except (KeyError, ValueError, tarfile.TarError) as e:
        print(f"Failed to read the manifest of {root}: {e!r}")
        return None


def get_enabled_features(
    all_features: dict[str, list[str]], features: list[str]
) -> set[str]:
    """
    Returns `features` and all that they turn on.
    """
    enabled = set()
    todo = list(features)
    while todo:
        feature = todo.pop()
        if feature not in enabled:
            enabled.add(feature)
            todo += all_features.get(feature, [])
            # `dependency/feature` turns on the optional dependency as well.
            todo.append(feature.split("/")[0])
    return enabled
