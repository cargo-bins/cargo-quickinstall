#!/usr/bin/env python3
"""Repacks the V7 tarballs of old releases as ustar, see repack-v7.yml.

Packages built before #745 are V7 tarballs. Strict tar readers refuse V7, so
cargo-binstall keeps a decoder for it only for these. This rewrites each one as
ustar with the same members: name, bytes, mode, ids and mtime, and replaces it
and its signature in place.

    prune LIST           delete the releases and tarballs LIST names first
    pick LIMIT OUT       list up to LIMIT V7 tarballs, most downloaded first
    repack LIST DIR      verify the old signature, repack into DIR
    replace LIST DIR     swap the repacked tarballs and their new signatures in

`prune`, `pick` and `replace` call the API with $GH_TOKEN for
$GITHUB_REPOSITORY. With $DRY_RUN set, they only print what they would change.
Standard library only, plus the minisign binary.
"""

import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

# #745 merged then. Every tarball uploaded later is ustar, and every one
# before is V7; repack checks the header anyway.
CUTOFF = "2026-11-25T10:59:53Z"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "cargo-bins/cargo-quickinstall")
PUBKEY = os.path.join(os.path.dirname(__file__), "..", "..", "minisign.pub")
# Requests left for the builds, which share the GITHUB_TOKEN limit, see
# cronjob.yml.
RESERVE = 400
# Each tarball takes four writes: two deletes and two uploads.
WRITES_PER_TARBALL = 4
WRITE_INTERVAL = 1.0


def request(method, url, data=None, content_type=None):
    if method != "GET" and os.environ.get("DRY_RUN"):
        print(f"dry run: {method} {url}")
        return None
    if method != "GET":
        # Secondary rate limit: at most 80 content-creating requests a minute.
        time.sleep(WRITE_INTERVAL)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if content_type:
        req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = resp.read()
    return json.loads(body) if body else None


def set_output(name, value):
    print(f"{name}={value}")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"{name}={value}\n")


def download(url):
    # Release downloads are public: never send the token to the CDN.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=300) as resp:
                return resp.read()
        except urllib.error.URLError:
            if attempt == 2:
                raise
            time.sleep(5)


def remaining_requests():
    return request("GET", f"{API}/rate_limit")["resources"]["core"]["remaining"]


def list_releases():
    """Returns the releases, and whether that is all of them."""
    releases = []
    page = 1
    while True:
        try:
            batch = request(
                "GET", f"{API}/repos/{REPO}/releases?per_page=100&page={page}"
            )
        except urllib.error.HTTPError as e:
            # The list stops at 10,000 releases.
            if e.code != 422:
                raise
            return releases, False
        if not batch:
            return releases, True
        releases += batch
        page += 1


def tarballs(rel):
    return [a for a in rel["assets"] if a["name"].endswith(".tar.gz")]


def used_since(tars, downloads):
    """Whether the tarballs were downloaded or rebuilt since LIST was made."""
    return (
        sum(a["download_count"] for a in tars) > downloads
        or any(a["created_at"] >= CUTOFF for a in tars)
    )


def prune(listing):
    budget = remaining_requests() - RESERVE
    releases, complete = list_releases()
    budget -= len(releases) // 100 + 1
    by_tag = {rel["tag_name"]: rel for rel in releases}
    finished = True
    with open(listing) as f:
        lines = [l.split() for l in f if l.strip() and not l.startswith("#")]
    for line in lines:
        tag = line[0]
        rel = by_tag.get(tag)
        if rel is None:
            # Not listed: gone, or past the 10,000 the list shows.
            finished &= complete
            continue
        if len(line) == 2:
            if used_since(tarballs(rel), int(line[1])):
                print(f"keep {tag}: used since")
                continue
            if budget < 1:
                finished = False
                break
            delete_release(rel["id"])
            budget -= 1
            print(f"deleted {tag}")
        else:
            name = line[1]
            assets = {a["name"]: a for a in rel["assets"]}
            a = assets.get(name)
            if a is None:
                continue
            if used_since([a], int(line[2])):
                print(f"keep {name}: used since")
                continue
            if budget < 2:
                finished = False
                break
            # Signature first, see replace().
            if name + ".sig" in assets:
                delete(assets[name + ".sig"]["id"])
            delete(a["id"])
            budget -= 2
            print(f"deleted {name}")
    set_output("done", "true" if finished else "false")


