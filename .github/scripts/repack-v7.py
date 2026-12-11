#!/usr/bin/env python3
"""Repacks the V7 tarballs of old releases as ustar, see repack-v7.yml.

    prune LIST               delete a batch of the releases and tarballs LIST
                             names; sets `done` once none is left
    repack LIMIT DIR         repack the LIMIT most downloaded V7 tarballs left
                             into DIR, with the same members; sets `left` to
                             how many it did not get to
    replace DIR              swap them and their new signatures in

`prune` and `replace` call the API with $GH_TOKEN for $GITHUB_REPOSITORY; with
$DRY_RUN set they only print what they would change. Standard library only,
plus the minisign binary for `repack`.
"""

import gzip
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# #745 merged then: every tarball uploaded before is V7, every one after ustar.
CUTOFF = "2026-11-25T10:59:53Z"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "cargo-bins/cargo-quickinstall")
PUBKEY = os.path.join(os.path.dirname(__file__), "..", "..", "minisign.pub")
DRY_RUN = bool(os.environ.get("DRY_RUN"))
# GITHUB_TOKEN requests left for the builds, which share the limit.
RESERVE = 400
# The secondary rate limit allows 500 content-creating requests an hour, and
# the builds upload too.
MAX_WRITES = 300
# Replace uploads the new pair under these names, then swaps it in.
TEMP = ".repack"


def set_output(name, value):
    print(f"{name}={value}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as f:
        f.write(f"{name}={value}\n")


def api(method, url, data=None, content_type="application/json"):
    if method != "GET":
        if DRY_RUN:
            print(f"dry run: {method} {url}")
            return None
        # Secondary rate limit: 80 content-creating requests a minute.
        time.sleep(1)
    if not url.startswith("https://"):
        url = f"{API}/repos/{REPO}/{url}"
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    req.add_header("Content-Type", content_type)
    if hasattr(data, "fileno"):
        # An upload, streamed from the file.
        req.add_header("Content-Length", str(os.fstat(data.fileno()).st_size))
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read()
            return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            # An earlier try went through after all.
            if method == "DELETE" and e.code == 404 and attempt:
                return None
            if e.code < 500 or method == "POST" or attempt == 2:
                raise
        except (OSError, http.client.HTTPException):
            # A dropped connection, a timeout or a body cut off.
            if method == "POST" or attempt == 2:
                raise
        time.sleep(30)


def budget(cost):
    """How many steps of cost requests the rate limit leaves room for."""
    left = api("GET", f"{API}/rate_limit")["resources"]["core"]["remaining"]
    return max(0, min(left - RESERVE, MAX_WRITES) // cost)


def releases():
    """Returns the releases, and whether that is all of them: the list stops
    at 10,000."""
    found = {}
    for page in range(1, 101):
        batch = api("GET", f"releases?per_page=100&page={page}")
        if not batch:
            return list(found.values()), True
        # A release made while listing shifts the pages.
        found.update((rel["id"], rel) for rel in batch)
    return list(found.values()), False


def prune(listing):
    all_releases, complete = releases()
    # Concurrent builds made two releases for some tags.
    by_tag = {}
    for rel in all_releases:
        by_tag.setdefault(rel["tag_name"], []).append(rel)
    # A dict, as two lines can name the same asset through both releases.
    deletes = {}
    with open(listing) as f:
        lines = [l.split() for l in f if l.strip() and not l.startswith("#")]
    for tag, *name in lines:
        rels = by_tag.get(tag, [])
        if name:
            # Signature first, see replace(); it may be in the other release
            # of the tag. A ustar rebuild is newer than CUTOFF.
            for n in (name[0] + ".sig", name[0]):
                for a in (a for rel in rels for a in rel["assets"]):
                    if a["name"] == n and a["created_at"] < CUTOFF:
                        deletes[f"releases/assets/{a['id']}"] = n
        else:
            for rel in rels:
                # Keeps a release rebuilt since, and the tag, which a rebuild
                # of the version reuses.
                # An empty one may be a rebuild that has not uploaded yet.
                if rel["assets"] and all(a["created_at"] < CUTOFF for a in rel["assets"]):
                    deletes[f"releases/{rel['id']}"] = tag
    batch = list(deletes.items())[: budget(1)]
    print(f"{len(deletes)} releases and tarballs to delete, deleting {len(batch)}")
    for url, what in batch:
        api("DELETE", url)
        print(f"deleted {what}")
    # Repack starts in the next run, so that a run writes at most MAX_WRITES.
    set_output("done", str(complete and not deletes).lower())


def download(url, path):
    # Release downloads are public: never send the token to the CDN.
    with urllib.request.urlopen(url, timeout=300) as resp, open(path, "wb") as f:
        shutil.copyfileobj(resp, f)
        # Unlike read(), copyfileobj() takes a body cut off for its end.
        if resp.length:
            raise http.client.IncompleteRead(b"", resp.length)


def verified(path, name):
    """Whether path.sig is the key's signature of the file at path, made for
    a file called name, as cargo-binstall checks."""
    sig = path + ".sig"
    cmd = ["minisign", "-V", "-q", "-p", PUBKEY, "-m", path, "-x", sig]
    if subprocess.run(cmd, stdout=subprocess.DEVNULL).returncode:
        return False
    with open(sig, errors="replace") as f:
        comment = f.read().splitlines()[2]
    return f"file:{name}" in comment.removeprefix("trusted comment: ").split("\t")


def members(path):
    with tarfile.open(path, "r:gz") as tar:
        return [
            (m.isreg(), m.name, m.size, m.mode, m.uid, m.gid, m.mtime,
             m.isreg() and hashlib.file_digest(tar.extractfile(m), "sha256").hexdigest())
            for m in tar
        ]


def to_ustar(src, dst):
    with (
        tarfile.open(src, "r:gz") as tin,
        open(dst, "wb") as f,
        # No file name or time in the gzip header.
        gzip.GzipFile(filename="", mode="wb", fileobj=f, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tout,
    ):
        for m in tin:
            n = tarfile.TarInfo(m.name)
            n.size, n.mode, n.uid, n.gid, n.mtime = m.size, m.mode, m.uid, m.gid, m.mtime
            # A regular file, with no user or group name, like build-crate.sh
            # makes. members() tells if m was something else.
            tout.addfile(n, tin.extractfile(m) if m.isreg() else io.BytesIO(bytes(m.size)))


def repack(limit, out_dir):
    tars = []
    for rel in releases()[0]:
        assets = {a["name"]: a for a in rel["assets"]}
        for name, a in assets.items():
            if name.endswith(TEMP):
                print(f"::error::{name}: a swap stopped halfway, see repack-v7.yml")
            elif name.endswith(".tar.gz") and a["created_at"] < CUTOFF and name + TEMP not in assets:
                if name + ".sig" not in assets:
                    print(f"::warning::{name} is not signed, add it to prune.txt on repack-v7-data and bump the pin in repack-v7.yml")
                else:
                    tars.append((a, assets[name + ".sig"], rel["id"]))
    tars.sort(key=lambda t: -t[0]["download_count"])
    # Replace makes 6 writes per tarball.
    limit = min(limit, budget(6))
    print(f"{len(tars)} V7 tarballs left, repacking {limit}")
    os.makedirs(out_dir, exist_ok=True)
    old = os.path.join(tempfile.mkdtemp(), "old.tar.gz")
    done = []
    tried = 0
    for a, sig, release_id in tars:
        if len(done) == limit:
            break
        tried += 1
        name = a["name"]
        download(a["browser_download_url"], old)
        download(sig["browser_download_url"], old + ".sig")
        # Only re-sign what the key already signed, for this file.
        if not verified(old, name):
            print(f"::warning::skip {name}: the signature does not verify")
            continue
        new = os.path.join(out_dir, name)
        to_ustar(old, new)
        if members(new) != members(old):
            print(f"::warning::skip {name}: not only regular files")
            os.remove(new)
            continue
        done.append({"release_id": release_id, "name": name, "old": [sig["id"], a["id"]]})
        print(f"repacked {name}")
    with open(os.path.join(out_dir, "list.json"), "w") as f:
        json.dump(done, f)
    set_output("count", len(done))
    # The ones skipped above stay V7, and the next run would skip them again.
    set_output("left", len(tars) - tried)


def upload(release_id, path, name):
    # `+`, as in cargo-c-0.10.18+cargo-0.92.0, would decode to a space.
    url = f"{UPLOADS}/repos/{REPO}/releases/{release_id}/assets?name="
    with open(path, "rb") as f:
        return api("POST", url + urllib.parse.quote(name, safe=""), f, "application/octet-stream")


def replace(out_dir):
    """Uploads the new pair under TEMP names, so that a failed upload leaves
    the old pair alone, then deletes the old pair, signature first, and
    renames the new one. Clients install a tarball without signature
    unverified, as any unsigned one, and fall back to their next strategy
    while it is missing."""
    with open(os.path.join(out_dir, "list.json")) as f:
        done = json.load(f)
    for a in done:
        name, release_id = a["name"], a["release_id"]
        path = os.path.join(out_dir, name)
        if not os.path.exists(path + ".sig"):
            print(f"::warning::skip {name}: check-tarball.py refused it, add it to prune.txt on repack-v7-data and bump the pin in repack-v7.yml")
            continue
        new = upload(release_id, path, name + TEMP)
        new_sig = upload(release_id, path + ".sig", name + ".sig" + TEMP)
        if DRY_RUN:
            continue
        # Signature first. If the pair went away meanwhile, this 404s and
        # stops before the tarball.
        for old in a["old"]:
            api("DELETE", f"releases/assets/{old}")
        for asset, to in ((new, name), (new_sig, name + ".sig")):
            api("PATCH", f"releases/assets/{asset['id']}", json.dumps({"name": to}).encode())
        print(f"replaced {name}")


if __name__ == "__main__":
    cmd, *args = sys.argv[1:]
    if cmd == "prune":
        prune(*args)
    elif cmd == "repack":
        repack(int(args[0]), args[1])
    elif cmd == "replace":
        replace(*args)
    else:
        sys.exit(__doc__)