def pick(limit, out):
    remaining = remaining_requests()
    releases, complete = list_releases()
    remaining -= len(releases) // 100 + 1
    if not complete:
        print("::warning::releases past the first 10,000 are not listed")
    picked = []
    for rel in releases:
        assets = {a["name"]: a for a in rel["assets"]}
        for name, a in assets.items():
            if not name.endswith(".tar.gz") or a["created_at"] >= CUTOFF:
                continue
            sig = assets.get(name + ".sig")
            if sig is None:
                # Nothing to verify it against, so leave it alone.
                print(f"skip {name}: not signed")
                continue
            picked.append(
                {
                    "tag": rel["tag_name"],
                    "release_id": rel["id"],
                    "name": name,
                    "id": a["id"],
                    "url": a["browser_download_url"],
                    "sig_id": sig["id"],
                    "sig_url": sig["browser_download_url"],
                    "downloads": a["download_count"],
                }
            )
    budget = max(0, (remaining - RESERVE) // WRITES_PER_TARBALL)
    picked.sort(key=lambda a: -a["downloads"])
    print(f"{len(picked)} V7 tarballs left, {remaining} requests left")
    picked = picked[: min(limit, budget)]
    with open(out, "w") as f:
        json.dump(picked, f)
    set_output("count", len(picked))


def members(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return [
            (m.name, m.size, m.mode, m.uid, m.gid, m.mtime,
             hashlib.sha256(tar.extractfile(m).read()).hexdigest())
            for m in tar
        ]


def to_ustar(data):
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tin, tarfile.open(
        fileobj=out, mode="w", format=tarfile.USTAR_FORMAT
    ) as tout:
        for m in tin:
            if not m.isreg():
                raise ValueError(f"{m.name!r} is not a regular file")
            n = tarfile.TarInfo(m.name)
            n.size, n.mode, n.uid, n.gid, n.mtime = m.size, m.mode, m.uid, m.gid, m.mtime
            # Like --numeric-owner in build-crate.sh.
            n.uname = n.gname = ""
            tout.addfile(n, tin.extractfile(m))
    return gzip.compress(out.getvalue(), compresslevel=9, mtime=0)


def repack(listing, out_dir):
    with open(listing) as f:
        assets = json.load(f)
    os.makedirs(out_dir, exist_ok=True)
    done = []
    for a in assets:
        name = a["name"]
        data = download(a["url"])
        sig = download(a["sig_url"])
        old = os.path.join(out_dir, name + ".old")
        with open(old, "wb") as f:
            f.write(data)
        with open(old + ".sig", "wb") as f:
            f.write(sig)
        # Only re-sign what the key already signed.
        ok = subprocess.run(
            ["minisign", "-V", "-q", "-p", PUBKEY, "-m", old, "-x", old + ".sig"],
            stdout=subprocess.DEVNULL,
        ).returncode == 0
        os.remove(old)
        os.remove(old + ".sig")
        if not ok:
            print(f"::warning::skip {name}: the signature does not verify")
            continue
        header = gzip.decompress(data)[:512]
        if header[257:265] != b"\0" * 8:
            print(f"skip {name}: not V7")
            continue
        try:
            new = to_ustar(data)
        except (ValueError, tarfile.TarError) as e:
            print(f"::warning::skip {name}: {e}")
            continue
        if members(new) != members(data):
            print(f"::warning::skip {name}: members differ after repacking")
            continue
        with open(os.path.join(out_dir, name), "wb") as f:
            f.write(new)
        done.append(a)
        print(f"repacked {name}")
    with open(os.path.join(out_dir, "list.json"), "w") as f:
        json.dump(done, f)
    set_output("count", len(done))


def upload(a, path, name):
    with open(path, "rb") as f:
        data = f.read()
    request(
        "POST",
        f"{UPLOADS}/repos/{REPO}/releases/{a['release_id']}/assets?name={name}",
        data=data,
        content_type="application/octet-stream",
    )


def delete(asset_id):
    request("DELETE", f"{API}/repos/{REPO}/releases/assets/{asset_id}")


def delete_release(release_id):
    # Keeps the tag, so that a rebuild of the version reuses it.
    request("DELETE", f"{API}/repos/{REPO}/releases/{release_id}")


def replace(listing, out_dir):
    with open(listing) as f:
        assets = json.load(f)
    failed = 0
    for a in assets:
        name = a["name"]
        path = os.path.join(out_dir, name)
        sig = path + ".sig"
        if not (os.path.exists(path) and os.path.exists(sig)):
            print(f"::warning::skip {name}: not signed")
            continue
        if subprocess.run(
            ["minisign", "-V", "-q", "-p", PUBKEY, "-m", path, "-x", sig],
            stdout=subprocess.DEVNULL,
        ).returncode != 0:
            print(f"::error::skip {name}: the new signature does not verify")
            failed += 1
            continue
        # Signature first: while it is missing, clients install the old
        # tarball unverified, as they do any unsigned one, and they never see
        # the new tarball with the old signature. While the tarball is
        # missing, cargo-binstall falls back to its next strategy.
        try:
            delete(a["sig_id"])
            delete(a["id"])
            upload(a, path, name)
            upload(a, sig, name + ".sig")
        except urllib.error.HTTPError as e:
            # A missing tarball gets rebuilt once someone asks for it.
            print(f"::error::{name}: {e.code} {e.reason}")
            failed += 1
            continue
        print(f"replaced {name}")
    return 1 if failed else 0


def main():
    cmd, *args = sys.argv[1:]
    if cmd == "prune":
        prune(*args)
    elif cmd == "pick":
        pick(int(args[0]), args[1])
    elif cmd == "repack":
        repack(*args)
    elif cmd == "replace":
        return replace(*args)
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
